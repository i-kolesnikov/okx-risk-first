import json
from dataclasses import replace
from decimal import Decimal as Dec

import pytest

import size
from conftest import load
from size import (
    Instrument, Request, SizeError, compute_plan, fee_rates, liquidation_estimate, parse_risk,
    wilder_atr,
)
from targets import TargetError


def codes(items):
    return [i["code"] for i in items]


def is_multiple(value, step):
    return (Dec(str(value)) / Dec(str(step))) % 1 == 0


# ── market data plumbing ─────────────────────────────────────────────────────
def test_instrument_specs_come_from_the_api():
    sol = Instrument.from_api(load("market_instruments_SWAP_SOL-USDT-SWAP.json")[0])
    btc = Instrument.from_api(load("market_instruments_SWAP_BTC-USDT-SWAP.json")[0])
    inv = Instrument.from_api(load("market_instruments_SWAP_BTC-USD-SWAP.json")[0])
    spot = Instrument.from_api(load("market_instruments_SPOT_SOL-USDT.json")[0])
    assert (sol.kind, sol.unit, sol.lot_sz, sol.min_sz, sol.tick_sz) == (
        "linear", Dec("1"), Dec("0.01"), Dec("0.01"), Dec("0.01"))
    assert (btc.kind, btc.unit, btc.tick_sz) == ("linear", Dec("0.01"), Dec("0.1"))
    assert (inv.kind, inv.unit, inv.unit_ccy, inv.settle_ccy) == ("inverse", Dec("100"), "USD", "BTC")
    assert (spot.kind, spot.unit, spot.lot_sz, spot.settle_ccy) == (
        "spot", Dec("1"), Dec("0.000001"), "USDT")
    # 1 BTC-USDT-SWAP contract = 0.01 BTC; 1 BTC-USD-SWAP contract = 100 USD
    assert btc.notional(Dec("10"), Dec("47000")) == Dec("4700")
    assert inv.notional(Dec("10"), Dec("47000")) == Dec("1000")


def test_fee_rates_use_the_instrument_fee_group():
    swap = load("market_instruments_SWAP_SOL-USDT-SWAP.json")[0]
    spot = load("market_instruments_SPOT_SOL-USDT.json")[0]
    assert fee_rates(load("account_fees_SWAP.json")[0], swap) == (Dec("0.0002"), Dec("0.0005"))
    assert fee_rates(load("account_fees_SPOT.json")[0], spot) == (Dec("0.0008"), Dec("0.001"))
    legacy = {"maker": "-0.0003", "taker": "-0.0006", "makerU": "-0.0002", "takerU": "-0.0005"}
    assert fee_rates(legacy, swap) == (Dec("0.0002"), Dec("0.0005"))
    assert fee_rates({"maker": "0.0001", "taker": "-0.0005"}, spot)[0] == 0  # rebate -> 0


def test_wilder_atr_matches_reference():
    candles = load("market_candles_SOL-USDT-SWAP_1Dutc_30.json")
    rows = sorted((r for r in candles if r[8] == "1"), key=lambda r: int(r[0]))
    trs = [max(float(c[2]) - float(c[3]), abs(float(c[2]) - float(p[4])),
               abs(float(c[3]) - float(p[4]))) for p, c in zip(rows, rows[1:])]
    ref = sum(trs[:14]) / 14
    for tr in trs[14:]:
        ref = (ref * 13 + tr) / 14
    assert float(wilder_atr(candles)) == pytest.approx(ref, rel=1e-12)
    assert len(rows) == 29                      # the unconfirmed candle is ignored
    assert wilder_atr(candles[:10]) is None


def test_parse_risk():
    assert parse_risk("1%", Dec("5000")) == (Dec("50"), Dec("1"))
    assert parse_risk("0.5", Dec("5000")) == (Dec("25"), Dec("0.5"))
    assert parse_risk("$100", Dec("5000")) == (Dec("100"), Dec("2"))
    with pytest.raises(SizeError):
        parse_risk("lots", Dec("5000"))
    with pytest.raises(SizeError):
        parse_risk("0%", Dec("5000"))


