"""Presets (intraday / swing / runner), R:R rules, structure and ATR stops, trailing tranches."""
import argparse
from dataclasses import replace
from decimal import Decimal as Dec

import pytest

import execute
from rf_config import ConfigError, load_config, resolve_preset
from size import SizeError, build_request, compute_plan
from targets import TargetError, parse_spec, parse_take_profits, resolve_price, TradeContext
from test_execute import CODE, FakeExchange, run as run_execute

ATR_4H = Dec("1.2")


def codes(items):
    return [i["code"] for i in items]


def args_for(**over):
    base = dict(preset=None, risk=None, tp=None, be_after=None, stop=None, target_profit=None,
                mgn_mode="cross", force_rr=False, levels=None, stop_buffer_atr=None)
    base.update(over)
    return argparse.Namespace(**base)


def plan(mkt, side, **over):
    cfg = load_config()
    mkt = replace(mkt, atr_stop=ATR_4H, atr_stop_bar="4H")
    req = build_request(args_for(**over), cfg, side=side, entry="market", entry_type=None,
                        leverage=None)
    return compute_plan(req, mkt), mkt


@pytest.fixture(autouse=True)
def no_local_config(monkeypatch):
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)
    monkeypatch.delenv("OKX_AI_BUILDER_CODE", raising=False)


# ── parsing ──────────────────────────────────────────────────────────────────
def test_trailing_spec_parses():
    assert (parse_spec("trail2.5atr").kind, parse_spec("trail2.5atr").value) == ("trail_atr", Dec("2.5"))
    assert (parse_spec("Trail 3 ATR").kind, parse_spec("trailing3%").value) == ("trail_atr", Dec("0.03"))
    levels, _ = parse_take_profits("25%@2R, 25%@4R, 50%@trail2.5atr")
    assert [lv.spec.kind for lv in levels] == ["r", "r", "trail_atr"]
    assert sum(lv.fraction for lv in levels) == 1
    with pytest.raises(TargetError):
        parse_spec("trail0atr")
    with pytest.raises(TargetError):   # a trailing stop has no fixed price
        resolve_price(parse_spec("trail2atr"), TradeContext(side="long", entry=Dec(60)), "tp")


# ── the three presets, long and short ────────────────────────────────────────
PRESETS = {
    # name: (risk %, [(share %, R) fixed], [(share %, ATR multiple) trailing], be_after, be in R)
    "intraday": (Dec("0.75"), [(30, 2), (70, 4)], [], "tp1", 2),
    "swing": (Dec("1"), [(25, 2), (25, 4)], [(50, Dec("2.5"))], "2R", 2),
    "runner": (Dec("0.5"), [(20, 3)], [(80, Dec("3"))], "tp1", 3),
}


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("name", list(PRESETS))
def test_preset(sol, name, side):
    risk_pct, fixed, trailing, be_after, be_r = PRESETS[name]
    out, mkt = plan(sol, side, preset=name)
    d = 1 if side == "long" else -1
    entry, stop = Dec(str(out["entry"]["price"])), Dec(str(out["stop"]["price"]))
    dist = abs(entry - stop)
    tick = Dec("0.01")

    assert out["ok"] and out["preset"] == name
    # no --stop: 1.5 x ATR(14) of the entry timeframe, on the loss side
    assert abs(dist - Dec("1.5") * ATR_4H) <= tick and d * (entry - stop) > 0
    assert "default 1.5 x ATR(14, 4H)" in out["stop"]["basis"]
    # 1R = entry->stop = the money at risk, never above the preset risk
    assert out["risk"]["budget_pct"] == float(risk_pct)
    assert float(risk_pct) - 0.02 <= out["risk"]["pct_equity"] <= float(risk_pct)

    got_fixed = [t for t in out["targets"] if t["type"] == "fixed"]
    got_trail = [t for t in out["targets"] if t["type"] == "trailing"]
    assert [(t["share_pct"], round(t["r"])) for t in got_fixed] == [(float(s), r) for s, r in fixed]
    for t, (_, r) in zip(got_fixed, fixed):
        price = Dec(str(t["price"]))
        assert abs(price - (entry + d * r * dist)) <= tick and d * (price - entry) > 0
    assert [t["share_pct"] for t in got_trail] == [float(s) for s, _ in trailing]
    for t, (_, mult) in zip(got_trail, trailing):
        assert abs(Dec(str(t["callback_spread"])) - mult * mkt.atr_daily) <= tick
        assert "ATR(14, 1D) at entry" in t["basis"]
    # sizes add up to the whole position
    assert sum(Dec(str(t["sz"])) for t in out["targets"]) == Dec(str(out["size"]["sz"]))
    assert out["rr"]["to_last_tp"] == pytest.approx(fixed[-1][1], abs=0.02)
    assert out["rr"]["trailing_pct"] == pytest.approx(sum(s for s, _ in trailing), abs=0.5)

    be = out["breakeven"]
    assert be["after"] == be_after.upper() if be_after != "tp1" else be["after"] == "tp1"
    assert abs(Dec(str(be["trigger_price"])) - (entry + d * be_r * dist)) <= tick
    assert d * (Dec(str(be["new_stop"])) - entry) > 0      # entry plus fees, on the profit side
    assert len(out["order"]["takeProfits"]) == len(fixed)
    assert len(out["order"]["trailing"]) == len(trailing)
    assert "rr_below_minimum" not in codes(out["block_reasons"])


