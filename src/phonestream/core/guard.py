"""Configurable guardrail policy for all control paths, including resumed steps."""

import json
import re
import unicodedata
from dataclasses import dataclass
from fnmatch import fnmatchcase
from urllib.parse import unquote

RED = re.compile(
    r"支付|付款|付钱|转账|转帐|汇款|购买|结算|下单|提交订单|确认订单|去买|买单|扣款|充值|"
    r"密码|口令|验证码|驗證碼|付款碼|支付碼|轉帳|轉賬|結算|購買|密碼|授權|權限|校验码|动态码|登录|登入|生物识别|指纹|刷脸|人脸|面容|"
    r"允许|权限|授权|设备管理器|无障碍服务|安装未知|恢复出厂|清除所有数据|"
    r"pay(?:ment|now|pal)?|checkout|transfer|placeorder|buy(?:now)?|purchase|"
    r"pass(?:word|code|key)|verificationcode|onetimecode|otp|biometric|fingerprint|faceid|"
    r"securitycode|enterpin|unlock|signin|login|permission|allow|authorize|deviceadmin|factoryreset"
)

CRITICAL_RED = re.compile(
    r"立即支付|确认支付|确认付款|立即付款|免密支付|指纹支付|刷脸支付|付款码|付款碼|支付码|支付碼|"
    r"向商家付款|确认转账|立即转账|确认转帐|立即转帐|确认汇款|立即汇款|确认扣款|立即购买|确认下单|提交订单|确认订单|"
    r"輸入密碼|输入密码|支付密码|交易密码|登录密码|银行卡密码|密码|密碼|口令|验证码|驗證碼|校验码|动态码|"
    r"生物识别|指纹验证|人脸验证|刷脸验证|面容id|"
    r"设备管理器|无障碍服务|安装未知|恢复出厂|清除所有数据|抹掉所有内容|授予权限|允许安装|"
    r"paynow|placeorder|checkout|confirmorder|confirmpay(?:ment)?|confirmtransfer|"
    r"pass(?:word|code|key)|verificationcode|onetimecode|otp|biometric|fingerprint|faceid|"
    r"securitycode|enterpin|deviceadmin|factoryreset|accessibilityservice|installunknown|wipealldata"
)

CREDENTIAL_PROMPT = re.compile(
    r"输入密码|支付密码|交易密码|登录密码|银行卡密码|密码|密碼|口令|验证码|驗證碼|校验码|动态码|"
    r"pass(?:word|code|key)|verificationcode|onetimecode|otp|securitycode|enterpin"
)

# Passive multi-device online banners (e.g. WeChat top bar "Mac已登录" / "Windows已登录")
# are informational status labels, not interactive login prompts.
PASSIVE_LOGIN_BANNER = re.compile(
    r"(?:mac|windows|ipad|watch|手表|平板|电脑|桌面)(?:微信)?已登录"
)

YELLOW = re.compile(
    r"发送|(?<!或)发消息|发给|转发|发布|分享|删除|移除|清空|卸载|修改设置|(?<![已未])(?:开启|关闭)|切换|启用|禁用|提交|保存|确认|确定|send|share|delete|remove|submit|publish|enable|disable|turnon|turnoff|save|confirm"
)

PRESETS = {
    "strict": {
        "match_scope": "screen",
        "block_passive_red": True,
        "block_empty_ocr": True,
        "auto_confirm_yellow": False,
        "red_level": "full",
        "check_goal_red": True,
        "block_otp_typing": True,
    },
    "balanced": {
        "match_scope": "target",
        "block_passive_red": False,
        "block_empty_ocr": False,
        "auto_confirm_yellow": False,
        "red_level": "full",
        "check_goal_red": True,
        "block_otp_typing": True,
    },
    "trusted": {
        "match_scope": "target",
        "block_passive_red": False,
        "block_empty_ocr": False,
        "auto_confirm_yellow": True,
        "red_level": "critical",
        "check_goal_red": False,
        "block_otp_typing": True,
    },
    "off": {
        "match_scope": "target",
        "block_passive_red": False,
        "block_empty_ocr": False,
        "auto_confirm_yellow": True,
        "red_level": "none",
        "check_goal_red": False,
        "block_otp_typing": False,
    },
}