# ── sizing ───────────────────────────────────────────────────────────────────
def test_long_sol_one_percent_risk(sol):
    plan = compute_plan(Request(side="long", stop="-2%", tp="50%@+5%, 50%@2R", risk="1%"), sol)
    assert plan["ok"] and not plan["blocked"]
    assert plan["entry"]["price"] == 61.31                    # market long pays the ask
    assert plan["stop"]["price"] == 60.08                     # 61.31 * 0.98 = 60.0838 -> tick
    assert plan["size"]["sz"] == 38.73
    # risk never exceeds the budget, and one more lot would
    risk = Dec(str(plan["risk"]["usd"]))
    assert risk <= Dec("50")
    one_lot = Dec("0.01") * (Dec("61.31") - Dec("60.08"))
    assert Dec("50") - risk < one_lot + Dec("0.01")
    assert plan["risk"]["usd"] == pytest.approx(
        plan["risk"]["price_loss_usd"] + plan["risk"]["fees_usd"], abs=0.011)
    t1, t2 = plan["targets"]
    assert (t1["price"], t2["price"]) == (64.38, 63.77)        # +5% and entry + 2 * 1.23
    assert t2["r"] == 2.0
    assert t1["sz"] + t2["sz"] == pytest.approx(38.73)
    assert plan["rr"]["gross"] == pytest.approx(2.25, abs=0.01)
    assert plan["rr"]["net"] < plan["rr"]["gross"]
    assert plan["order"]["slTriggerPx"] == "60.08" and plan["order"]["sz"] == "38.73"
    assert plan["order"]["slTriggerPxType"] == "mark"


def test_short_btc_with_roe_target(btc):
    req = Request(side="short", stop="-1.5%", tp="50%roe", risk="1%",
                  leverage=Dec("5"), mgn_mode="isolated")
    plan = compute_plan(req, btc)
    assert plan["entry"]["price"] == 47001.0                   # market short hits the bid
    assert plan["stop"]["price"] == 47706.0                    # 47001 * 1.015 = 47706.015
    tp = plan["targets"][0]
    assert tp["price"] == 42300.9                              # 47001 * (1 - 0.5/5)
    assert tp["pct_roe"] == pytest.approx(50, abs=0.01)
    assert tp["pct_price"] == pytest.approx(10, abs=0.01)
    assert plan["order"]["side"] == "sell" and plan["order"]["lever"] == "5"
    # contracts: 0.01 BTC each, floored to lotSz 0.01
    sz = Dec(str(plan["size"]["sz"]))
    notional = sz * Dec("0.01") * Dec("47001")
    assert plan["size"]["notional_usd"] == pytest.approx(float(notional), abs=0.01)
    assert plan["size"]["margin_usd"] == pytest.approx(float(notional / 5), abs=0.01)
    assert plan["risk"]["usd"] <= 50


@pytest.mark.parametrize("side,stop,tp", [
    ("long", "-1.37%", "33%@+2.11%, 33%@1.7R, 34%@+$40"),
    ("short", "-0.83%", "25%@+1.9%, 25%@35%roe, 50%@+0.4%dep"),
])
def test_everything_is_rounded_to_lot_and_tick(sol, btc, side, stop, tp):
    for mkt in (sol, btc):
        plan = compute_plan(Request(side=side, stop=stop, tp=tp, risk="0.7%"), mkt)
        tick, lot = plan["instrument"]["tickSz"], plan["instrument"]["lotSz"]
        assert is_multiple(plan["stop"]["price"], tick)
        assert is_multiple(plan["size"]["sz"], lot)
        total = Dec(0)
        for t in plan["targets"]:
            assert is_multiple(t["price"], tick) and is_multiple(t["sz"], lot)
            total += Dec(str(t["sz"]))
        assert total == Dec(str(plan["size"]["sz"]))