def test_swing_is_the_default_preset(sol):
    out, _ = plan(sol, "long")
    assert out["preset"] == "swing" and out["risk"]["budget_pct"] == 1.0
    assert resolve_preset(load_config())["name"] == "swing"


# ── overrides ────────────────────────────────────────────────────────────────
def test_every_preset_value_can_be_overridden(sol):
    out, _ = plan(sol, "long", preset="swing", risk="0.4%", tp="60%@3R, 40%@5R",
                  be_after="off", stop="-3%")
    assert out["risk"]["budget_pct"] == 0.4 and out["breakeven"] is None
    assert [(t["share_pct"], t["r"]) for t in out["targets"]] == [(60.0, 3.0), (40.0, 5.0)]
    assert out["stop"]["pct_price"] == pytest.approx(-3.0, abs=0.02)
    assert out["order"]["trailing"] == []
    preset = resolve_preset(load_config(), "swing", risk="0.4%", tp="60%@3R, 40%@5R", be_after="off")
    assert preset["overridden"] == ["risk", "tp", "be_after"]


def test_be_after_accepts_tp1_kr_off(sol):
    assert plan(sol, "long", preset="intraday", be_after="3R")[0]["breakeven"]["after"] == "3R"
    assert plan(sol, "short", preset="swing", be_after="tp1")[0]["breakeven"]["after"] == "tp1"
    assert plan(sol, "long", preset="runner", be_after="off")[0]["breakeven"] is None
    with pytest.raises(ConfigError):
        plan(sol, "long", be_after="sometimes")


def test_legacy_flag_in_tp_means_be_after_tp1(sol):
    out, _ = plan(sol, "long", tp="50%@2R, 50%@3R, move_sl_to_be_after_tp1")
    assert out["breakeven"]["after"] == "tp1"
    explicit, _ = plan(sol, "long", tp="50%@2R, 50%@3R, move_sl_to_be_after_tp1", be_after="off")
    assert explicit["breakeven"] is None


def test_preset_none_and_unknown(sol):
    out, _ = plan(sol, "long", preset="none", tp="2R", stop="-2%")
    assert out["preset"] == "none" and out["breakeven"] is None and out["risk"]["budget_pct"] == 1.0
    with pytest.raises(ConfigError, match="Unknown preset"):
        plan(sol, "long", preset="scalp")


def test_presets_are_read_from_the_config_file(tmp_path, sol, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        'default_preset = "mine"\n[presets.mine]\nrisk_pct = 0.6\ntp = "50%@2R, 50%@3R"\n'
        'be_after = "off"\nmin_rr_warn = 2.5\nmax_target_atr_daily = 0\n'
        '[presets.swing]\nrisk_pct = 0.9\n[risk]\nmax_consecutive_losses = 4\n',
        encoding="utf-8")
    cfg = load_config(path)
    assert cfg["presets"]["swing"]["risk_pct"] == 0.9                  # partial override
    assert cfg["presets"]["swing"]["tp"] == "25%@2R, 25%@4R, 50%@trail2.5atr"
    assert cfg["presets"]["intraday"]["risk_pct"] == 0.75              # untouched
    assert cfg["risk"]["max_consecutive_losses"] == 4 and cfg["risk"]["min_rr_block"] == 1.5
    assert resolve_preset(cfg)["name"] == "mine" and resolve_preset(cfg)["risk"] == "0.6%"