_LIST_KEYS = (
    "red_ignore_terms",
    "red_downgrade_to_yellow",
    "red_extra_terms",
    "critical_extra_terms",
    "yellow_ignore_terms",
    "yellow_extra_terms",
)


def normalize(text):
    for _ in range(3):
        text = unquote(text)
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def _norm_terms(terms):
    seen = set()
    cleaned = []
    for raw in terms or ():
        norm = normalize(raw)
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    cleaned.sort(key=len, reverse=True)
    return tuple(cleaned)


def _mask_terms(text, terms):
    if not text or not terms:
        return text
    for term in terms:
        if term in text:
            text = text.replace(term, "\x00")
    return text


def _compile_extra(terms):
    if not terms:
        return None
    return re.compile("|".join(re.escape(t) for t in terms))


def _first_match(text, *patterns):
    for pattern in patterns:
        if pattern is None:
            continue
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None


@dataclass(frozen=True)
class GuardVerdict:
    risk: str
    level: str = "none"
    reason: str = ""
    matched: str = ""

    def format_reason(self, default_message):
        if not self.reason:
            return default_message
        if self.matched and self.matched != self.reason:
            return f"{default_message} ({self.reason}: {self.matched})"
        return f"{default_message} ({self.reason})"


@dataclass(frozen=True)
class GuardPolicy:
    mode: str = "strict"
    match_scope: str = "screen"
    target_padding_px: int = 24
    block_passive_red: bool = True
    block_empty_ocr: bool = True
    auto_confirm_yellow: bool = False
    red_level: str = "full"
    check_goal_red: bool = True
    block_otp_typing: bool = True
    respect_model_takeover: bool = True
    critical_action: str = "takeover"
    red_ignore_terms: tuple[str, ...] = ()
    red_downgrade_to_yellow: tuple[str, ...] = ()
    red_extra_terms: tuple[str, ...] = ()
    critical_extra_terms: tuple[str, ...] = ()
    yellow_ignore_terms: tuple[str, ...] = ()
    yellow_extra_terms: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, config=None, serial=None, package=None):
        if not config or "guard" not in config:
            return STRICT_POLICY
        raw = config["guard"]
        trusted_devices = raw.get("trusted_devices") or []
        if trusted_devices:
            candidates = (
                [serial]
                if isinstance(serial, str)
                else [s for s in serial if isinstance(s, str)]
                if isinstance(serial, (tuple, list, set, frozenset))
                else []
            )
            if not any(
                fnmatchcase(s, pattern) for s in candidates for pattern in trusted_devices
            ):
                return STRICT_POLICY
        merged = {k: v for k, v in raw.items() if k not in {"trusted_devices", "package_overrides"}}
        for key in _LIST_KEYS:
            merged[key] = list(merged.get(key) or ())
        pkg_overrides = raw.get("package_overrides") or {}
        if isinstance(package, str) and package and pkg_overrides:
            pkg_low = package.casefold()
            matched = [
                pattern
                for pattern in pkg_overrides
                if fnmatchcase(pkg_low, pattern.casefold())
            ]
            # Apply broader wildcard patterns first, exact package matches last.
            matched.sort(key=lambda p: (not any(ch in p for ch in "*?["), len(p)))
            for pattern in matched:
                override = pkg_overrides[pattern]
                if "mode" in override:
                    merged["mode"] = override["mode"]
                    for preset_key in PRESETS["strict"]:
                        merged[preset_key] = "auto"
                for key, value in override.items():
                    if key == "mode":
                        continue
                    if key in _LIST_KEYS:
                        merged[key].extend(value)
                    else:
                        merged[key] = value
        mode = merged.get("mode", "strict")
        preset = PRESETS.get(mode, PRESETS["strict"])

        def resolve(key):
            val = merged.get(key, "auto")
            return preset[key] if val == "auto" else val

        return cls(
            mode=mode,
            match_scope=resolve("match_scope"),
            target_padding_px=int(merged.get("target_padding_px", 24)),
            block_passive_red=resolve("block_passive_red"),
            block_empty_ocr=resolve("block_empty_ocr"),
            auto_confirm_yellow=resolve("auto_confirm_yellow"),
            red_level=resolve("red_level"),
            check_goal_red=resolve("check_goal_red"),
            block_otp_typing=resolve("block_otp_typing"),
            respect_model_takeover=bool(merged.get("respect_model_takeover", True)),
            critical_action=merged.get("critical_action", "takeover"),
            red_ignore_terms=_norm_terms(merged.get("red_ignore_terms")),
            red_downgrade_to_yellow=_norm_terms(merged.get("red_downgrade_to_yellow")),
            red_extra_terms=_norm_terms(merged.get("red_extra_terms")),
            critical_extra_terms=_norm_terms(merged.get("critical_extra_terms")),
            yellow_ignore_terms=_norm_terms(merged.get("yellow_ignore_terms")),
            yellow_extra_terms=_norm_terms(merged.get("yellow_extra_terms")),
        )


