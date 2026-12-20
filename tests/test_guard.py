import json
from datetime import datetime, timezone
from decimal import Decimal as Dec

import pytest

import guard
from guard import evaluate, find_stop
from rf_config import DEFAULTS

LIMITS = dict(DEFAULTS["risk"])
NOW = int(datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc).timestamp() * 1000)
HOUR = 3_600_000
EQUITY = Dec("5000")


def codes(items):
    return [i["code"] for i in items]


def position(inst="SOL-USDT-SWAP", side="long", pos="10", avg="60", upl="5", notional="600",
             stop=None, lever="3", **extra):
    """An open position shaped like `okx account positions --json` rows."""
    row = {"instId": inst, "instType": "SWAP", "mgnMode": "cross", "posSide": side, "pos": pos,
           "avgPx": avg, "upl": upl, "notionalUsd": notional, "lever": lever, "margin": "",
           "imr": str(Dec(notional) / Dec(lever)), "closeOrderAlgo": []}
    if stop is not None:
        row["closeOrderAlgo"] = [{"algoId": "1", "slTriggerPx": stop, "slTriggerPxType": "mark",
                                  "tpTriggerPx": "", "closeFraction": "1"}]
    row.update(extra)
    return row


def closed(pnl, hours_ago, inst="SOL-USDT-SWAP"):
    """A closed position shaped like `okx account positions-history --json` rows."""
    return {"instId": inst, "direction": "long", "realizedPnl": str(pnl), "pnl": str(pnl),
            "uTime": str(NOW - int(hours_ago * HOUR)), "cTime": str(NOW - int(hours_ago * HOUR) - HOUR)}


def run(positions=(), history=(), algo=(), new_trade=None, limits=None, now=NOW, equity=EQUITY):
    return evaluate(equity=equity, positions=list(positions), history=list(history),
                    algo_orders=list(algo), limits=limits or LIMITS, now_ms=now,
                    new_trade=new_trade)


TRADE = {"instId": "ETH-USDT-SWAP", "side": "long", "risk_pct": Dec("1"), "leverage": Dec("3")}


def test_clean_account_allows_a_trade():
    out = run(new_trade=TRADE)
    assert out["ok"] and not out["block_reasons"] and not out["warnings"]
    assert out["day"]["pnl_usd"] == 0 and out["day"]["remaining_usd"] == 150.0
    assert out["day"]["resets_at"] == "2026-12-21T00:00:00Z"
    assert out["open"]["count"] == 0 and out["streak"]["consecutive_losses"] == 0


# ── daily loss ───────────────────────────────────────────────────────────────
def test_daily_loss_limit_blocks_until_next_utc_day():
    # equity now 4850 after losing 150 today: start 5000, limit 3% = 150
    out = run(history=[closed(-90, 2), closed(-60, 5)], equity=Dec("4850"), new_trade=TRADE)
    assert "daily_loss_limit" in codes(out["block_reasons"])
    assert out["day"]["pnl_pct"] == -3.0 and out["day"]["limit_hit"]
    assert out["block_reasons"][0]["until"] == "2026-12-21T00:00:00Z"


def test_yesterdays_losses_do_not_count():
    out = run(history=[closed(-90, 2), closed(-500, 20)], equity=Dec("4910"))
    assert out["ok"] and out["day"]["realized_usd"] == -90.0        # 20h ago = yesterday UTC
    assert out["day"]["remaining_usd"] == 60.0


def test_unrealized_loss_counts_toward_the_day():
    out = run(positions=[position(upl="-160", stop="55")], equity=Dec("4840"))
    assert out["day"]["unrealized_usd"] == -160.0
    assert "daily_loss_limit" in codes(out["block_reasons"])


def test_daily_limit_is_configurable():
    limits = {**LIMITS, "daily_loss_limit_pct": 5.0}
    out = run(history=[closed(-150, 2)], equity=Dec("4850"), limits=limits)
    assert out["ok"] and out["day"]["loss_limit_pct"] == 5.0