def test_hard_limits_defaults():
    risk = load_config()["risk"]
    assert (risk["max_risk_per_trade_pct"], risk["max_total_open_risk_pct"],
            risk["daily_loss_limit_pct"], risk["max_consecutive_losses"],
            risk["loss_pause_hours"]) == (3.0, 5.0, 3.0, 5, 4)


def test_preset_risk_cannot_exceed_the_hard_cap(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[presets.swing]\nrisk_pct = 8\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg["presets"]["swing"]["risk_pct"] == 3.0 and cfg["notes"]


# ── R:R rules ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("side", ["long", "short"])
def test_rr_below_1_5_blocks_unless_forced(sol, side):
    out, _ = plan(sol, side, tp="50%@1R, 50%@1.4R")
    assert out["blocked"] and codes(out["block_reasons"]) == ["rr_below_minimum"]
    assert "order" not in out
    forced, _ = plan(sol, side, tp="50%@1R, 50%@1.4R", force_rr=True)
    assert forced["ok"] and "rr_below_minimum" in codes(forced["warnings"])
    assert "order" in forced


def test_rr_is_measured_to_the_last_take_profit(sol):
    out, _ = plan(sol, "long", tp="50%@1R, 50%@1.5R")       # first is 1R, last is 1.5R
    assert out["ok"] and out["rr"]["to_last_tp"] == pytest.approx(1.5, abs=0.02)


def test_rr_warning_per_preset(sol):
    for name, tp, warn in (("intraday", "100%@1.8R", True), ("intraday", "100%@2R", False),
                           ("swing", "100%@2.5R", True), ("swing", "100%@3R", False),
                           ("runner", "100%@2.9R", True)):
        out, _ = plan(sol, "long", preset=name, tp=tp, stop="-1%")
        assert out["ok"]
        assert ("rr_below_preset" in codes(out["warnings"])) is warn, (name, tp)


def test_atr_distance_warning_is_intraday_only(sol):
    # stop 3 ATR(1D) wide puts even the 2R target beyond 3 x ATR(14, 1D)
    stop = str(sol.ask - 3 * sol.atr_daily)
    intraday, _ = plan(sol, "long", preset="intraday", stop=stop)
    swing, _ = plan(sol, "long", preset="swing", stop=stop)
    assert "target_hard_to_reach" in codes(intraday["warnings"])
    assert "target_hard_to_reach" not in codes(swing["warnings"])


def test_target_beyond_the_nearest_strong_level(sol):
    entry = sol.ask
    out, _ = plan(sol, "long", preset="intraday", stop="-2%",
                  levels=f"{entry * Dec('1.05'):.2f}, {entry * Dec('1.2'):.2f}, {entry * Dec('0.9'):.2f}")
    hits = [w for w in out["warnings"] if w["code"] == "target_beyond_level"]
    assert [w["target"] for w in hits] == [2]             # 4R = +8% is past the +5% level
    short, _ = plan(sol, "short", preset="intraday", stop="-2%", levels=f"{sol.bid * Dec('0.95'):.2f}")
    assert [w["target"] for w in short["warnings"] if w["code"] == "target_beyond_level"] == [2]


# ── stops ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("side,level", [("long", "59.00"), ("short", "63.50")])
def test_structure_stop_adds_an_atr_buffer(sol, side, level):
    out, _ = plan(sol, side, stop=level, stop_buffer_atr="0.15")
    d = 1 if side == "long" else -1
    assert out["stop"]["structure_level"] == float(level)
    assert Dec(str(out["stop"]["price"])) == Dec(level) - d * Dec("0.15") * ATR_4H
    assert "structure level" in out["stop"]["basis"]
    with pytest.raises(SizeError):
        plan(sol, side, stop="-2%", stop_buffer_atr="0.15")


def test_stop_closer_than_half_an_atr_warns(sol):
    tight, _ = plan(sol, "long", stop=str(sol.ask - Dec("0.5")))      # 0.42 ATR
    wide, _ = plan(sol, "long", stop=str(sol.ask - Dec("0.7")))       # 0.58 ATR
    assert "stop_inside_noise" in codes(tight["warnings"])
    assert "stop_inside_noise" not in codes(wide["warnings"])
    assert tight["stop"]["atr_multiple"] == pytest.approx(0.42, abs=0.01)


def test_no_stop_and_no_atr_is_an_error(sol):
    cfg = load_config()
    req = build_request(args_for(), cfg, side="long", entry="market", entry_type=None, leverage=None)
    with pytest.raises(SizeError, match="stop is mandatory"):
        compute_plan(req, sol)


def test_reverse_mode_rejects_trailing_tranches(sol):
    with pytest.raises(SizeError, match="fixed take-profits"):
        plan(sol, "long", preset="swing", target_profit="$100")


# ── executor ─────────────────────────────────────────────────────────────────
@pytest.fixture
def env(monkeypatch, replay_env):
    monkeypatch.setenv("OKX_AI_BUILDER_CODE", CODE)


def test_swing_preview_uses_cli_trailing_with_builder_code(env, capsys):
    code, out = run_execute(capsys, FakeExchange(), base=["--inst", "SOL-USDT-SWAP", "--side", "long"])
    assert code == 0 and out["plan"]["preset"] == "swing"
    purposes = [c["purpose"] for c in out["commands"]]
    assert purposes == ["entry", "take_profit", "take_profit", "trailing_stop"]
    trail = out["commands"][-1]
    assert trail["argv"][:3] == ["swap", "algo", "place"]
    assert FakeExchange.opt(trail["argv"], "--ordType") == "move_order_stop"
    assert FakeExchange.opt(trail["argv"], "--clOrdId").startswith("rf")
    assert 2.5 < out["plan"]["rr"]["net"] <= 3.0 and out["plan"]["rr"]["gross"] == 3.0
    assert FakeExchange.opt(trail["argv"], "--aiBuilderCode") == CODE
    assert FakeExchange.opt(trail["argv"], "--callbackSpread") == str(
        out["plan"]["targets"][-1]["callback_spread"])
    assert "--posSide" in trail["argv"] and FakeExchange.opt(trail["argv"], "--side") == "sell"
    entry = out["commands"][0]["argv"]
    assert FakeExchange.opt(entry, "--slTriggerPx") and "--tpTriggerPx" not in entry
    assert any("Break-even (2R)" in f for f in out["follow_up"])


def test_swing_send_places_entry_two_tps_and_trailing(env, capsys):
    fx = FakeExchange()
    code, out = run_execute(capsys, fx, "--confirm", base=["--inst", "SOL-USDT-SWAP", "--side", "short"])
    assert code == 0 and out["ok"] and out["fully_filled"]
    kinds = [" ".join(w[:3]) if w[1] == "algo" else " ".join(w[:2]) for w in fx.writes]
    assert kinds == ["swap place", "swap algo place", "swap algo place", "swap algo place"]
    assert FakeExchange.opt(fx.writes[-1], "--ordType") == "move_order_stop"
    assert all(FakeExchange.opt(w, "--aiBuilderCode") == CODE for w in fx.writes)
    assert FakeExchange.opt(fx.writes[-1], "--side") == "buy"
    sizes = [Dec(FakeExchange.opt(w, "--sz")) for w in fx.writes]
    assert sum(sizes[1:]) == sizes[0]


def test_rejected_trailing_keeps_the_stop_and_reports(env, capsys):
    fx = FakeExchange(reject_ord_type={"move_order_stop": "Trailing not supported"})
    code, out = run_execute(capsys, fx, "--confirm", base=["--inst", "SOL-USDT-SWAP", "--side", "long"])
    assert code == 1 and not out["ok"]
    assert any("Trailing stop" in e and "by hand" in e for e in out["errors"])
    assert out["orders"][0]["stop_attached"]


def test_blocked_rr_sends_nothing(env, capsys):
    fx = FakeExchange()
    code, out = run_execute(capsys, fx, "--confirm", "--tp", "1.2R",
                            base=["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop=-2%"])
    assert code == 2 and "rr_below_minimum" in codes(out["block_reasons"]) and fx.writes == []
    code, out = run_execute(capsys, FakeExchange(), "--tp", "1.2R", "--force-rr",
                            base=["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop=-2%"])
    assert code == 0 and "rr_below_minimum" in codes(out["warnings"])
