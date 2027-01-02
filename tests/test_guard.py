import asyncio
from unittest.mock import AsyncMock, Mock

from PIL import Image

from phonestream import cli
from phonestream.config import load
from phonestream.core import store
from phonestream.core.guard import GuardPolicy, classify, classify_detail
from phonestream.models import client, decision
from phonestream.perception import ocr


def _setup_rig(monkeypatch, tmp_path, guard_toml="", serial="MY_PHONE", package="com.tencent.mm"):
    monkeypatch.setattr(store, "STATE", tmp_path)
    cfg_path = tmp_path / "config.toml"
    if guard_toml:
        cfg_path.write_text(guard_toml, encoding="utf8")
    config = load(cfg_path)
    device = Mock()
    device.adb.serial = serial
    device.adb.shell.return_value = "com.android.adbkeyboard/.AdbIME"
    device.focus.return_value = package
    image = Image.new("RGB", (400, 800), "white")
    device.frame.return_value = image
    monkeypatch.setattr(cli, "load", lambda: config)
    monkeypatch.setattr(cli, "Adb", lambda _: device.adb)
    monkeypatch.setattr(cli, "Device", lambda *args: device)
    monkeypatch.setattr(cli, "root_for", lambda _: tmp_path)
    monkeypatch.setattr(
        "phonestream.transport.device.FrameDiffWatcher.wait", lambda *a: (image, True)
    )
    monkeypatch.setattr(
        client, "predict", AsyncMock(return_value={"kind": "finish", "text": "done"})
    )
    return device, config


def test_strict_default_blocks_wechat_card_and_reports_reason(monkeypatch, tmp_path):
    device, _ = _setup_rig(monkeypatch, tmp_path)
    monkeypatch.setattr(
        ocr,
        "read",
        Mock(
            return_value=[
                dict(text="朋友权限", bounds=[20, 100, 180, 140]),
                dict(text="发消息", bounds=[20, 500, 180, 540]),
            ]
        ),
    )
    res = cli.execute("tap", points=[100, 520], auto_confirm=True)
    assert res["status"] == "paused_takeover"
    assert "权限" in res["takeover_reason"]
    device.backend.act.assert_not_called()


def test_balanced_mode_scopes_to_target_and_allows_passive_screens(monkeypatch, tmp_path):
    device, _ = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "balanced"