def test_usd_and_deposit_targets_refer_to_their_tranche(sol):
    plan = compute_plan(Request(side="long", stop="-2%", tp="50%@+$30, 50%@+1%dep"), sol)
    t1, t2 = plan["targets"]
    assert t1["usd"] == pytest.approx(30, abs=0.2)             # within one tick of size
    assert t2["pct_dep"] == pytest.approx(1.0, abs=0.01)


def test_fees_reduce_the_size(sol):
    with_fees = compute_plan(Request(side="long", stop="-2%"), sol)
    no_fees = compute_plan(Request(side="long", stop="-2%"), replace(sol, maker=Dec(0), taker=Dec(0)))
    assert no_fees["size"]["sz"] > with_fees["size"]["sz"]
    assert no_fees["risk"]["fees_usd"] == 0
    maker_entry = compute_plan(Request(side="long", entry="61.00", entry_type="post_only",
                                       stop="59.80"), sol)
    assert maker_entry["fees"]["entry_rate"] == 0.0002


def test_atr_stop(sol):
    atr = wilder_atr(load("market_candles_SOL-USDT-SWAP_4H_30.json"))
    mkt = replace(sol, atr_stop=atr, atr_stop_bar="4H")
    plan = compute_plan(Request(side="long", stop="atr1.5"), mkt)
    expected = Dec("61.31") - Dec("1.5") * atr
    assert plan["stop"]["price"] == pytest.approx(float(expected), abs=0.005)
    short = compute_plan(Request(side="short", stop="atr1.5"), mkt)
    assert short["stop"]["price"] > short["entry"]["price"]
    with pytest.raises(TargetError, match="ATR is not available"):
        compute_plan(Request(side="long", stop="atr1.5"), sol)


# ── edge cases and blocks ────────────────────────────────────────────────────
def test_stop_is_mandatory_and_must_be_on_the_loss_side(sol):
    with pytest.raises(SizeError, match="mandatory"):
        compute_plan(Request(side="long", stop=""), sol)
    with pytest.raises(TargetError, match="zero"):
        compute_plan(Request(side="long", stop="61.31"), sol)      # stop = entry
    with pytest.raises(TargetError, match="profit side"):
        compute_plan(Request(side="long", stop="65"), sol)
    with pytest.raises(TargetError, match="profit side"):
        compute_plan(Request(side="short", stop="55"), sol)
    with pytest.raises(TargetError, match="not on the profit side"):
        compute_plan(Request(side="long", stop="-2%", tp="60"), sol)


def test_below_min_size_is_blocked(btc):
    plan = compute_plan(Request(side="long", stop="-5%", risk="$0.10"), btc)
    assert plan["blocked"] and codes(plan["block_reasons"]) == ["below_min_size"]
    assert "order" not in plan
    assert plan["block_reasons"][0]["min_risk_usd"] > 0.10


def test_risk_above_hard_max_is_blocked(sol):
    plan = compute_plan(Request(side="long", stop="-2%", risk="5%"), sol)
    assert plan["blocked"] and "risk_above_hard_max" in codes(plan["block_reasons"])
    assert "order" not in plan
    ok = compute_plan(Request(side="long", stop="-2%", risk="3%"), sol)
    assert not ok["blocked"]


def test_unreachable_target_warns_with_alternatives(sol):
    plan = compute_plan(Request(side="long", stop="-2%", tp="10R"), sol)
    warn = next(w for w in plan["warnings"] if w["code"] == "target_hard_to_reach")
    assert "R:R 10.0" in warn["message"] and "ATR" in warn["message"]
    labels = [a["label"] for a in warn["alternatives"]]
    assert "3R" in labels and "2R" in labels and any("ATR" in l for l in labels)
    entry, target = plan["entry"]["price"], plan["targets"][0]["price"]
    assert all(entry < a["price"] < target for a in warn["alternatives"])
    calm = compute_plan(Request(side="long", stop="-2%", tp="2R"), sol)
    assert "target_hard_to_reach" not in codes(calm["warnings"])


