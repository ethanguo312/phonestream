from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from phonestream import cli
from phonestream.config import load
from phonestream.core import store
from phonestream.core.skills import (
    SkillStore,
    compile_step,
    parse_goal_template,
    resolve_step,
)
from phonestream.models import client, local_decision
from phonestream.perception import ocr
from phonestream.perception.tree import UiTreeReader
from phonestream.router.registry import DeepLinkRegistry
from phonestream.transport.a11y import scale_nodes


def test_parse_goal_template_and_slot_replay_across_resolutions():
    key1, slots1 = parse_goal_template("请打开淘宝搜索「蓝牙耳机」！")
    key2, slots2 = parse_goal_template("打开淘宝搜索“机械键盘”")
    assert key1 == key2 == "打开淘宝搜索{slot0}"
    assert slots1 == ["蓝牙耳机"]
    assert slots2 == ["机械键盘"]

    items_720 = [
        dict(text="我", bounds=[40, 120, 100, 160]),  # top chat message
        dict(text="我", id="com.tencent.mm:id/tab_me", bounds=[580, 1450, 680, 1540]),  # bottom tab
    ]
    step = compile_step(
        {"kind": "tap", "points": [630, 1495]},
        "com.tencent.mm",
        items_720,
        (720, 1568),
        [],
    )
    assert step is not None
    assert step["selector"]["id"] == "com.tencent.mm:id/tab_me"
    assert step["selector"]["text"] == "我"

    # Replay on a different screen resolution (1080x2400) with duplicate "我" labels!
    items_1080 = [
        dict(text="我", bounds=[60, 200, 140, 260]),
        dict(text="我", bounds=[870, 2220, 1020, 2360]),  # no id (e.g. OCR fallback)
    ]
    resolved = resolve_step(step, items_1080, (1080, 2400), [])
    assert resolved is not None
    assert resolved["kind"] == "tap"
    assert 870 <= resolved["points"][0] <= 1020
    assert 2220 <= resolved["points"][1] <= 2360


def test_anchor_only_icon_tap_rejects_mismatched_screen():
    items = [dict(text="蓝牙", bounds=[20, 80, 120, 120])]
    step = compile_step({"kind": "tap", "points": [650, 60]}, "com.android.settings", items, (720, 1568), [])
    assert step is not None and step["anchor_only"] is True
    # Matching screen anchor allows icon tap.
    assert resolve_step(step, items, (720, 1568), []) is not None
    # Completely different screen refuses blind coordinate tap.
    assert resolve_step(step, [dict(text="首页", bounds=[20, 80, 120, 120])], (720, 1568), []) is None


def test_skill_store_record_hit_and_evict_after_two_misses(tmp_path):
    st = SkillStore(path=tmp_path / "skills.json", max_skills=10)
    st.record("打开设置进入显示", [{"kind": "intent", "text": "android.settings.SETTINGS", "expected_package": ""}], "com.android.settings", [])
    hit = st.lookup("打开设置进入显示")
    assert hit is not None
    key, _, _ = hit
    st.mark_hit(key)
    assert st.lookup("打开设置进入显示") is not None
    st.mark_miss(key)
    assert st.lookup("打开设置进入显示") is not None
    st.mark_miss(key)
    assert st.lookup("打开设置进入显示") is None