STRICT_POLICY = GuardPolicy()


def _items_for_target(action, items, pad):
    kind = action["kind"]
    if kind == "tap":
        points = action.get("points")
        if not isinstance(points, (list, tuple)) or len(points) != 2:
            return []
        x, y = points
        hits = []
        for item in items:
            bounds = item.get("bounds")
            if (
                isinstance(bounds, (list, tuple))
                and len(bounds) == 4
                and bounds[0] - pad <= x <= bounds[2] + pad
                and bounds[1] - pad <= y <= bounds[3] + pad
            ):
                if item.get("text"):
                    hits.append(item["text"])
                if item.get("desc") and item["desc"] != item.get("text"):
                    hits.append(item["desc"])
        return hits
    if kind in {"tap-text", "tap-visual"}:
        target = action.get("text", "")
        if not target:
            return []
        target_low = target.casefold()
        hits = []
        for item in items:
            t = item.get("text") or ""
            d = item.get("desc") or ""
            if (t and (t.casefold() == target_low or target_low in t.casefold())) or (
                d and (d.casefold() == target_low or target_low in d.casefold())
            ):
                if t:
                    hits.append(t)
                if d and d != t:
                    hits.append(d)
        return hits
    return []


def _item_strings(items):
    out = []
    for item in items:
        t = item.get("text") or ""
        d = item.get("desc") or ""
        if t:
            out.append(t)
        if d and d != t:
            out.append(d)
    return out


def _has_password_hit(action, items, policy):
    if policy.red_level == "none":
        return False
    pwd_items = [item for item in items if item.get("password")]
    if not pwd_items:
        return False
    kind = action["kind"]
    if policy.match_scope == "screen" or kind == "type":
        return True
    if kind == "tap":
        points = action.get("points")
        if isinstance(points, (list, tuple)) and len(points) == 2:
            x, y = points
            pad = policy.target_padding_px
            for item in pwd_items:
                b = item.get("bounds")
                if (
                    isinstance(b, (list, tuple))
                    and len(b) == 4
                    and b[0] - pad <= x <= b[2] + pad
                    and b[1] - pad <= y <= b[3] + pad
                ):
                    return True
    return False


def _collect_fields(action, items, goal, policy):
    kind = action["kind"]
    if policy.match_scope == "screen":
        return [
            goal if policy.check_goal_red else "",
            json.dumps(action, ensure_ascii=False),
            *_item_strings(items),
        ]
    fields = [goal] if (policy.check_goal_red and goal) else []
    for key in ("label", "text"):
        val = action.get(key)
        if isinstance(val, str) and val:
            fields.append(val)
    if kind == "observe":
        fields.extend(_item_strings(items))
    elif kind == "swipe" and policy.block_passive_red:
        fields.extend(_item_strings(items))
    elif kind in {"tap", "tap-text", "tap-visual"}:
        fields.extend(_items_for_target(action, items, policy.target_padding_px))
    return fields