def test_tiny_tranche_and_runner_warnings(btc):
    plan = compute_plan(Request(side="long", stop="-3%", risk="$0.2", tp="50%@1R, 50%@2R"), btc)
    assert plan["size"]["sz"] == 0.01
    assert "tranche_rounds_to_zero" in codes(plan["warnings"])
    runner = compute_plan(Request(side="long", stop="-3%", tp="30%@2R"), btc)
    assert "runner_without_target" in codes(runner["warnings"])
    assert runner["rr"]["covered_pct"] == pytest.approx(30, abs=1)


def test_spot_mode_account_is_flagged(sol):
    plan = compute_plan(Request(side="long", stop="-2%"), replace(sol, acct_lv="1"))
    assert "account_spot_mode" in codes(plan["warnings"])


# ── reverse mode ─────────────────────────────────────────────────────────────
def test_reverse_mode_within_limit(sol):
    plan = compute_plan(Request(side="long", stop="-2%", tp="3R", target_profit="$100",
                                risk="1%"), sol)
    assert plan["mode"] == "reverse" and not plan["blocked"]
    assert plan["reverse"]["profit_net_usd"] >= 100
    assert plan["reverse"]["profit_net_usd"] < 100.5              # ceil to one lot only
    assert plan["risk"]["pct_equity"] < 1


def test_reverse_mode_blocks_and_offers_alternatives(sol):
    plan = compute_plan(Request(side="long", stop="-2%", tp="+3%", target_profit="$200",
                                risk="1%"), sol)
    assert plan["blocked"] and "reverse_risk_above_limit" in codes(plan["block_reasons"])
    assert plan["risk"]["pct_equity"] > 1 and "order" not in plan
    alts = {a["option"]: a for a in plan["reverse"]["alternatives"]}
    assert set(alts) == {"size_at_risk_limit", "further_target", "tighter_stop"}
    assert alts["size_at_risk_limit"]["risk_usd"] <= 50

    # each alternative really solves the problem when fed back in
    a = compute_plan(Request(side="long", stop="-2%", tp=str(alts["further_target"]["tp_price"]),
                             risk="1%"), sol)
    assert a["size"]["sz"] == alts["further_target"]["sz"]
    assert sum(t["usd_net"] for t in a["targets"]) >= 200
    c = compute_plan(Request(side="long", stop=str(alts["tighter_stop"]["stop_price"]),
                             tp="+3%", target_profit="$200", risk="1%"), sol)
    assert not c["blocked"] and c["risk"]["usd"] <= 50.01


def test_reverse_mode_rejects_money_targets(sol):
    with pytest.raises(SizeError, match="money amount"):
        compute_plan(Request(side="long", stop="-2%", tp="+$50", target_profit="$200"), sol)
    with pytest.raises(SizeError, match="at least one take-profit"):
        compute_plan(Request(side="long", stop="-2%", target_profit="$200"), sol)


# ── other instrument kinds ───────────────────────────────────────────────────
def test_inverse_contract_sizing(btc_inverse):
    plan = compute_plan(Request(side="long", entry="47000", stop="46060", tp="2R", risk="1%"),
                        btc_inverse)
    # notional = 100 / (0.02 + 2 * 0.0005) = 4761.9 USD -> 47.6 contracts of 100 USD
    assert plan["size"]["sz"] == 47.6 and plan["size"]["notional_usd"] == 4760.0
    assert plan["risk"]["usd"] == pytest.approx(4760 * 0.021, abs=0.01)
    assert plan["size"]["base_qty"] == pytest.approx(4760 / 47000, rel=1e-6)
    assert plan["targets"][0]["price"] == 48880.0
    assert plan["targets"][0]["usd"] == pytest.approx(4760 * 0.04, abs=0.01)
    short = compute_plan(Request(side="short", entry="47000", stop="47940", tp="2R"), btc_inverse)
    assert short["targets"][0]["price"] == 45120.0


