import json
import os
import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

CONFIG = Path.home() / ".config/phonestream"
STATE = Path.home() / ".local/state/phonestream"


def private(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def local(profile):
    url = urlsplit(profile["base_url"])
    return (
        profile.get("is_local") is True
        and url.hostname in {"127.0.0.1", "localhost", "::1"}
        and url.port != 3425
    )


def load(path=None):
    config = tomllib.loads(Path(__file__).with_suffix(".toml").read_text("utf8"))
    path = path or CONFIG / "config.toml"
    if path.is_file():
        overrides = tomllib.loads(path.read_text("utf8"))
        for section in ("general", "privacy", "decision", "routing", "grounding", "guard", "skills"):
            section_overrides = overrides.get(section, {})
            if section == "guard":
                pkg_overrides = section_overrides.get("package_overrides")
                base_overrides = {
                    k: v for k, v in section_overrides.items() if k != "package_overrides"
                }
                config["guard"].update(base_overrides)
                if pkg_overrides is not None:
                    if not isinstance(pkg_overrides, dict):
                        raise ValueError("guard.package_overrides must be a table")
                    for pattern, values in pkg_overrides.items():
                        if not isinstance(values, dict):
                            raise ValueError(f"guard.package_overrides.{pattern} must be a table")
                        config["guard"]["package_overrides"].setdefault(pattern, {}).update(values)
            else:
                config[section].update(section_overrides)
        for group in ("profiles", "decision_profiles"):
            for name, values in overrides.get(group, {}).items():
                config[group].setdefault(name, {}).update(values)
    try:
        settings = json.loads((Path.home() / ".omlx/settings.json").read_text("utf8"))
        port = int(settings.get("server", {}).get("port", 8000))
        key = settings.get("auth", {}).get("api_key") or ""
    except (OSError, ValueError, AttributeError, TypeError):
        port, key = 8000, ""
    omlx = f"http://127.0.0.1:{port}/v1"
    for profile in [
        *config["profiles"].values(),
        *config["decision_profiles"].values(),
        config["grounding"],
    ]:
        if profile["base_url"] == "auto":
            profile["base_url"] = omlx
        url = urlsplit(profile["base_url"])
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Invalid profile URL")
        token = profile.get("api_key", "")
        if token == "auto":
            token = key if profile["base_url"] == omlx and local(profile) else ""
        elif match := re.fullmatch(r"\$\{(\w+)\}", token):
            token = os.getenv(match[1], "")
        profile["api_key"] = token
    if config["privacy"]["sensitive_app_policy"] not in {"off", "warn", "enforce_local"}:
        raise ValueError("Invalid sensitive_app_policy")
    for pkey in ("sensitive_packages", "sensitive_goal_terms"):
        terms = config["privacy"].get(pkey, [])
        if not isinstance(terms, list) or not all(isinstance(t, str) and t.strip() for t in terms):
            raise ValueError(f"privacy.{pkey} must be a list of non-empty strings")
    if config["general"]["transport"] not in {"auto", "adb", "scrcpy"}:
        raise ValueError("Invalid transport")
    validate_routing(config)
    validate_guard(config)
    validate_skills(config)
    return config


def validate_routing(config):
    routing = config["routing"]
    for key in ("enabled", "local_only", "discover"):
        if type(routing[key]) is not bool:
            raise ValueError(f"routing.{key} must be true or false")
    if not routing["enabled"]:
        return
    names = routing["profiles"]
    if (
        not isinstance(names, list)
        or not 1 <= len(names) <= 16
        or not all(isinstance(n, str) and n in config["profiles"] for n in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError("routing.profiles requires 1–16 distinct existing profiles")
    for key, limit in (
        ("max_attempts", 8),
        ("timeout_ms", 120000),
        ("discovery_timeout_ms", 10000),
        ("cooldown_s", 3600),
        ("escalate_after_stalls", 20),
    ):
        if type(routing[key]) is not int or not 1 <= routing[key] <= limit:
            raise ValueError(f"routing.{key} must be an integer in 1..{limit}")
    for name in names:
        profile = config["profiles"][name]
        for key in ("fast_model", "strong_model"):
            if not isinstance(profile.get(key), str) or not profile[key].strip():
                raise ValueError(f"Missing {key} in profile {name}")
        if profile.get("adapter") not in {"generic_openai", "autoglm", "qwen_vl"}:
            raise ValueError(f"Unsupported adapter in profile {name}")
        if type(profile.get("discover", True)) is not bool:
            raise ValueError(f"Invalid discover flag in profile {name}")
        extra = profile.get("extra_body", {})
        if not isinstance(extra, dict) or {"model", "messages", "stream"} & extra.keys():
            raise ValueError(f"Invalid routing extra_body in profile {name}")
        url = urlsplit(profile["base_url"])
        if url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Routing requires HTTPS outside loopback")


_GUARD_AUTO_BOOL_KEYS = (
    "block_passive_red",
    "block_empty_ocr",
    "auto_confirm_yellow",
    "check_goal_red",
    "block_otp_typing",
)
_GUARD_LIST_KEYS = (
    "red_ignore_terms",
    "red_downgrade_to_yellow",
    "red_extra_terms",
    "critical_extra_terms",
    "yellow_ignore_terms",
    "yellow_extra_terms",
)
_GUARD_OVERRIDE_KEYS = {
    "mode",
    "match_scope",
    "target_padding_px",
    *_GUARD_AUTO_BOOL_KEYS,
    "red_level",
    "respect_model_takeover",
    "critical_action",
    *_GUARD_LIST_KEYS,
}


def _validate_guard_fields(table, prefix, allowed_keys):
    unknown = set(table) - allowed_keys
    if unknown:
        raise ValueError(f"Unknown {prefix} key(s): {', '.join(sorted(unknown))}")
    if "mode" in table and table["mode"] not in {"strict", "balanced", "trusted", "off"}:
        raise ValueError(f"Invalid {prefix}.mode")
    if "trusted_devices" in table:
        devices = table["trusted_devices"]
        if not isinstance(devices, list) or not all(
            isinstance(d, str) and d.strip() for d in devices
        ):
            raise ValueError(f"{prefix}.trusted_devices must be a list of non-empty strings")
    if "match_scope" in table and table["match_scope"] not in {"auto", "screen", "target"}:
        raise ValueError(f"Invalid {prefix}.match_scope")
    if "target_padding_px" in table:
        pad = table["target_padding_px"]
        if type(pad) is not int or not 0 <= pad <= 200:
            raise ValueError(f"{prefix}.target_padding_px must be an integer in 0..200")
    for key in _GUARD_AUTO_BOOL_KEYS:
        if key in table:
            val = table[key]
            if val != "auto" and type(val) is not bool:
                raise ValueError(f"{prefix}.{key} must be 'auto', true, or false")
    if "red_level" in table and table["red_level"] not in {"auto", "full", "critical", "none"}:
        raise ValueError(f"Invalid {prefix}.red_level")
    if "respect_model_takeover" in table and type(table["respect_model_takeover"]) is not bool:
        raise ValueError(f"{prefix}.respect_model_takeover must be true or false")
    if "critical_action" in table and table["critical_action"] not in {"takeover", "confirm"}:
        raise ValueError(f"Invalid {prefix}.critical_action")
    for key in _GUARD_LIST_KEYS:
        if key in table:
            items = table[key]
            if not isinstance(items, list) or not all(
                isinstance(term, str) and term.strip() for term in items
            ):
                raise ValueError(f"{prefix}.{key} must be a list of non-empty strings")


def validate_guard(config):
    guard = config["guard"]
    _validate_guard_fields(
        guard, "guard", _GUARD_OVERRIDE_KEYS | {"trusted_devices", "package_overrides"}
    )
    overrides = guard["package_overrides"]
    if not isinstance(overrides, dict):
        raise ValueError("guard.package_overrides must be a table")
    for pattern, values in overrides.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("guard.package_overrides keys must be non-empty package patterns")
        if not isinstance(values, dict):
            raise ValueError(f"guard.package_overrides.{pattern} must be a table")
        _validate_guard_fields(values, f"guard.package_overrides.{pattern}", _GUARD_OVERRIDE_KEYS)


def validate_skills(config):
    skills = config["skills"]
    for key in ("enabled", "record", "replay", "allow_sensitive_packages"):
        if type(skills[key]) is not bool:
            raise ValueError(f"skills.{key} must be true or false")
    if type(skills["max_skills"]) is not int or not 1 <= skills["max_skills"] <= 2000:
        raise ValueError("skills.max_skills must be an integer in 1..2000")
    if type(skills["step_timeout_ms"]) is not int or not 100 <= skills["step_timeout_ms"] <= 15000:
        raise ValueError("skills.step_timeout_ms must be an integer in 100..15000")


def headers(profile):
    return {"Authorization": "Bearer " + profile["api_key"]} if profile.get("api_key") else {}