# ── loss streak ──────────────────────────────────────────────────────────────
def test_five_losses_in_a_row_pause_for_four_hours():
    history = [closed(-10, 1), closed(-10, 30), closed(-10, 50), closed(-10, 60),
               closed(-10, 65), closed(+40, 70)]
    out = run(history=history, new_trade=TRADE)
    assert codes(out["block_reasons"]) == ["loss_streak_pause"]
    assert out["streak"] == {"consecutive_losses": 5, "limit": 5, "pause_hours": 4.0,
                             "paused_until": "2026-12-20T17:00:00Z"}


def test_four_losses_in_a_row_do_not_pause():
    history = [closed(-10, 1), closed(-10, 30), closed(-10, 50), closed(-10, 60), closed(+40, 70)]
    out = run(history=history, new_trade=TRADE)
    assert out["ok"] and out["streak"]["consecutive_losses"] == 4
    assert out["streak"]["paused_until"] is None


def test_streak_limit_is_configurable():
    out = run(history=[closed(-10, 1), closed(-10, 30), closed(-10, 50)], new_trade=TRADE,
              limits={**LIMITS, "max_consecutive_losses": 3})
    assert codes(out["block_reasons"]) == ["loss_streak_pause"]


def test_pause_expires_and_a_win_resets_the_streak():
    old = [closed(-10, 5 * 60), closed(-10, 6 * 60), closed(-10, 7 * 60), closed(-10, 8 * 60),
           closed(-10, 9 * 60)]
    expired = run(history=old)
    assert expired["ok"] and expired["streak"]["consecutive_losses"] == 5
    reset = run(history=[closed(-10, 1), closed(+5, 2), closed(-10, 3), closed(-10, 4)])
    assert reset["ok"] and reset["streak"]["consecutive_losses"] == 1


# ── positions and total risk ─────────────────────────────────────────────────
def test_open_positions_are_not_capped_only_warned_above_five():
    coins = ("SOL", "BTC", "XRP", "ADA", "DOT")
    small = {**TRADE, "instId": "ETH-USDT-SWAP", "risk_pct": Dec("0.1")}

    def book(n):
        return [position(inst=f"{c}-USDT-SWAP", sz="1", stop="60.9") for c in coins[:n]]

    four = run(positions=book(3), new_trade=small)                # 4th position: silent
    assert "max_open_positions" not in codes(four["block_reasons"])
    assert "many_open_positions" not in codes(four["warnings"])
    fifth = run(positions=book(4), new_trade=small)               # exactly 5: still silent
    assert "many_open_positions" not in codes(fifth["warnings"])
    sixth = run(positions=book(5), new_trade=small)               # more than 5: warning, no block
    assert "many_open_positions" in codes(sixth["warnings"])
    assert "max_open_positions" not in codes(sixth["block_reasons"])
    assert sixth["open"]["warn_above"] == 5
    adding = run(positions=book(5), new_trade={**small, "instId": "SOL-USDT-SWAP"})
    assert "many_open_positions" not in codes(adding["warnings"])
    assert adding["new_trade"]["adds_to_existing_position"]


def test_risk_to_stop_and_total_open_risk():
    # long 600 notional from 60 with stop 57 -> 5% of 600 = 30 = 0.6% of equity
    a = position(stop="57")
    # short 2000 notional from 100 with stop 110 -> 200 = 4%
    b = position(inst="LTC-USDT-SWAP", side="short", pos="20", avg="100", notional="2000", stop="110")
    out = run(positions=[a, b], new_trade=TRADE)
    risks = {p["instId"]: p["risk_usd"] for p in out["open"]["positions"]}
    assert risks == {"SOL-USDT-SWAP": 30.0, "LTC-USDT-SWAP": 200.0}
    assert out["open"]["risk_pct"] == 4.6
    block = next(b for b in out["block_reasons"] if b["code"] == "total_open_risk")
    assert block["room_pct"] == pytest.approx(0.4)
    assert run(positions=[a, b], new_trade={**TRADE, "risk_pct": Dec("0.4")})["ok"]


def test_stop_in_profit_means_zero_risk():
    out = run(positions=[position(avg="60", stop="61")])
    assert out["open"]["positions"][0]["risk_usd"] == 0.0


