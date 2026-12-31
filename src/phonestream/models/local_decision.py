"""Conservative, read-only System One answers from local evidence and OS state."""

import re

# Full matches prevent a read from completing an unfinished multi-action task.
_PRESENT = re.compile(
    r'(?:请)?(?:当前)?(?:屏幕|页面|界面)(?:上|中)?(?:是否有|有没有|能否看到|是否显示)(?:文字)?[「“"]([^」”"\n]{1,64})[」”"]'
)
_SWITCH = re.compile(
    r"(?:请)?(?:(?:打开|进入)(蓝牙|WLAN|Wi-Fi|WiFi|飞行模式)(?:设置)?[,，]?)?"
    r"(?:查看|看看|读取|检查|查询|查)?(?:(蓝牙|WLAN|Wi-Fi|WiFi|飞行模式)|"
    r'[「“"]([^」”"\n]{1,32})[」”"])(?:开关)?'
    r"(?:当前|现在|目前)?(?:的)?(?:状态|是否已?(?:开启|打开|关闭)|开着吗|开了吗)"
    r"(?:[,，。](?:只读|保持原状|(?:设置页已打开时)?只看开关(?:并直接回答)?|禁止任何操作|"
    r"(?:不要|禁止)(?:点击|操作|修改)(?:或修改)?|直接回答(?:当前状态)?|只回答(?:一个字)?开或关))*",
    re.I,
)
_BATTERY = re.compile(
    r"(?:请)?(?:查看|看看|查询|查|读取|检查)?(?:当前|现在|目前)?(?:手机)?(?:剩余)?(?:电量|电池(?:电量|状态)?)"
    r"(?:是多少|还有多少|多少|状态)?(?:[,，。](?:只读|不要操作|禁止操作))*",
    re.I,
)
_BRIGHTNESS = re.compile(
    r"(?:请)?(?:查看|看看|查询|查|读取|检查)?(?:当前|现在|目前)?(?:屏幕)?亮度"
    r"(?:是多少|多少|状态)?(?:[,，。](?:只读|不要操作|禁止操作))*",
    re.I,
)
_WIFI = {"wlan", "wi-fi", "wifi"}
_OS_SWITCH_KEYS = {
    "蓝牙": ("global", "bluetooth_on"),
    "WLAN": ("global", "wifi_on"),
    "飞行模式": ("global", "airplane_mode_on"),
    "自动旋转": ("system", "accelerometer_rotation"),
}


def canonical(label):
    label = label.strip().casefold()
    return "WLAN" if label in _WIFI else label


def is_query(goal):
    text = goal.strip().rstrip("。？?!！")
    return bool(
        _PRESENT.fullmatch(text)
        or _SWITCH.fullmatch(text)
        or _BATTERY.fullmatch(text)
        or _BRIGHTNESS.fullmatch(text)
    )


def resolve_os_query(goal, adb, package=""):
    """Answer pure read-only OS queries directly via Android settings/dumpsys (~50ms).

    Never short-circuits when the goal explicitly asks to open a Settings UI page,
    or when already on com.android.settings (where UI switch checks take precedence).
    """
    if adb is None:
        return None
    text = goal.strip().rstrip("。？?!！")
    if _BATTERY.fullmatch(text):
        try:
            out = adb.shell("dumpsys", "battery")
        except Exception:
            return None
        if not isinstance(out, str):
            return None
        m_lvl = re.search(r"^\s*level:\s*(\d+)\s*$", out, re.M)
        if not m_lvl:
            return None
        raw_level = int(m_lvl.group(1))
        m_scale = re.search(r"^\s*scale:\s*(\d+)\s*$", out, re.M)
        scale = int(m_scale.group(1)) if m_scale else 100
        if scale <= 0:
            return None
        level = max(0, min(100, round(raw_level * 100 / scale)))
        m_status = re.search(r"^\s*status:\s*(\d+)\s*$", out, re.M)
        if m_status:
            # Android BatteryManager: 2=CHARGING, 5=FULL
            status_code = int(m_status.group(1))
            charging = status_code == 2
        else:
            charging = bool(
                re.search(r"^\s*(?:AC|USB|Wireless)\s+powered:\s*true\s*$", out, re.M)
            )
        summary = f"当前电量 {level}%" + ("（充电中）" if charging else "")
        return {
            "kind": "finish",
            "text": summary,
            "data": {"source": "os_shell", "battery_level": level, "charging": charging},
        }
    if _BRIGHTNESS.fullmatch(text):
        try:
            out = adb.shell("settings", "get", "system", "screen_brightness")
        except Exception:
            return None
        if not isinstance(out, str) or not out.strip().isdigit():
            return None
        val = int(out.strip())
        return {
            "kind": "finish",
            "text": f"当前屏幕亮度 {val}",
            "data": {"source": "os_shell", "screen_brightness": val},
        }
    # For switches, skip OS shortcut if user explicitly asked to open the Settings UI page.
    match = _SWITCH.fullmatch(text)
    if not match or match[1]:
        return None
    label = canonical(match[2] or match[3])
    spec = _OS_SWITCH_KEYS.get(label)
    if not spec:
        return None
    try:
        out = adb.shell("settings", "get", spec[0], spec[1])
    except Exception:
        return None
    if not isinstance(out, str) or out.strip() not in {"0", "1"}:
        return None
    enabled = out.strip() == "1"
    state = "开" if enabled else "关"
    summary = state if text.endswith("开或关") else label + ("已开启" if enabled else "已关闭")
    return {
        "kind": "finish",
        "text": summary,
        "data": {"source": "os_shell", "label": label, "enabled": enabled},
    }


def resolve(goal, package, items, reader):
    text = goal.strip().rstrip("。？?!！")
    visible = {i["text"].strip() for i in items if i.get("confidence", 0) >= 0.9}
    match = _PRESENT.fullmatch(text)
    if match and match[1] in visible:
        return {
            "kind": "finish",
            "text": f"有，当前可见「{match[1]}」。",
            "data": {"source": "ocr_exact", "visible": True, "label": match[1]},
        }
    if package != "com.android.settings":
        return None
    match = _SWITCH.fullmatch(text)
    if not match:
        return None
    label = canonical(match[2] or match[3])
    if match[1] and canonical(match[1]) != label:
        return None
    labels = {word for word in visible if canonical(word) == label}
    if not labels:
        return None
    enabled = reader.switch_state(package, labels)
    if type(enabled) is not bool:
        return None
    state = "开" if enabled else "关"
    summary = state if text.endswith("开或关") else label + ("已开启" if enabled else "已关闭")
    return {
        "kind": "finish",
        "text": summary,
        "data": {"source": "ui_switch", "label": label, "enabled": enabled},
    }