def test_session_records_and_replays_skill_with_guardrail_and_live_read(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "STATE", tmp_path)
    config = load(tmp_path / "empty")
    device = Mock()
    device.adb.serial = "fake"
    device.adb.shell.return_value = ""
    device.focus.return_value = "com.example.app"
    image = Image.new("RGB", (400, 800), "white")
    device.frame.return_value = image
    monkeypatch.setattr(cli, "load", lambda: config)
    monkeypatch.setattr(cli, "Adb", lambda _: device.adb)
    monkeypatch.setattr(cli, "Device", lambda *args: device)
    monkeypatch.setattr(cli, "root_for", lambda _: tmp_path)
    monkeypatch.setattr(
        "phonestream.transport.device.FrameDiffWatcher.wait", lambda *a: (image, True)
    )

    # Cold run: 2 VLM steps (tap "入口" -> finish)
    screen_step = {"n": 0}

    def read_ocr(_img):
        if screen_step["n"] == 0:
            return [dict(text="入口", bounds=[40, 200, 160, 260])]
        return [dict(text="目标页详情", bounds=[40, 100, 200, 160])]

    def act_side_effect(*args):
        screen_step["n"] += 1

    device.backend.act.side_effect = act_side_effect
    monkeypatch.setattr(ocr, "read", read_ocr)
    predict_mock = AsyncMock(
        side_effect=[
            {"kind": "tap", "points": [100, 230], "label": "入口"},
            {"kind": "finish", "text": "已到达入口"},
        ]
    )
    monkeypatch.setattr(client, "predict", predict_mock)

    cold = cli.execute("run", goal="进入入口页")
    assert cold["status"] == "completed"
    assert cold["model_calls"]["vision"] == 2
    assert list(tmp_path.rglob("skills.json"))

    # Warm run: pure navigation replays with 0 VLM calls!
    screen_step["n"] = 0
    predict_mock.reset_mock()
    warm = cli.execute("run", goal="进入入口页")
    assert warm["status"] == "completed"
    assert warm["route_breakdown"]["skill_replay"] == 1
    assert warm["model_calls"]["vision"] == 0
    predict_mock.assert_not_awaited()

    # P1: Replay false-success check — if screen fails to reach terminal anchor/progress, hand off!
    screen_step["n"] = 0
    device.backend.act.side_effect = None  # screen never progresses to "目标页详情"
    predict_mock.side_effect = [{"kind": "finish", "text": "vlm_healed"}]
    healed = cli.execute("run", goal="进入入口页")
    assert healed["status"] == "completed"
    assert healed["summary"] == "vlm_healed"
    assert healed["model_calls"]["vision"] == 1

    # Guardrail invariant: if a red keyword appears on replay, it STILL blocks!
    screen_step["n"] = 0
    monkeypatch.setattr(ocr, "read", lambda _img: [dict(text="入口 立即支付", bounds=[40, 200, 160, 260])])
    blocked = cli.execute("run", goal="进入入口页", auto_confirm=True)
    assert blocked["status"] == "paused_takeover"


def test_resolve_step_rejects_conflicting_text_with_shared_id_and_checks_anchors():
    # P1: shared RecyclerView resource-id must NOT click "乙方" when selector wants "丙方"!
    step = {
        "kind": "tap",
        "selector": {
            "id": "com.app:id/row_title",
            "text": "丙方",
            "desc": "",
            "rel_point": [0.5, 0.5],
        },
        "anchor_only": False,
        "page_anchors": ["联系人"],
    }
    wrong_items = [dict(text="乙方", id="com.app:id/row_title", bounds=[40, 380, 360, 440])]
    assert resolve_step(step, wrong_items, (400, 800), []) is None

    # P1: type and swipe require page_anchors match before executing.
    type_step = {
        "kind": "type",
        "text": "{slot0}",
        "page_anchors": ["搜索框"],
    }
    assert resolve_step(type_step, [dict(text="错误页", bounds=[0, 0, 100, 40])], (400, 800), ["耳机"]) is None
    assert resolve_step(type_step, [dict(text="搜索框", bounds=[0, 0, 100, 40])], (400, 800), ["耳机"]) == {
        "kind": "type",
        "text": "耳机",
    }
    # P1: unparameterized literal type text is never compiled into skills.
    assert compile_step({"kind": "type", "text": "机密输入"}, "com.app", [], (400, 800), []) is None


def test_read_only_blocks_mutations_and_strict_no_act_blocks_deeplink(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "STATE", tmp_path)
    config = load(tmp_path / "empty")
    device = Mock()
    device.adb.serial = "fake"
    device.adb.shell.return_value = ""
    device.focus.return_value = "com.example.app"
    image = Image.new("RGB", (400, 800), "white")
    device.frame.return_value = image
    monkeypatch.setattr(cli, "load", lambda: config)
    monkeypatch.setattr(cli, "Adb", lambda _: device.adb)
    monkeypatch.setattr(cli, "Device", lambda *args: device)
    monkeypatch.setattr(cli, "root_for", lambda _: tmp_path)
    monkeypatch.setattr(
        "phonestream.transport.device.FrameDiffWatcher.wait", lambda *a: (image, True)
    )
    monkeypatch.setattr(ocr, "read", lambda _img: [dict(text="详情页", bounds=[20, 20, 120, 60])])

    # P1: "进入详情页，只读，不要修改" must reject `type` even though it has navigation verb "进入".
    monkeypatch.setattr(client, "predict", AsyncMock(return_value={"kind": "type", "text": "修改"}))
    res = cli.execute("run", goal="进入详情页，只读，不要修改", max_steps=1)
    assert res["status"] == "paused_takeover"
    device.backend.act.assert_not_called()

    # P1: "微信查看最近消息，禁止任何操作" must NOT launch WeChat via DeepLink!
    monkeypatch.setattr(client, "predict", AsyncMock(return_value={"kind": "finish", "text": "ok"}))
    res2 = cli.execute("run", goal="微信查看最近消息，禁止任何操作", max_steps=1)
    assert res2["status"] == "completed"
    assert res2["route_breakdown"]["deeplink"] == 0


