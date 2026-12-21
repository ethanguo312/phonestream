import base64
import json
import re
import time

import httpx

from phonestream.config import headers, local
from phonestream.transport.device import jpeg, scaled

_TAP_GOAL_RE = re.compile(
    r'^(?:点击|点按|tap(?:-text|-visual)?)\s*[(（"“]*([^"”）)]+)[)"”）]*$',
    re.IGNORECASE,
)
_MULTI_STEP_RE = re.compile(
    r"(?:然后|接着|之后|随后|完后|并且|并|再|，|,|;|；|。|\n|\band\b|\bthen\b)",
    re.IGNORECASE,
)
_BBOX_RE = re.compile(r"\{[^{}]*\"bbox_2d\"[^{}]*\}", re.DOTALL)

_AVAIL_CACHE: dict[tuple[str, str], tuple[bool, float]] = {}
_AVAIL_TTL_S = 60.0


def single_tap_target(goal: str) -> str | None:
    """Return a concrete single-step tap target, rejecting multi-step goals."""
    text = (goal or "").strip()
    match = _TAP_GOAL_RE.fullmatch(text)
    if not match:
        return None
    target = match[1].strip()
    if not target or _MULTI_STEP_RE.search(target):
        return None
    return target


def reset_cache() -> None:
    _AVAIL_CACHE.clear()


def _matches_model(expected: str, names: list[str]) -> bool:
    if expected in names:
        return True
    base = expected.split(":", 1)[0]
    return any(n == base or n.split(":", 1)[0] == base for n in names)


async def available(cfg: dict) -> bool:
    enabled = cfg.get("enabled", False)
    if enabled is False:
        return False
    if enabled is True:
        return True
    if enabled != "auto":
        return False
    base_url = cfg["base_url"].rstrip("/")
    model = cfg.get("model", "")
    if not model:
        return False
    key = (base_url, model)
    now = time.monotonic()
    cached = _AVAIL_CACHE.get(key)
    if cached and cached[1] > now:
        return cached[0]
    ok = False
    try:
        async with httpx.AsyncClient(timeout=0.4, trust_env=False) as http:
            resp = await http.get(f"{base_url}/models", headers=headers(cfg))
            if resp.status_code == 200:
                names = [m.get("id", "") for m in resp.json().get("data", []) if isinstance(m, dict)]
                ok = _matches_model(model, names)
    except Exception:
        ok = False
    _AVAIL_CACHE[key] = (ok, now + _AVAIL_TTL_S)
    return ok


def parse_bbox(raw: str, frame_size: tuple[int, int]) -> list[int] | None:
    match = _BBOX_RE.search(raw or "")
    if not match:
        return None
    try:
        bbox = json.loads(match.group(0)).get("bbox_2d")
    except (ValueError, AttributeError):
        return None
    if not isinstance(bbox, list) or len(bbox) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000):
        return None
    fw, fh = frame_size
    px = min(fw - 1, max(0, round((x1 + x2) / 2000.0 * fw)))
    py = min(fh - 1, max(0, round((y1 + y2) / 2000.0 * fh)))
    return [px, py]


async def locate(config: dict, privacy, target: str, image, calls: dict | None = None) -> dict | None:
    cfg = config.get("grounding") or {}
    if not cfg.get("model"):
        return None
    if privacy is not None and privacy.sensitive and not local(cfg):
        return None
    if not await available(cfg):
        return None
    short_edge = int(cfg.get("image_short_edge") or config["general"]["image_short_edge"])
    view = scaled(image.convert("RGB") if image.mode != "RGB" else image, short_edge)
    b64 = base64.b64encode(jpeg(view, config["general"]["jpeg_quality"])).decode()
    prompt = (
        f'Locate "{target}" in this screenshot and output its bounding box as JSON: '
        '{"bbox_2d": [x1, y1, x2, y2]}.'
    )
    timeout_s = max(0.5, float(cfg.get("timeout_ms", 5000)) / 1000.0)
    if calls is not None:
        calls["grounding"] = calls.get("grounding", 0) + 1
    try:
        async with httpx.AsyncClient(timeout=timeout_s, trust_env=False) as http:
            resp = await http.post(
                f"{cfg['base_url'].rstrip('/')}/chat/completions",
                headers=headers(cfg),
                json={
                    "model": cfg["model"],
                    "temperature": 0.0,
                    "max_tokens": 48,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                                },
                                {"type": "text", "text": prompt},
                            ],
                        }
                    ],
                },
            )
            resp.raise_for_status()
            raw = resp.json()["choices"][0]["message"]["content"]
    except Exception:
        return None
    points = parse_bbox(raw, image.size)
    if not points:
        return None
    return {"kind": "tap", "points": points, "label": target}
