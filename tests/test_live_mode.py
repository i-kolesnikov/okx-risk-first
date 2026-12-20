"""Live mode is an explicit opt-in: config [live] enabled = true AND --live per command.

Nothing here touches an exchange: reads replay recorded demo data, writes are simulated.
"""
import json

import pytest

import daily_check
import execute
import size
from okx_client import OkxClient, OkxSafetyError
from rf_config import ConfigError, LIVE_BANNER, load_config, select_environment
from test_execute import FakeExchange, env, run  # noqa: F401


@pytest.fixture
def live_cfg(tmp_path):
    path = tmp_path / "live.toml"
    path.write_text('[live]\nenabled = true\nprofile = "main"\n', encoding="utf-8")
    return str(path)


@pytest.fixture
def demo_cfg(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[risk]\nopen_positions_warn = 5\n', encoding="utf-8")
    return str(path)


# -- client ------------------------------------------------------------------
def test_client_is_demo_unless_built_live():
    assert OkxClient().command_line(["account", "balance"]) == \
        ["okx", "--demo", "account", "balance", "--json"]
    line = OkxClient(profile="main", live=True).command_line(["account", "balance"])
    assert line == ["okx", "--profile", "main", "--live", "account", "balance", "--json"]
    assert "--demo" not in line


@pytest.mark.parametrize("flag", ["--live", "--demo"])
def test_callers_cannot_switch_environment_through_arguments(flag):
    for client in (OkxClient(), OkxClient(live=True)):
        with pytest.raises(OkxSafetyError):
            client._check(["market", "ticker", "SOL-USDT-SWAP", flag], allow_write=False)


def test_live_client_still_refuses_writes_without_allow_write():
    with pytest.raises(OkxSafetyError):
        OkxClient(live=True)._check(["swap", "place", "--instId", "SOL-USDT-SWAP"], allow_write=False)
    with pytest.raises(OkxSafetyError):
        OkxClient(live=True)._check(["account", "transfer"], allow_write=True)


# -- environment selection ------------------------------------------------------
def test_demo_is_the_default_environment(demo_cfg):
    cfg = load_config(demo_cfg)
    assert cfg["live"]["enabled"] is False
    assert select_environment(cfg) == {"profile": "", "live": False}
    assert cfg["environment"] == "demo"


def test_live_flag_without_config_opt_in_is_refused(demo_cfg):
    with pytest.raises(ConfigError, match="not enabled"):
        select_environment(load_config(demo_cfg), live=True)


def test_config_opt_in_without_flag_stays_demo(live_cfg):
    cfg = load_config(live_cfg)
    assert select_environment(cfg, live=False)["live"] is False
    assert cfg["risk"]["max_risk_per_trade_pct"] == 3.0


def test_live_needs_both_and_lowers_the_risk_cap(live_cfg):
    cfg = load_config(live_cfg)
    assert select_environment(cfg, live=True) == {"profile": "main", "live": True}
    assert cfg["environment"] == "live"
    assert cfg["risk"]["max_risk_per_trade_pct"] == 1.0
    assert all(p["risk_pct"] <= 1.0 for p in cfg["presets"].values())


def test_live_cap_cannot_exceed_the_normal_cap(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[live]\nenabled = true\nmax_risk_per_trade_pct = 10\n", encoding="utf-8")
    cfg = load_config(str(path))
    select_environment(cfg, live=True)
    assert cfg["risk"]["max_risk_per_trade_pct"] == 3.0


# -- executor ----------------------------------------------------------------
def test_demo_preview_is_marked_demo(env, capsys, demo_cfg):
    fx = FakeExchange()
    code, out = run(capsys, fx, "--config", demo_cfg)
    assert code == 0 and out["environment"] == "demo" and out["demo"] is True
    assert "banner" not in out
    assert all(" --demo " in c["command"] and "--live" not in c["command"] for c in out["commands"])


def test_live_flag_without_opt_in_sends_nothing(env, capsys, demo_cfg):
    fx = FakeExchange(live=True)
    code, out = run(capsys, fx, "--config", demo_cfg, "--live", "--confirm")
    assert code == 1 and out["sent"] is False and "not enabled" in out["error"]
    assert fx.writes == []


def test_live_preview_has_banner_and_live_commands(env, capsys, live_cfg):
    fx = FakeExchange(live=True, profile="main")
    code, out = run(capsys, fx, "--config", live_cfg, "--live")
    assert code == 0, out
    assert out["environment"] == "live" and out["demo"] is False
    assert out["banner"] == LIVE_BANNER
    assert list(out)[:2] == ["environment", "banner"]          # the banner comes first
    assert out["sent"] is False and out["confirm_required"] is True and fx.writes == []
    assert "LIVE" in out["next"] and "--confirm" in out["next"]
    assert out["commands"]
    for c in out["commands"]:
        assert c["command"].startswith("okx --profile main --live ") and "--demo" not in c["command"]


def test_live_preview_alone_never_sends(env, capsys, live_cfg):
    fx = FakeExchange(live=True, profile="main")
    run(capsys, fx, "--config", live_cfg, "--live")
    assert fx.writes == []


def test_live_blocks_risk_above_the_live_cap(env, capsys, live_cfg):
    fx = FakeExchange(live=True, profile="main")
    code, out = run(capsys, fx, "--config", live_cfg, "--live", "--risk", "2%", "--confirm")
    assert code == 2 and out["blocked"] is True and fx.writes == []
    assert any(b["code"] == "risk_above_hard_max" for b in out["block_reasons"])


def test_live_orders_keep_stop_and_builder_code(env, capsys, live_cfg):
    fx = FakeExchange(live=True, profile="main")
    code, out = run(capsys, fx, "--config", live_cfg, "--live", "--confirm")
    assert code == 0 and out["environment"] == "live" and out["sent"] is True
    entry = next(w for w in fx.writes if w[:2] == ["swap", "place"])
    assert "--slTriggerPx" in entry and "--aiBuilderCode" in entry


def test_flag_and_client_environment_must_match(env, capsys, live_cfg):
    demo_client = FakeExchange()
    code, out = run(capsys, demo_client, "--config", live_cfg, "--live", "--confirm")
    assert code == 1 and "does not match" in out["error"] and demo_client.writes == []


# -- read scripts -------------------------------------------------------------
def test_read_scripts_report_their_environment(capsys, replay_env, live_cfg, demo_cfg):
    args = ["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop=-2%", "--tp", "2R", "--preset", "none"]
    assert size.main([*args, "--config", demo_cfg]) == 0
    assert json.loads(capsys.readouterr().out)["environment"] == "demo"
    assert size.main([*args, "--config", live_cfg, "--live"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["environment"] == "live" and out["banner"] == LIVE_BANNER
    assert size.main([*args, "--config", demo_cfg, "--live"]) == 1
    assert "not enabled" in json.loads(capsys.readouterr().out)["error"]
    assert daily_check.main(["--config", demo_cfg]) == 0
    assert json.loads(capsys.readouterr().out)["environment"] == "demo"