def test_position_without_stop_is_flagged_and_counts_its_margin():
    out = run(positions=[position(notional="600", lever="3")])
    pos = out["open"]["positions"][0]
    assert not pos["has_stop"] and pos["risk_is_estimate"] and pos["risk_usd"] == 200.0
    assert codes(out["warnings"]) == ["position_without_stop"] and out["open"]["without_stop"] == 1
    assert out["ok"]                                               # a flag, not a block


def test_stop_found_among_pending_algo_orders():
    pos = position(side="long")
    algo = [
        {"instId": "SOL-USDT-SWAP", "side": "sell", "posSide": "long", "slTriggerPx": "58", "tpTriggerPx": ""},
        {"instId": "SOL-USDT-SWAP", "side": "sell", "posSide": "long", "slTriggerPx": "57", "tpTriggerPx": "70"},
        {"instId": "SOL-USDT-SWAP", "side": "buy", "posSide": "short", "slTriggerPx": "65"},   # other side
        {"instId": "BTC-USDT-SWAP", "side": "sell", "posSide": "long", "slTriggerPx": "1"},    # other inst
        {"instId": "SOL-USDT-SWAP", "side": "sell", "posSide": "long", "slTriggerPx": "", "tpTriggerPx": "70"},
    ]
    assert find_stop(pos, algo) == Dec("57")                       # the farthest protecting stop
    assert find_stop(position(side="short"), algo) == Dec("65")
    net = position(side="net", pos="-10")
    assert find_stop(net, [{"instId": "SOL-USDT-SWAP", "side": "buy", "posSide": "net",
                            "slTriggerPx": "66"}]) == Dec("66")
    assert find_stop(pos, []) is None


# ── per-trade rules ──────────────────────────────────────────────────────────
def test_risk_per_trade_hard_max():
    assert run(new_trade={**TRADE, "risk_pct": Dec("3")})["ok"]
    out = run(new_trade={**TRADE, "risk_pct": Dec("3.01")})
    assert "risk_per_trade_above_max" in codes(out["block_reasons"])


def test_leverage_warning_and_block():
    assert not run(new_trade={**TRADE, "leverage": Dec("10")})["warnings"]
    warn = run(new_trade={**TRADE, "leverage": Dec("15")})
    assert warn["ok"] and codes(warn["warnings"]) == ["high_leverage"]
    assert run(new_trade={**TRADE, "leverage": Dec("20")})["ok"]
    assert "leverage_above_block" in codes(run(new_trade={**TRADE, "leverage": Dec("25")})["block_reasons"])


def test_no_averaging_down_unless_overridden():
    losing = position(upl="-12", stop="57")
    trade = {**TRADE, "instId": "SOL-USDT-SWAP"}
    out = run(positions=[losing], new_trade=trade)
    assert "averaging_down" in codes(out["block_reasons"])
    assert run(positions=[position(upl="12", stop="57")], new_trade=trade)["ok"]       # pyramiding a winner
    assert run(positions=[losing], new_trade={**trade, "side": "short"})["ok"]         # opposite side
    allowed = run(positions=[losing], new_trade=trade, limits={**LIMITS, "allow_averaging_down": True})
    assert allowed["ok"] and "averaging_down_allowed" in codes(allowed["warnings"])


def test_zero_size_rows_are_ignored():
    assert run(positions=[position(pos="0")])["open"]["count"] == 0


# ── CLI on the recorded (empty) demo account ─────────────────────────────────
def test_cli_status_and_new_trade(replay_env, capsys, monkeypatch):
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)
    assert guard.main(["--now-ms", str(NOW)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["equity_usd"] == 5000.0 and out["equity_basis"] == "USDT balance (eq)"
    assert out["new_trade"] is None

    argv = ["--inst", "sol-usdt-swap", "--side", "long", "--leverage", "25x", "--now-ms", str(NOW)]
    assert guard.main(argv + ["--risk-usd", "$200"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert codes(out["block_reasons"]) == ["risk_per_trade_above_max", "leverage_above_block"]
    assert out["new_trade"]["risk_pct"] == 4.0
    assert guard.main(["--inst", "SOL-USDT-SWAP"]) == 1
    assert "--side" in json.loads(capsys.readouterr().out)["error"]
