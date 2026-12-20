"""Daily risk report built on the guard state."""
import json
from decimal import Decimal as Dec

import daily_check
from daily_check import build_report
from rf_config import DEFAULTS
from test_guard import EQUITY, NOW, closed, position

LIMITS = dict(DEFAULTS["risk"])


def report(positions=(), history=(), equity=EQUITY):
    state = {"equity": equity, "equity_basis": "USDT balance (eq)", "positions": list(positions),
             "history": list(history), "algo_orders": []}
    return build_report(state, LIMITS, NOW)


def test_clean_account():
    out = report()
    assert out["ok"] and out["can_open_new_trade"] and out["actions"] == ["No action needed."]
    assert out["day"]["remaining_usd"] == 150.0 and out["open"]["many_positions"] is False
    assert out["open"]["risk_left_pct"] == 5.0 and out["as_of"] == "2026-12-20T14:00:00Z"


def test_open_positions_and_their_risk_to_stop():
    # long 600 notional from 60, stop 57 -> 30 USD = 0.6% of equity
    out = report(positions=[position(stop="57", upl="12")])
    assert out["open"]["count"] == 1 and out["open"]["warn_above"] == 5
    assert out["open"]["risk_usd"] == 30.0 and out["open"]["risk_pct"] == 0.6
    assert out["open"]["risk_left_pct"] == 4.4
    assert out["positions"][0]["stop"] == 57.0 and out["positions"][0]["has_stop"]
    assert out["day"]["unrealized_usd"] == 12.0 and out["positions_without_stop"] == []


def test_position_without_stop_is_flagged_first():
    out = report(positions=[position(inst="BTC-USDT-SWAP")])
    assert out["open"]["without_stop"] == 1
    assert out["positions_without_stop"][0]["instId"] == "BTC-USDT-SWAP"
    assert "has no stop-loss" in out["actions"][0]
    assert "position_without_stop" in [w["code"] for w in out["warnings"]]


def test_daily_limit_and_remaining_budget():
    part = report(history=[closed(-90, 2)], equity=Dec("4910"))
    assert part["ok"] and part["day"]["pnl_usd"] == -90.0 and part["day"]["remaining_usd"] > 0
    hit = report(history=[closed(-160, 2)], equity=Dec("4840"))
    assert hit["blocked"] and not hit["can_open_new_trade"] and hit["day"]["limit_hit"]
    assert any("Daily loss limit" in a for a in hit["actions"])


def test_loss_streak_pause_is_reported():
    losses = [closed(-5, h) for h in (1, 2, 3, 30, 31)]
    out = report(history=losses)
    assert out["blocked"] and out["streak"]["consecutive_losses"] == 5
    assert any("Loss-streak pause" in a for a in out["actions"])


def test_many_positions_only_raise_a_note():
    three = [position(inst=f"{c}-USDT-SWAP", sz="1", stop="60.9") for c in ("SOL", "BTC", "XRP")]
    out = report(positions=three)
    assert out["can_open_new_trade"] and not out["open"]["many_positions"]
    six = [position(inst=f"{c}-USDT-SWAP", sz="1", stop="60.9")
           for c in ("SOL", "BTC", "XRP", "ADA", "DOT", "ETH")]
    out = report(positions=six)
    assert out["open"]["many_positions"] and not out["blocked"]
    assert any("be careful" in a for a in out["actions"])


def test_cli(monkeypatch, capsys, replay_env):
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)
    code = daily_check.main(["--now-ms", str(NOW)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] and out["equity_usd"] == 5000.0 and out["open"]["count"] == 0