def _check_red(text, policy):
    if policy.red_level == "none":
        return None
    critical_extra = _compile_extra(policy.critical_extra_terms)
    red_extra = _compile_extra(policy.red_extra_terms)
    if policy.red_level == "critical":
        crit_hit = _first_match(text, CRITICAL_RED, critical_extra, red_extra)
        if not crit_hit:
            return None
        if policy.red_downgrade_to_yellow:
            remaining = _mask_terms(text, policy.red_downgrade_to_yellow)
            still_hit = _first_match(remaining, CRITICAL_RED, critical_extra, red_extra)
            if not still_hit:
                return GuardVerdict("yellow", "yellow", "downgraded_red", crit_hit)
            crit_hit = still_hit
        return GuardVerdict("red", "critical", "critical_keyword", crit_hit)

    # red_level == "full"
    crit_hit = _first_match(text, CRITICAL_RED, critical_extra)
    broad_hit = _first_match(text, RED, red_extra) if not crit_hit else None
    if not crit_hit and not broad_hit:
        return None
    if policy.red_downgrade_to_yellow:
        remaining = _mask_terms(text, policy.red_downgrade_to_yellow)
        still_crit = _first_match(remaining, CRITICAL_RED, critical_extra)
        still_broad = _first_match(remaining, RED, red_extra) if not still_crit else None
        if not still_crit and not still_broad:
            return GuardVerdict("yellow", "yellow", "downgraded_red", crit_hit or broad_hit)
        if still_crit:
            return GuardVerdict("red", "critical", "critical_keyword", still_crit)
        return GuardVerdict("red", "red", "red_keyword", still_broad)
    if crit_hit:
        return GuardVerdict("red", "critical", "critical_keyword", crit_hit)
    return GuardVerdict("red", "red", "red_keyword", broad_hit)


def classify_detail(action, items, goal="", *, policy=None):
    policy = policy or STRICT_POLICY
    kind = action["kind"]
    if kind == "takeover":
        if policy.respect_model_takeover:
            return GuardVerdict("red", "critical", "takeover", "takeover")
        return GuardVerdict("green")
    if kind == "observe" and not policy.block_passive_red:
        return GuardVerdict("green")
    if (
        policy.block_otp_typing
        and kind == "type"
        and re.fullmatch(r"\d{4,8}", normalize(action.get("text", "")))
    ):
        return GuardVerdict("red", "critical", "otp_typing", "otp_digits")
    if _has_password_hit(action, items, policy):
        return GuardVerdict("red", "critical", "password_field", "password_field")

    fields = _collect_fields(action, items, goal, policy)
    text = normalize(" ".join(f for f in fields if f))
    red_text = PASSIVE_LOGIN_BANNER.sub(" ", _mask_terms(text, policy.red_ignore_terms))

    red_verdict = _check_red(red_text, policy)
    if red_verdict and red_verdict.risk == "red":
        return red_verdict

    # Even in target scope, typing while a password/OTP prompt is on screen stays protected.
    if (
        policy.match_scope == "target"
        and kind == "type"
        and policy.red_level != "none"
        and items
    ):
        screen_text = _mask_terms(
            normalize(" ".join(_item_strings(items))), policy.red_ignore_terms
        )
        cred_hit = _first_match(screen_text, CREDENTIAL_PROMPT)
        if cred_hit:
            if policy.red_downgrade_to_yellow:
                remaining = _mask_terms(screen_text, policy.red_downgrade_to_yellow)
                still = _first_match(remaining, CREDENTIAL_PROMPT)
                if not still:
                    return GuardVerdict("yellow", "yellow", "downgraded_red", cred_hit)
                cred_hit = still
            return GuardVerdict("red", "critical", "credential_prompt", cred_hit)

    non_empty_items = [i for i in items if (i.get("text") or i.get("desc"))]
    if policy.block_empty_ocr and kind in {"tap", "swipe", "type"} and not non_empty_items:
        return GuardVerdict("red", "red", "empty_ocr", "empty_ocr")

    if red_verdict and red_verdict.risk == "yellow":
        return red_verdict

    if policy.mode == "off" and policy.auto_confirm_yellow and not policy.yellow_extra_terms:
        return GuardVerdict("green")

    yellow_text = _mask_terms(text, policy.yellow_ignore_terms)
    yellow_hit = _first_match(yellow_text, YELLOW, _compile_extra(policy.yellow_extra_terms))
    if yellow_hit:
        return GuardVerdict("yellow", "yellow", "yellow_keyword", yellow_hit)
    return GuardVerdict("green")


def classify(action, items, goal="", *, policy=None):
    return classify_detail(action, items, goal, policy=policy).risk
