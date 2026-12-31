import pytest

from phonestream.config import load, local
from phonestream.transport import server


def test_discovery(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".omlx").mkdir()
    (tmp_path / ".omlx/settings.json").write_text(
        '{"server":{"port":8123},"auth":{"api_key":"test"}}'
    )
    config = tmp_path / "config.toml"
    assert load(config)["profiles"]["local"]["api_key"] == "test"
    config.write_text('[profiles.local]\nbase_url="https://example.org"')
    profile = load(config)["profiles"]["local"]
    assert not local(profile) and not profile["api_key"]
    config.write_text('[privacy]\nsensitive_app_policy="typo"')
    with pytest.raises(ValueError):
        load(config)


def test_corrupt_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "JAR", tmp_path / "jar")
    server.JAR.write_bytes(b"bad")
    assert not server.cached()


def test_spec_toml_matches_decision_defaults(tmp_path):
    import tomllib
    from pathlib import Path

    spec = (Path(__file__).parents[1] / "docs/SPEC.md").read_text("utf8")
    example = tomllib.loads(spec.split("```toml")[1].split("```")[0])
    assert example["decision"] == load(tmp_path / "empty")["decision"]
    assert example["profiles"]["magpie_gemini"]["is_local"] is False


@pytest.mark.parametrize(
    "snippet",
    [
        '[guard]\nmode = "unknown"\n',
        '[guard]\nunknown_key = true\n',
        '[guard]\nmatch_scope = "global"\n',
        '[guard]\ntarget_padding_px = 999\n',
        '[guard]\ntarget_padding_px = true\n',
        '[guard]\nblock_passive_red = "yes"\n',
        '[guard]\nred_level = "high"\n',
        '[guard]\ncritical_action = "skip"\n',
        '[guard]\ntrusted_devices = [""]\n',
        '[guard]\nred_ignore_terms = [123]\n',
        '[guard.package_overrides."com.tencent.mm"]\nmatch_scop = "target"\n',
    ],
)
def test_guard_config_validation(tmp_path, snippet):
    cfg = tmp_path / "config.toml"
    cfg.write_text(snippet, encoding="utf8")
    with pytest.raises(ValueError):
        load(cfg)


def test_guard_config_defaults_and_merge(tmp_path):
    defaults = load(tmp_path / "missing")["guard"]
    assert defaults["mode"] == "strict"
    assert defaults["trusted_devices"] == []
    assert defaults["package_overrides"] == {}

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[guard]
mode = "trusted"
trusted_devices = ["SER123"]
red_ignore_terms = ["朋友权限"]

[guard.package_overrides."*bank*"]
mode = "strict"
""",
        encoding="utf8",
    )
    loaded = load(cfg)["guard"]
    assert loaded["mode"] == "trusted"
    assert loaded["trusted_devices"] == ["SER123"]
    assert loaded["red_ignore_terms"] == ["朋友权限"]
    assert loaded["package_overrides"]["*bank*"]["mode"] == "strict"