""",
    )
    items = [
        dict(text="微信支付", bounds=[20, 40, 180, 80]),
        dict(text="投诉", bounds=[20, 600, 140, 640]),
    ]
    monkeypatch.setattr(ocr, "read", Mock(return_value=items))
    # Tapping "投诉" away from "微信支付" succeeds.
    ok = cli.execute("tap", points=[80, 620])
    assert ok["status"] == "completed"
    device.backend.act.assert_called_once()

    # Tapping directly on "微信支付" still blocks in balanced (red_level = full).
    device.backend.act.reset_mock()
    blocked = cli.execute("tap", points=[80, 60], auto_confirm=True)
    assert blocked["status"] == "paused_takeover"
    assert "支付" in blocked["takeover_reason"]
    device.backend.act.assert_not_called()


def test_trusted_mode_allows_daily_wechat_and_blocks_only_critical_actions(monkeypatch, tmp_path):
    device, _ = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "trusted"
trusted_devices = ["MY_PHONE"]
""",
    )
    # 1. WeChat profile card ("朋友权限" + "发消息") and order complaint page run freely.
    items = [
        dict(text="朋友权限", bounds=[20, 100, 180, 140]),
        dict(text="微信支付", bounds=[20, 200, 180, 240]),
        dict(text="订单详情", bounds=[20, 260, 180, 300]),
        dict(text="投诉", bounds=[20, 500, 180, 540]),
        dict(text="提交", bounds=[20, 600, 180, 640]),
    ]
    monkeypatch.setattr(ocr, "read", Mock(return_value=items))

    # Yellow ("提交") auto-confirmed, tapping "朋友权限" allowed, typing complaint allowed.
    assert cli.execute("tap", points=[100, 120])["status"] == "completed"
    assert cli.execute("tap", points=[100, 620])["status"] == "completed"
    assert cli.execute("type", text="申请订单退款投诉")["status"] == "completed"
    # Goal containing "订单"/"权限" runs without blocking on observe.
    run_res = cli.execute("run", goal="打开微信订单页面并查看朋友权限", max_steps=2)
    assert run_res["status"] == "completed"

    # 2. Truly critical actions STILL pause for takeover!
    crit_items = [
        dict(text="立即支付", bounds=[20, 700, 200, 750]),
        dict(text="无障碍服务", bounds=[20, 300, 200, 340]),
    ]
    monkeypatch.setattr(ocr, "read", Mock(return_value=crit_items))
    pay_res = cli.execute("tap", points=[100, 720], auto_confirm=True)
    assert pay_res["status"] == "paused_takeover"
    assert "立即支付" in pay_res["takeover_reason"]

    acc_res = cli.execute("tap", points=[100, 320], auto_confirm=True)
    assert acc_res["status"] == "paused_takeover"
    assert "无障碍服务" in acc_res["takeover_reason"]

    # 3. OTP digits and typing on a password prompt STILL block!
    monkeypatch.setattr(ocr, "read", Mock(return_value=[dict(text="投诉内容", bounds=[20, 20, 160, 60])]))
    otp_res = cli.execute("type", text="482910", auto_confirm=True)
    assert otp_res["status"] == "paused_takeover"
    assert "otp_typing" in otp_res["takeover_reason"]

    monkeypatch.setattr(
        ocr, "read", Mock(return_value=[dict(text="请输入支付密码", bounds=[20, 20, 220, 60])])
    )
    pwd_res = cli.execute("type", text="mySecretPass", auto_confirm=True)
    assert pwd_res["status"] == "paused_takeover"
    assert "credential_prompt" in pwd_res["takeover_reason"]


def test_trusted_devices_mismatch_falls_back_to_strict(monkeypatch, tmp_path):
    device, _ = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "trusted"
trusted_devices = ["OWNER_PHONE"]
""",
        serial="FOREIGN_PHONE",
    )
    monkeypatch.setattr(
        ocr,
        "read",
        Mock(
            return_value=[
                dict(text="朋友权限", bounds=[20, 100, 180, 140]),
                dict(text="发消息", bounds=[20, 500, 180, 540]),
            ]
        ),
    )
    res = cli.execute("tap", points=[100, 520], auto_confirm=True)
    assert res["status"] == "paused_takeover"
    device.backend.act.assert_not_called()


def test_critical_action_confirm_allows_one_step_resume(monkeypatch, tmp_path):
    device, _ = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "trusted"
critical_action = "confirm"
""",
    )
    monkeypatch.setattr(
        ocr, "read", Mock(return_value=[dict(text="立即支付", bounds=[20, 700, 200, 750])])
    )
    # P0 invariant: fresh call with auto_confirm=True MUST STILL pause, never bypass critical!
    fresh_auto = cli.execute("tap-text", text="立即支付", auto_confirm=True)
    assert fresh_auto["status"] == "paused_confirm"
    assert "立即支付" in fresh_auto["takeover_reason"]
    device.backend.act.assert_not_called()

    otp_auto = cli.execute("type", text="482910", auto_confirm=True)
    assert otp_auto["status"] == "paused_confirm"
    device.backend.act.assert_not_called()

    # Explicitly resuming the paused critical session with --auto-confirm executes once.
    resumed = cli.execute("resume", session_id=fresh_auto["session_id"], auto_confirm=True)
    assert resumed["status"] == "completed"
    device.backend.act.assert_called_once()


