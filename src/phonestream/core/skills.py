"""General Trace-to-Skill JIT compiler and deterministic locator-based replay.

Compiles successful multi-step trajectories into resolution-independent
structural skills (package + resource-id / text / relative region anchors).
Replayed steps always pass through the active GuardPolicy and fall back
seamlessly to live planning on any mismatch; read-only conclusions always
inspect the live destination screen rather than returning stale cached answers.
"""

import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote

from filelock import FileLock

from phonestream.config import private

from . import store

_SLOT_RE = re.compile(r'[「“"]([^」”"\n]{1,64})[」”"]')
_LEAD_POLITE_RE = re.compile(r"^(?:请|帮我|帮忙|麻烦|请你)\s*")
_NUM_ONLY_RE = re.compile(r"^[\d:：%¥$.,/+-]+$")
_READ_INTENT_RE = re.compile(
    r"查看|看看|读取|读出|查询|检查|汇报|报告|告诉我|显示|多少|什么|是否|有没有|开着吗|开了吗|列表|名称|价格|余额|账单|状态|check|read|view|show|report|list|what",
    re.I,
)
_SLOT_TOKEN_RE = re.compile(r"\{slot\d+\}")


def parse_goal_template(goal: str) -> tuple[str, list[str]]:
    """Normalize a goal into (template_key, extracted_slots)."""
    text = re.sub(r"\s+", " ", (goal or "").strip())
    text = _LEAD_POLITE_RE.sub("", text).rstrip("。？?!！ ")
    slots: list[str] = []

    def _replace(match: re.Match) -> str:
        idx = len(slots)
        slots.append(match.group(1).strip())
        return f"{{slot{idx}}}"

    template = _SLOT_RE.sub(_replace, text).casefold()
    return template, slots


def _substitute_slots(value: str, slots: list[str], *, url_encode: bool = False) -> str:
    if not value or not slots:
        return value
    out = value
    for idx, slot in enumerate(slots):
        if not slot:
            continue
        target = quote(slot, safe="") if url_encode else slot
        if target in out:
            out = out.replace(target, f"{{slot{idx}}}")
    return out


def _render_slots(value: str, slots: list[str], *, url_encode: bool = False) -> str:
    if not value or not slots:
        return value
    out = value
    for idx, slot in enumerate(slots):
        repl = quote(slot, safe="") if url_encode else slot
        out = out.replace(f"{{slot{idx}}}", repl)
    return out


