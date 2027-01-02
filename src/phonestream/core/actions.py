import asyncio
import hashlib
import re
from urllib.parse import urlsplit

from phonestream.models import grounding
from phonestream.perception import ocr
from phonestream.perception.tree import UiTreeReader
from phonestream.router.policy import Privacy
from phonestream.transport.a11y import A11yClient
from phonestream.transport.adb import Adb
from phonestream.transport.device import FrameDiffWatcher, SessionImeManager

from .guard import GuardPolicy, classify_detail
from .store import snapshot


def center(bounds):
    a, b, c, d = bounds
    return [(a + c) // 2, (b + d) // 2]


class Controls:
    def __init__(self, device, config):
        self.device = device
        self.config = config
        self.adb = device.adb
        self.ime = SessionImeManager(self.adb)
        a11y_client = getattr(device, "a11y", None)
        self.reader = UiTreeReader(
            self.adb, a11y=a11y_client if isinstance(a11y_client, A11yClient) else None
        )
        self.watcher = FrameDiffWatcher()
        self.timeout = config["general"]["idle_timeout"]
        self.last_verdict = None
        self._component_cache = {}

    def guard_policy(self, package=None):
        serial = (
            self.adb.device_ids()
            if isinstance(self.adb, Adb) and self.config.get("guard", {}).get("trusted_devices")
            else getattr(self.adb, "serial", None)
        )
        return GuardPolicy.from_config(self.config, serial=serial, package=package)

    def tree(self, image, timeout=6):
        nodes = self.reader.read(timeout)
        if nodes:
            physical = self.device.physical(image.size)
            for node in nodes:
                node["bounds"] = [
                    round(value * image.size[i % 2] / physical[i % 2])
                    for i, value in enumerate(node["bounds"])
                ]
        return nodes

    def target(self, text, image, items):
        for source in (
            items,
            self.tree(image, 0.15) if not any(i["text"] == text for i in items) else [],
        ):
            matches = [i for i in source if i["text"] == text]
            if len(matches) > 1:
                raise ValueError("Ambiguous text target")
            if matches:
                return {"kind": "tap", "points": center(matches[0]["bounds"]), "label": text}
        raise ValueError("Text target not found")

    def inject(self, action, image):
        kind = action["kind"]
        text = action.get("text", "")
        if kind in {"tap", "swipe"}:
            points = action["points"]
            if len(points) != (2 if kind == "tap" else 4) or not all(
                type(n) is int and 0 <= n < image.size[i % 2] for i, n in enumerate(points)
            ):
                raise ValueError("Invalid screen coordinates")
            self.device.backend.act(kind, points, image.size)
        elif kind in {"back", "home"}:
            self.device.backend.act("key", [4 if kind == "back" else 3], image.size)
        elif kind == "type":
            self.ime.type(text)
        elif kind == "open-url":
            if urlsplit(text).scheme not in {
                "https",
                "http",
                "openapp.jdmobile",
                "taobao",
                "pinduoduo",
                "weixin",
                "androidamap",
                "imeituan",
            } or re.search(r"[\x00-\x20]", text):
                raise ValueError("Unsupported URI")
            self.intent("-a", "android.intent.action.VIEW", "-d", text)
        elif kind == "intent" and text in {
            "android.settings.SETTINGS",
            "android.settings.BLUETOOTH_SETTINGS",
        }:
            self.intent("-a", text)
        elif kind == "package" and re.fullmatch(r"[A-Za-z][\w.]+", text):
            component = self._resolve_component(text)
            if component:
                self.intent("-n", component)
            else:
                self.intent(
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "-p",
                    text,
                )
        elif kind != "wait":
            raise ValueError("Unsupported action")

    def _resolve_component(self, package):
        if package in self._component_cache:
            return self._component_cache[package]
        try:
            out = self.adb.shell("cmd", "package", "resolve-activity", "--brief", package)
        except Exception:
            out = ""
        component = None
        if isinstance(out, str):
            for line in reversed(out.splitlines()):
                line = line.strip()
                if "/" in line and line.startswith(package + "/"):
                    component = line
                    break
        self._component_cache[package] = component
        return component

    def intent(self, *args):
        output = self.adb.shell("am", "start", *args)
        if "Error" in output or "Exception" in output:
            raise RuntimeError("Android did not resolve intent")

    def apply(
        self,
        action,
        image,
        items,
        goal,
        confirm,
        package=None,
        *,
        critical_confirmed=False,
    ):
        policy = self.guard_policy(package)
        verdict = classify_detail(action, items, goal, policy=policy)
        self.last_verdict = verdict
        if verdict.risk == "red":
            if (
                policy.critical_action == "confirm"
                and verdict.reason != "takeover"
                and verdict.level == "critical"
            ):
                # P0 invariant: critical confirmation is strictly one-shot and bound to
                # an already-paused session/frame; fresh --auto-confirm never bypasses it.
                if not critical_confirmed:
                    return "paused_confirm"
            else:
                return "paused_takeover"
        elif verdict.risk == "yellow" and not (confirm or policy.auto_confirm_yellow):
            return "paused_confirm"
        self.inject(action, image)
        return "completed"

    def primitive(
        self,
        sid,
        action,
        confirm=False,
        expected=None,
        *,
        critical_confirmed=False,
    ):
        image = self.device.frame()
        kind = action["kind"]
        result = {
            "status": "completed",
            "session_id": sid,
            "size": list(image.size),
            "transport": type(self.device.backend).__name__,
        }
        if kind == "frame":
            result["screenshots"] = [snapshot(sid, image, action.get("output"))]
        elif kind == "tree":
            result["items"] = self.tree(image)
        elif kind == "wait-idle":
            _, result["idle"] = self.watcher.wait(self.device, image, self.timeout, False)
        else:
            items = ocr.read(image)
            if kind == "ocr":
                result["items"] = items
            else:
                package = None
                if self.config.get("guard", {}).get("package_overrides"):
                    focused = self.device.focus()
                    package = focused if isinstance(focused, str) else None
                policy = self.guard_policy(package)
                pre_verdict = classify_detail(action, items, policy=policy)
                pre_blocked = pre_verdict.risk == "red" and not (
                    policy.critical_action == "confirm"
                    and pre_verdict.reason != "takeover"
                    and pre_verdict.level == "critical"
                )
                if kind == "tap-text" and not pre_blocked:
                    action = self.target(action["text"], image, items)
                elif kind == "tap-visual" and not pre_blocked:
                    try:
                        action = self.target(action["text"], image, items)
                    except ValueError:
                        privacy = Privacy(self.config, None, False)
                        privacy.observe(package or self.device.focus(), action["text"])
                        located = asyncio.run(
                            grounding.locate(self.config, privacy, action["text"], image)
                        )
                        if not located:
                            raise ValueError("Visual target not found") from None
                        action = located
                digest = hashlib.sha256(image.tobytes()).hexdigest()
                if expected and digest != expected:
                    confirm = False
                    critical_confirmed = False
                result["status"] = self.apply(
                    action,
                    image,
                    items,
                    "",
                    confirm,
                    package=package,
                    critical_confirmed=critical_confirmed,
                )
                if result["status"] != "completed":
                    result["digest"] = digest
                    result["critical_pending"] = bool(
                        self.last_verdict
                        and self.last_verdict.risk == "red"
                        and self.last_verdict.level == "critical"
                    )
                    result["screenshots"] = [snapshot(sid, image)]
                    base_reason = (
                        "Manual action required"
                        if result["status"] == "paused_takeover"
                        else "Confirmation required"
                    )
                    result["takeover_reason"] = (
                        self.last_verdict.format_reason(base_reason)
                        if self.last_verdict
                        else base_reason
                    )
        return result