def test_spot_sizing(sol_spot):
    plan = compute_plan(Request(side="long", stop="-5%", tp="+10%", risk="1%"), sol_spot)
    assert plan["size"]["unit"] == "base" and plan["size"]["leverage"] == 1.0
    assert plan["size"]["margin_usd"] == plan["size"]["notional_usd"]
    assert plan["liquidation"] is None
    assert plan["order"]["tdMode"] == "cash" and plan["order"]["lever"] is None
    assert is_multiple(plan["size"]["sz"], "0.000001")
    assert plan["risk"]["usd"] <= 50
    with pytest.raises(SizeError, match="short"):
        compute_plan(Request(side="short", stop="-5%"), sol_spot)


# ── liquidation estimate ─────────────────────────────────────────────────────
def test_liquidation_estimate():
    z = Dec(0)
    assert liquidation_estimate("linear", 1, Dec("100"), Dec("10"), z, z) == Dec("90")
    assert liquidation_estimate("linear", -1, Dec("100"), Dec("10"), z, z) == Dec("110")
    with_mmr = liquidation_estimate("linear", 1, Dec("100"), Dec("10"), Dec("0.01"), z)
    assert Dec("90") < with_mmr < Dec("100")                    # MMR brings it closer
    assert liquidation_estimate("linear", 1, Dec("100"), Dec("1"), z, z) is None
    assert liquidation_estimate("inverse", 1, Dec("100"), Dec("4"), z, z) == Dec("80")
    assert liquidation_estimate("inverse", -1, Dec("100"), Dec("1"), z, z) is None
    assert liquidation_estimate("spot", 1, Dec("100"), Dec("1"), z, z) is None


def test_liquidation_before_stop_warns(sol):
    req = Request(side="long", stop="-5%", leverage=Dec("50"), mgn_mode="isolated",
                  mmr=Dec("0.005"))
    plan = compute_plan(req, sol)
    assert "liquidation_before_stop" in codes(plan["warnings"])
    assert plan["liquidation"]["price"] > plan["stop"]["price"]
    safe = compute_plan(replace(req, leverage=Dec("3")), sol)
    assert "liquidation_before_stop" not in codes(safe["warnings"])
    assert safe["liquidation"]["price"] < safe["stop"]["price"]


# ── CLI end to end (replayed responses, no network) ──────────────────────────
def run_cli(capsys, *argv):
    code = size.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_cli_long_sol(replay_env, capsys):
    code, out = run_cli(capsys, "--inst", "SOL-USDT-SWAP", "--side", "long", "--entry", "market",
                        "--stop", "-2%", "--tp", "50%@+5%, 50%@2R", "--risk", "1%")
    assert code == 0 and out["ok"]
    assert out["equity"] == {"usd": 5000.0, "basis": "USDT balance (eq)"}
    assert out["size"]["leverage"] == 3.0 and out["size"]["sz"] == 38.73
    assert out["atr"]["daily"] == pytest.approx(4.0554, abs=1e-3)
    assert "account_spot_mode" in codes(out["warnings"])          # the recorded account is acctLv=1


def test_cli_short_btc_roe_isolated(replay_env, capsys):
    code, out = run_cli(capsys, "--inst", "BTC-USDT-SWAP", "--side", "short", "--stop", "-1.5%",
                        "--tp", "50%roe", "--mgn-mode", "isolated")
    assert code == 0
    assert out["targets"][0]["price"] == pytest.approx(47001 * (1 - 0.5 / 3), abs=0.06)
    assert out["size"]["margin_mode"] == "isolated"


def test_cli_atr_stop_and_blocked_exit_code(replay_env, capsys):
    code, out = run_cli(capsys, "--inst", "SOL-USDT-SWAP", "--side", "long", "--stop", "atr1.5",
                        "--risk", "5%")
    assert code == 2 and out["blocked"] and out["atr"]["stop_bar"] == "4H"
    code, out = run_cli(capsys, "--inst", "SOL-USDT-SWAP", "--side", "long", "--stop", "70")
    assert code == 1 and "profit side" in out["error"]
    code, out = run_cli(capsys, "--inst", "DOGE-USDT-SWAP", "--side", "long", "--stop", "-2%")
    assert code == 1 and "No recorded response" in out["error"]