def test_password_node_and_desc_never_bypass_guard():
    # P1: password node with empty text must STILL trigger critical red on type/tap!
    pwd_items = [dict(text="", bounds=[20, 100, 200, 150], password=True)]
    strict_v = classify_detail({"kind": "type", "text": "hello"}, pwd_items)
    assert strict_v.risk == "red" and strict_v.reason == "password_field"

    trusted = GuardPolicy.from_config({"guard": {"mode": "trusted"}})
    assert classify_detail({"kind": "type", "text": "hello"}, pwd_items, policy=trusted).risk == "red"
    assert (
        classify_detail({"kind": "tap", "points": [100, 120]}, pwd_items, policy=trusted).risk
        == "red"
    )

    # P1: desc containing critical payment text must also be scanned.
    desc_items = [dict(text="", desc="立即支付", bounds=[20, 700, 200, 750])]
    assert (
        classify_detail({"kind": "tap", "points": [100, 720]}, desc_items, policy=trusted).risk
        == "red"
    )


def test_wireless_adb_matches_trusted_devices_via_hardware_serial(monkeypatch):
    from phonestream.transport.adb import Adb

    adb = Adb("192.0.2.10:39655")
    monkeypatch.setattr(
        adb, "shell", lambda *args, **kw: "HW_TRUSTED_1" if args == ("getprop", "ro.serialno") else ""
    )
    cfg = {"guard": {"mode": "trusted", "trusted_devices": ["HW_TRUSTED_1"]}}
    assert adb.device_ids() == ("192.0.2.10:39655", "HW_TRUSTED_1")
    assert GuardPolicy.from_config(cfg, serial=adb.device_ids()).mode == "trusted"

    other = Adb("192.0.2.99:41234")
    monkeypatch.setattr(
        other, "shell", lambda *args, **kw: "OTHER_HW" if args == ("getprop", "ro.serialno") else ""
    )
    assert GuardPolicy.from_config(cfg, serial=other.device_ids()).mode == "strict"


def test_package_overrides_can_tighten_bank_apps_while_trusting_wechat(monkeypatch, tmp_path):
    _, cfg = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "trusted"
trusted_devices = ["MY_PHONE"]

[guard.package_overrides."*bank*"]
mode = "strict"
""",
    )
    items = [
        dict(text="支付记录", bounds=[20, 40, 160, 80]),
        dict(text="详情", bounds=[20, 500, 120, 540]),
    ]
    wechat_policy = GuardPolicy.from_config(cfg, serial="MY_PHONE", package="com.tencent.mm")
    bank_policy = GuardPolicy.from_config(cfg, serial="MY_PHONE", package="com.cmbchina.bank")

    assert classify({"kind": "tap", "points": [60, 520]}, items, policy=wechat_policy) == "green"
    assert classify({"kind": "tap", "points": [60, 520]}, items, policy=bank_policy) == "red"


def test_keyword_ignore_downgrade_and_extra_terms(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[guard]
mode = "strict"
red_ignore_terms = ["朋友权限"]
red_downgrade_to_yellow = ["登录"]
critical_extra_terms = ["解散群聊"]
""",
        encoding="utf8",
    )
    cfg = load(cfg_path)
    policy = GuardPolicy.from_config(cfg)

    # Masked ignore phrase passes, while unmasked "授予权限" still blocks.
    assert (
        classify(
            {"kind": "tap", "points": [10, 10]},
            [dict(text="朋友权限", bounds=[0, 0, 50, 50])],
            policy=policy,
        )
        == "green"
    )
    assert (
        classify(
            {"kind": "tap", "points": [10, 10]},
            [dict(text="授予权限", bounds=[0, 0, 50, 50])],
            policy=policy,
        )
        == "red"
    )
    # Downgraded red term becomes yellow unless another red term is also present.
    assert (
        classify_detail(
            {"kind": "tap", "points": [10, 10]},
            [dict(text="扫码登录", bounds=[0, 0, 50, 50])],
            policy=policy,
        ).risk
        == "yellow"
    )
    assert (
        classify_detail(
            {"kind": "tap", "points": [10, 10]},
            [dict(text="扫码登录并支付", bounds=[0, 0, 50, 50])],
            policy=policy,
        ).risk
        == "red"
    )
    # Extra custom critical term blocks.
    verdict = classify_detail(
        {"kind": "tap", "points": [10, 10]},
        [dict(text="解散群聊", bounds=[0, 0, 50, 50])],
        policy=policy,
    )
    assert verdict.risk == "red" and verdict.level == "critical" and verdict.matched == "解散群聊"