def test_battery_uses_scale_and_charging_status():
    adb = Mock()
    adb.shell.return_value = "  level: 120\n  scale: 200\n  status: 4\n  USB powered: true\n"
    bat = local_decision.resolve_os_query("现在电量多少", adb)
    assert bat is not None
    assert bat["data"]["battery_level"] == 60
    assert bat["data"]["charging"] is False
    assert bat["text"] == "当前电量 60%"


def test_scale_nodes_and_tree_reader_a11y_fast_path():
    raw_nodes = [
        {"text": "蓝牙", "pkg": "com.android.settings", "bounds": [40, 100, 200, 160], "id": "android:id/title"},
        {"text": "secret", "pkg": "com.android.settings", "bounds": [40, 200, 200, 260], "pwd": True},
        # MIUI outer row Switch (real checked=True) wrapping inner unlabeled switch_widget (dropped)
        {"text": "", "cls": "android.widget.Switch", "pkg": "com.android.settings", "bounds": [880, 90, 1120, 170], "check": True, "checked": True},
        {"text": "", "cls": "android.widget.Switch", "pkg": "com.android.settings", "bounds": [900, 100, 1100, 160], "check": True, "checked": False},
    ]
    scaled = scale_nodes(raw_nodes, (600, 1300), (1200, 2600))
    assert scaled[0]["text"] == "蓝牙"
    assert scaled[0]["bounds"] == [20, 50, 100, 80]
    assert scaled[1]["text"] == "" and scaled[1]["password"] is True

    fake_a11y = Mock()
    fake_a11y.dump.return_value = {"ok": True, "package": "com.android.settings", "nodes": raw_nodes}
    fake_adb = Mock()
    reader = UiTreeReader(fake_adb, a11y=fake_a11y)
    items = reader.read()
    assert len(items) == 1 and items[0]["text"] == "蓝牙"
    assert reader.switch_state("com.android.settings", {"蓝牙"}) is True
    fake_adb.run.assert_not_called()


def test_os_read_only_fast_paths():
    adb = Mock()
    adb.shell.side_effect = lambda *args: (
        "1"
        if args == ("settings", "get", "global", "bluetooth_on")
        else "  level: 84\n  USB powered: true\n"
        if args == ("dumpsys", "battery")
        else "128"
        if args == ("settings", "get", "system", "screen_brightness")
        else ""
    )
    bt = local_decision.resolve_os_query("查看蓝牙状态", adb, package="com.miui.home")
    assert bt is not None and bt["text"] == "蓝牙已开启" and bt["data"]["source"] == "os_shell"
    # Does NOT short-circuit when user explicitly asked to open Bluetooth settings.
    assert local_decision.resolve_os_query("打开蓝牙设置，查看蓝牙状态", adb, package="com.miui.home") is None
    # Works from any foreground package when user only asks for status (not to open Settings).
    bt_in_settings = local_decision.resolve_os_query("查看蓝牙状态", adb, package="com.android.settings")
    assert bt_in_settings is not None and bt_in_settings["text"] == "蓝牙已开启"

    bat = local_decision.resolve_os_query("现在电量多少", adb)
    assert bat is not None and bat["data"]["battery_level"] == 84 and bat["data"]["charging"] is True
    br = local_decision.resolve_os_query("查看当前屏幕亮度", adb)
    assert br is not None and br["data"]["screen_brightness"] == 128


def test_deeplink_registry_multistep_continuations():
    reg = DeepLinkRegistry()
    assert reg.resolve("打开系统设置，进入我的设备页面")["text"] == "android.settings.SETTINGS"
    assert reg.resolve("打开微信，点击底部的我，再点击服务") == {"kind": "package", "text": "com.tencent.mm"}
    assert reg.resolve("打开支付宝查看账单") == {"kind": "package", "text": "com.eg.android.AlipayGphone"}


@pytest.mark.parametrize(
    "snippet",
    [
        "[skills]\nenabled = 'yes'\n",
        "[skills]\nmax_skills = 0\n",
        "[skills]\nstep_timeout_ms = 50\n",
    ],
)
def test_skills_config_validation(tmp_path, snippet):
    p = tmp_path / "config.toml"
    p.write_text(snippet, encoding="utf8")
    with pytest.raises(ValueError):
        load(p)
