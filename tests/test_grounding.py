import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw

from phonestream.config import load
from phonestream.core.session import Session
from phonestream.core.store import new_id
from phonestream.models import client, grounding
from phonestream.router.policy import Privacy


@pytest.mark.parametrize(
    ("goal", "expected"),
    [
        ("点击右上角问号帮助图标", "右上角问号帮助图标"),
        ("点按 蓝牙开关", "蓝牙开关"),
        ("tap search icon", "search icon"),
        ("tap-visual 返回按钮", "返回按钮"),
        ("点击蓝牙并关闭", None),
        ("点击设置然后打开蓝牙", None),
        ("tap Settings and open Wi-Fi", None),
        ("蓝牙现在开着吗", None),
        ("打开微信发消息", None),
    ],
)
def test_single_tap_target_routing(goal, expected):
    assert grounding.single_tap_target(goal) == expected


def test_parse_bbox_scales_and_rejects_invalid():
    assert grounding.parse_bbox('{"bbox_2d": [100, 200, 300, 400]}', (1200, 2600)) == [240, 780]
    assert grounding.parse_bbox('{"bbox_2d": [500, 200, 300, 400]}', (1200, 2600)) is None
    assert grounding.parse_bbox('{"bbox_2d": [0, 0, 1200, 400]}', (1200, 2600)) is None
    assert grounding.parse_bbox("no json here", (1200, 2600)) is None


def test_locate_blocks_cloud_grounding_on_sensitive_app(tmp_path):
    cfg = load(tmp_path / "empty")
    cfg["grounding"].update(
        enabled=True,
        base_url="https://api.example.com/v1",
        model="cloud-grounder",
        is_local=False,
    )
    privacy = Privacy(cfg, None, False)
    privacy.observe("com.tencent.mm")
    img = Image.new("RGB", (600, 1200), "white")
    calls = {}
    assert asyncio.run(grounding.locate(cfg, privacy, "搜索图标", img, calls=calls)) is None
    assert calls == {}


def _make_session(monkeypatch, tmp_path, goal, frames, grounding_action, vlm_action=None):
    monkeypatch.setattr("phonestream.core.store.STATE", tmp_path)
    cfg = load(tmp_path / "empty")
    cfg["decision"]["enabled"] = False
    device = Mock()
    device.adb.serial = "emu-1"
    device.focus.return_value = "com.android.settings"
    it = iter(frames)
    last = frames[-1]
    device.frame.side_effect = lambda: next(it, last)
    device.physical.return_value = (1200, 2600)

    controls = Mock()
    controls.device = device
    controls.timeout = 0.01
    controls.target.side_effect = ValueError("Text target not found")
    controls.watcher.wait.side_effect = lambda dev, *args, **kwargs: (
        True,
        dev.frame(),
    )
    controls.apply.return_value = "completed"
    controls.ime.close = Mock()

    monkeypatch.setattr("phonestream.core.session.ocr.read", lambda _img: [])
    monkeypatch.setattr(grounding, "locate", AsyncMock(return_value=grounding_action))
    vlm_mock = AsyncMock(return_value=vlm_action or {"kind": "finish", "text": "vlm_done"})
    monkeypatch.setattr(client, "predict", vlm_mock)
    session = Session(new_id(), controls, cfg, {"goal": goal, "max_steps": 3})
    return session, vlm_mock, controls


def test_session_grounding_fast_completes_when_screen_progresses(monkeypatch, tmp_path):
    before = Image.new("RGB", (600, 1200), "white")
    after = Image.new("RGB", (600, 1200), "white")
    draw = ImageDraw.Draw(after)
    draw.rectangle([40, 80, 560, 500], fill="black")
    draw.rectangle([100, 650, 500, 1050], fill="gray")
    session, vlm_mock, controls = _make_session(
        monkeypatch,
        tmp_path,
        "点击右上角问号图标",
        [before, before, after],
        {"kind": "tap", "points": [550, 100], "label": "右上角问号图标"},
    )
    result = asyncio.run(session.run())
    assert result["status"] == "completed"
    assert result["route_breakdown"]["grounding_fast"] == 1
    assert result["route_breakdown"]["vlm_fast"] == 0
    assert vlm_mock.await_count == 0
    controls.apply.assert_called_once()


def test_session_grounding_falls_back_to_vlm_when_no_progress(monkeypatch, tmp_path):
    same = Image.new("RGB", (600, 1200), "white")
    session, vlm_mock, _ = _make_session(
        monkeypatch,
        tmp_path,
        "点击右上角问号图标",
        [same, same, same, same],
        {"kind": "tap", "points": [550, 100], "label": "右上角问号图标"},
        vlm_action={"kind": "finish", "text": "recovered"},
    )
    result = asyncio.run(session.run())
    assert result["status"] == "completed"
    assert result["summary"] == "recovered"
    assert result["route_breakdown"]["grounding_fast"] == 1
    assert result["route_breakdown"]["vlm_fast"] == 1
    assert vlm_mock.await_count == 1