def test_off_mode_disables_keyword_and_decision_red_but_keeps_model_takeover(monkeypatch, tmp_path):
    _, cfg = _setup_rig(
        monkeypatch,
        tmp_path,
        """
[guard]
mode = "off"

[decision]
profile = "laya"
""",
    )
    policy = GuardPolicy.from_config(cfg, serial="MY_PHONE", package="com.tencent.mm")
    assert (
        classify(
            {"kind": "tap", "points": [10, 10]},
            [dict(text="立即支付", bounds=[0, 0, 50, 50])],
            policy=policy,
        )
        == "green"
    )
    assert classify({"kind": "type", "text": "123456"}, [], policy=policy) == "green"
    assert classify({"kind": "takeover"}, [], policy=policy) == "red"

    # System One decision skips safety_red auto-takeover when guard.red_level == "none".
    monkeypatch.setattr(
        decision.SystemOneDecisionClient,
        "ask",
        AsyncMock(
            return_value={
                "safety_red": {"noul": 0.99},
                "goal_done": {"noul": 0.1},
                "next_element": {"choice": "e0", "probabilities": {}, "confidence": 0.95},
            }
        ),
    )
    privacy = Mock(local_only=False, sensitive=False, rules={"sensitive_app_policy": "off"})
    action = asyncio.run(
        decision.decide(
            cfg,
            privacy,
            "点开订单",
            "com.tencent.mm",
            [],
            [dict(text="订单", bounds=[10, 10, 50, 50])],
            Image.new("RGB", (200, 200)),
            serial="MY_PHONE",
        )
    )
    assert action["kind"] == "tap"


def test_trusted_devices_glob_matches_rotating_wireless_adb_port(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[guard]
mode = "trusted"
trusted_devices = ["192.168.1.50:*", "adb-device123-*"]
""",
        encoding="utf8",
    )
    cfg = load(cfg_path)
    assert GuardPolicy.from_config(cfg, serial="192.168.1.50:39655").mode == "trusted"
    assert (
        GuardPolicy.from_config(
            cfg, serial="adb-device123-abc._adb-tls-connect._tcp"
        ).mode
        == "trusted"
    )
    assert GuardPolicy.from_config(cfg, serial="192.168.1.99:39655").mode == "strict"


def test_passive_login_banner_does_not_false_positive_in_strict_mode():
    # Passive WeChat top bar ("Mac已登录" / "Windows微信已登录") should not trip red_keyword: 登录
    banner_items = [
        dict(text="Mac已登录", bounds=[20, 140, 220, 180]),
        dict(text="微信(12)", bounds=[20, 60, 160, 100]),
    ]
    assert classify({"kind": "tap", "points": [100, 300]}, banner_items) == "green"

    win_items = [dict(text="Windows微信已登录", bounds=[20, 140, 260, 180])]
    assert classify({"kind": "tap", "points": [100, 300]}, win_items) == "green"

    # Real login prompt MUST still trigger red in strict mode
    login_items = [dict(text="登录微信", bounds=[20, 500, 220, 560])]
    verdict = classify_detail({"kind": "tap", "points": [100, 530]}, login_items)
    assert verdict.risk == "red" and verdict.reason == "red_keyword" and verdict.matched == "登录"