def _center(bounds: list[int]) -> tuple[float, float]:
    return (bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0


def _pick_tapped_item(points: list[int], items: list[dict], pad: int = 24) -> dict | None:
    if not points or len(points) != 2 or not items:
        return None
    x, y = points
    containing = []
    nearby = []
    for item in items:
        if item.get("password"):
            continue
        bounds = item.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        x1, y1, x2, y2 = bounds
        if x1 >= x2 or y1 >= y2:
            continue
        area = (x2 - x1) * (y2 - y1)
        cx, cy = _center(bounds)
        dist = math.hypot(x - cx, y - cy)
        if x1 <= x <= x2 and y1 <= y <= y2:
            containing.append((area, dist, item))
        elif x1 - pad <= x <= x2 + pad and y1 - pad <= y <= y2 + pad:
            nearby.append((dist, area, item))
    if containing:
        containing.sort(key=lambda row: (row[0], row[1]))
        return containing[0][2]
    if nearby:
        nearby.sort(key=lambda row: (row[0], row[1]))
        return nearby[0][2]
    return None


def _page_anchors(items: list[dict], limit: int = 3) -> list[str]:
    anchors = []
    for item in items:
        if item.get("password"):
            continue
        text = (item.get("text") or "").strip()
        if 2 <= len(text) <= 24 and not _NUM_ONLY_RE.fullmatch(text) and text not in anchors:
            anchors.append(text)
            if len(anchors) >= limit:
                break
    return anchors


def _has_anchor_match(anchors: list[str], items: list[dict]) -> bool:
    if not anchors:
        return True
    visible = {
        (it.get("text") or "").strip()
        for it in items
        if not it.get("password") and (it.get("text") or "").strip()
    }
    visible |= {
        (it.get("desc") or "").strip()
        for it in items
        if not it.get("password") and (it.get("desc") or "").strip()
    }
    return any(a in visible for a in anchors)


def compile_step(
    action: dict,
    package: str,
    items: list[dict],
    frame_size: tuple[int, int],
    slots: list[str],
    is_first: bool = False,
) -> dict | None:
    kind = action.get("kind")
    if kind not in {"package", "intent", "open-url", "tap", "swipe", "type", "back", "home"}:
        return None
    w, h = frame_size
    if w <= 0 or h <= 0:
        return None
    step: dict = {
        "kind": kind,
        # Allow initial app/deeplink launch from any starting screen.
        "expected_package": "" if (is_first and kind in {"package", "intent", "open-url"}) else (package or ""),
    }
    if kind in {"package", "intent"}:
        step["text"] = action.get("text", "")
        return step
    if kind == "open-url":
        step["text"] = _substitute_slots(action.get("text", ""), slots, url_encode=True)
        return step
    if kind in {"back", "home"}:
        return step
    if kind == "type":
        raw_text = action.get("text", "")
        substituted = _substitute_slots(raw_text, slots)
        # Never persist unparameterized free-form typed text (privacy & replay hygiene).
        if not _SLOT_TOKEN_RE.search(substituted):
            return None
        step["text"] = substituted
        step["page_anchors"] = _page_anchors(items)
        return step
    if kind == "swipe":
        pts = action.get("points")
        if not isinstance(pts, list) or len(pts) != 4:
            return None
        step["rel_points"] = [
            round(pts[0] / w, 4),
            round(pts[1] / h, 4),
            round(pts[2] / w, 4),
            round(pts[3] / h, 4),
        ]
        step["page_anchors"] = _page_anchors(items)
        return step
    if kind == "tap":
        pts = action.get("points")
        if not isinstance(pts, list) or len(pts) != 2:
            return None
        picked = _pick_tapped_item(pts, items)
        label = (picked.get("text") if picked else "") or action.get("label") or ""
        desc = (picked.get("desc") if picked else "") or ""
        node_id = (picked.get("id") if picked else "") or ""
        bounds = picked.get("bounds") if picked else None
        selector: dict = {
            "id": node_id,
            "text": _substitute_slots(label, slots),
            "desc": _substitute_slots(desc, slots),
            "rel_point": [round(pts[0] / w, 4), round(pts[1] / h, 4)],
        }
        if isinstance(bounds, list) and len(bounds) == 4:
            selector["rel_bounds"] = [
                round(bounds[0] / w, 4),
                round(bounds[1] / h, 4),
                round(bounds[2] / w, 4),
                round(bounds[3] / h, 4),
            ]
        step["selector"] = selector
        step["anchor_only"] = not (node_id or label or desc)
        step["page_anchors"] = _page_anchors(items)
        return step
    return None


def resolve_step(
    step: dict,
    items: list[dict],
    frame_size: tuple[int, int],
    slots: list[str],
) -> dict | None:
    """Resolve a compiled step against live screen items into a concrete action."""
    kind = step["kind"]
    w, h = frame_size
    if kind in {"package", "intent"}:
        return {"kind": kind, "text": step["text"]}
    if kind == "open-url":
        return {"kind": kind, "text": _render_slots(step["text"], slots, url_encode=True)}
    if kind in {"back", "home"}:
        return {"kind": kind}
    if kind == "type":
        anchors = step.get("page_anchors") or []
        if anchors and not _has_anchor_match(anchors, items):
            return None
        rendered = _render_slots(step["text"], slots)
        if not rendered or _SLOT_TOKEN_RE.search(rendered):
            return None
        return {"kind": "type", "text": rendered}
    if kind == "swipe":
        anchors = step.get("page_anchors") or []
        if anchors and not _has_anchor_match(anchors, items):
            return None
        rp = step.get("rel_points")
        if not rp or len(rp) != 4:
            return None
        pts = [
            max(0, min(w - 1, round(rp[0] * w))),
            max(0, min(h - 1, round(rp[1] * h))),
            max(0, min(w - 1, round(rp[2] * w))),
            max(0, min(h - 1, round(rp[3] * h))),
        ]
        return {"kind": "swipe", "points": pts}
    if kind != "tap":
        return None

    sel = step.get("selector") or {}
    want_id = sel.get("id") or ""
    want_text = _render_slots(sel.get("text") or "", slots)
    want_desc = _render_slots(sel.get("desc") or "", slots)
    if _SLOT_TOKEN_RE.search(want_text) or _SLOT_TOKEN_RE.search(want_desc):
        return None
    rel_bounds = sel.get("rel_bounds")
    rel_point = sel.get("rel_point")
    target_cx = ((rel_bounds[0] + rel_bounds[2]) / 2.0) if rel_bounds else (rel_point[0] if rel_point else 0.5)
    target_cy = ((rel_bounds[1] + rel_bounds[3]) / 2.0) if rel_bounds else (rel_point[1] if rel_point else 0.5)

    def _norm_dist(item: dict) -> float:
        b = item.get("bounds")
        if not isinstance(b, list) or len(b) != 4:
            return 9.9
        cx, cy = _center(b)
        return math.hypot((cx / w) - target_cx, (cy / h) - target_cy)

    def _to_tap(item: dict) -> dict:
        b = item["bounds"]
        cx, cy = _center(b)
        return {
            "kind": "tap",
            "points": [max(0, min(w - 1, round(cx))), max(0, min(h - 1, round(cy)))],
            "label": item.get("text") or item.get("desc") or want_text or want_desc,
        }

    def _text_conflicts(item: dict) -> bool:
        it_text = (item.get("text") or "").strip()
        it_desc = (item.get("desc") or "").strip()
        if want_text and it_text and it_text != want_text:
            return True
        if want_desc and it_desc and it_desc != want_desc:
            return True
        return False

    # 1. Exact resource-id + text/desc match
    if want_id and (want_text or want_desc):
        hits = [
            it
            for it in items
            if it.get("id") == want_id
            and (
                (want_text and it.get("text") == want_text)
                or (want_desc and it.get("desc") == want_desc)
            )
        ]
        if hits:
            hits.sort(key=_norm_dist)
            return _to_tap(hits[0])

    # 2. Exact resource-id match (never match a node whose text/desc contradicts the selector!)
    if want_id:
        hits = [it for it in items if it.get("id") == want_id and not _text_conflicts(it)]
        if hits:
            hits.sort(key=_norm_dist)
            if len(hits) == 1 or _norm_dist(hits[0]) <= 0.22:
                return _to_tap(hits[0])

    # 3. Exact text or desc match (disambiguated by relative screen region)
    if want_text or want_desc:
        hits = [
            it
            for it in items
            if (want_text and it.get("text") == want_text)
            or (want_desc and it.get("desc") == want_desc)
        ]
        if hits:
            hits.sort(key=_norm_dist)
            if len(hits) == 1 or _norm_dist(hits[0]) <= 0.20:
                return _to_tap(hits[0])

    # 4. Near-region fuzzy text match (handles minor badge counts like "微信(3)")
    if want_text and len(want_text) >= 2:
        wl = want_text.casefold()
        hits = [
            it
            for it in items
            if it.get("text")
            and (wl in it["text"].casefold() or it["text"].casefold() in wl)
            and _norm_dist(it) <= 0.12
        ]
        if hits:
            hits.sort(key=_norm_dist)
            return _to_tap(hits[0])

    # 5. Anchor-verified icon tap (only when page anchors still match)
    if step.get("anchor_only") and rel_point:
        anchors = step.get("page_anchors") or []
        if anchors and _has_anchor_match(anchors, items):
            return {
                "kind": "tap",
                "points": [
                    max(0, min(w - 1, round(rel_point[0] * w))),
                    max(0, min(h - 1, round(rel_point[1] * h))),
                ],
                "label": want_text or want_desc,
            }
    return None


def needs_live_read(goal: str) -> bool:
    return bool(_READ_INTENT_RE.search(goal or ""))


def verify_terminal(skill: dict, package: str, items: list[dict]) -> bool:
    expected_pkg = skill.get("terminal_package") or ""
    if expected_pkg and package != expected_pkg:
        return False
    anchors = skill.get("terminal_anchors") or []
    if anchors and not _has_anchor_match(anchors, items):
        return False
    return True


class SkillStore:
    """Private, per-device, file-locked local store for compiled multi-step skills."""

    def __init__(self, path: Path | None = None, max_skills: int = 200, serial: str | None = None):
        if path is not None:
            self.path = path
        elif isinstance(serial, str) and serial.strip():
            digest = hashlib.sha256(serial.encode("utf8")).hexdigest()[:24]
            self.path = store.STATE / digest / "skills.json"
        else:
            self.path = store.STATE / "skills.json"
        self.max_skills = max(1, int(max_skills))

    def _lock(self) -> FileLock:
        private(self.path.parent)
        return FileLock(str(self.path.with_suffix(".lock")), timeout=3)

    def _load(self) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text("utf8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _save(self, data: dict[str, dict]) -> None:
        if len(data) > self.max_skills:
            ordered = sorted(
                data.items(),
                key=lambda kv: (kv[1].get("last_used", 0), kv[1].get("hits", 0)),
                reverse=True,
            )
            data = dict(ordered[: self.max_skills])
        private(self.path.parent)
        tmp = self.path.with_name(f"skills.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def lookup(self, goal: str) -> tuple[str, dict, list[str]] | None:
        key, slots = parse_goal_template(goal)
        if not key:
            return None
        with self._lock():
            data = self._load()
        entry = data.get(key)
        if not isinstance(entry, dict) or not entry.get("steps"):
            return None
        if entry.get("consecutive_misses", 0) >= 2:
            return None
        return key, entry, slots

    def record(
        self,
        goal: str,
        compiled_steps: list[dict],
        terminal_package: str,
        terminal_items: list[dict],
    ) -> None:
        if not compiled_steps:
            return
        key, _ = parse_goal_template(goal)
        if not key:
            return
        with self._lock():
            data = self._load()
            existing = data.get(key, {})
            data[key] = {
                "template": key,
                "steps": compiled_steps,
                "terminal_package": terminal_package or "",
                "terminal_anchors": _page_anchors(terminal_items, limit=4),
                "requires_live_read": needs_live_read(goal),
                "hits": existing.get("hits", 0),
                "consecutive_misses": 0,
                "updated_at": round(time.time()),
                "last_used": round(time.time()),
            }
            self._save(data)

    def mark_hit(self, key: str) -> None:
        with self._lock():
            data = self._load()
            if key in data:
                data[key]["hits"] = int(data[key].get("hits", 0)) + 1
                data[key]["consecutive_misses"] = 0
                data[key]["last_used"] = round(time.time())
                self._save(data)

    def mark_miss(self, key: str) -> None:
        with self._lock():
            data = self._load()
            if key in data:
                data[key]["consecutive_misses"] = int(data[key].get("consecutive_misses", 0)) + 1
                data[key]["last_used"] = round(time.time())
                self._save(data)
