import json
from decimal import Decimal as Dec

import pytest

import liq_check
from conftest import load
from liq_check import check_liquidation, fetch_tiers, pick_tier
from size import SizeError

TIERS = load("public_position-tiers_SWAP_isolated_SOL-USDT.json")["data"]
TAKER = Dec("0.0005")


def codes(items):
    return [i["code"] for i in items]


def run(sol, **kw):
    args = dict(side="long", entry=Dec("61.31"), stop=Dec("60.08"), sz=Dec("38.73"),
                lever=Dec("10"), mgn_mode="isolated", equity=Dec("5000"), taker=TAKER,
                tiers=TIERS)
    args.update(kw)
    return check_liquidation(sol.instrument, **args)


def test_pick_tier_by_position_size():
    assert pick_tier(TIERS, Dec("38.73"))["tier"] == "1"
    assert pick_tier(TIERS, Dec("5000"))["tier"] == "1"
    assert pick_tier(TIERS, Dec("5000.01"))["tier"] == "2"
    assert pick_tier(TIERS, Dec("15000"))["mmr"] == "0.0075"
    assert pick_tier(TIERS, Dec("99999999"))["tier"] == "12"      # beyond the table: last tier


def test_isolated_long_formula_with_tier_mmr(sol):
    out = run(sol)
    # 61.31 * (1 - 1/10) / (1 - 0.004 - 0.0005) = 55.428...
    expected = 61.31 * 0.9 / (1 - 0.0045)
    assert out["liquidation"]["price"] == pytest.approx(expected, abs=0.006)
    assert out["tier"] == {"tier": "1", "mmr": 0.004, "max_leverage": 100.0,
                           "source": "OKX position tiers"}
    assert out["ok"] and out["liquidation"]["ratio_to_stop"] > 1.5
    # the buffer moves liquidation 10% of the way back to the entry
    assert out["liquidation"]["price_with_buffer"] == pytest.approx(
        61.31 - (61.31 - expected) * 0.9, abs=0.006)


def test_isolated_short_is_symmetric(sol):
    out = run(sol, side="short", stop=Dec("62.54"))
    expected = 61.31 * 1.1 / (1 + 0.0045)
    assert out["liquidation"]["price"] == pytest.approx(expected, abs=0.006)
    assert out["liquidation"]["price"] > 62.54 and out["ok"]


def test_block_when_liquidation_comes_before_stop(sol):
    out = run(sol, lever=Dec("75"))                               # liq ~1.3% away, stop 2%
    assert out["blocked"] and codes(out["block_reasons"]) == ["liquidation_before_stop"]
    suggestion = out["block_reasons"][0]["suggestion"]
    safe = run(sol, lever=Dec(str(suggestion["max_safe_leverage"])))
    assert safe["ok"]
    worse = run(sol, lever=Dec(str(suggestion["max_safe_leverage"])) + 1)
    assert worse["blocked"]                                        # it is the highest safe one


def test_block_when_liquidation_is_closer_than_1_5_stops(sol):
    out = run(sol, lever=Dec("30"))                               # liq ~2.9% vs stop 2.0%
    assert out["blocked"] and codes(out["block_reasons"]) == ["liquidation_too_close"]
    assert 1 < out["liquidation"]["ratio_to_stop"] < 1.5
    relaxed = run(sol, lever=Dec("30"), min_ratio=Dec("1.2"), buffer_pct=Dec("0"))
    assert relaxed["ok"]


def test_leverage_above_tier_limit(sol):
    out = run(sol, sz=Dec("15000"), lever=Dec("60"), stop=Dec("61.20"))
    assert "leverage_above_tier_limit" in codes(out["block_reasons"])
    assert out["tier"]["tier"] == "3" and out["tier"]["max_leverage"] == 50.0


def test_cross_uses_whole_equity(sol):
    small = run(sol, mgn_mode="cross")                            # notional 2374 < equity 5000
    assert small["ok"] and small["liquidation"]["price"] is None
    assert small["effective_leverage"] == pytest.approx(0.4749, abs=1e-4)
    big = run(sol, mgn_mode="cross", sz=Dec("4000"), stop=Dec("60.70"))   # ~49x effective
    assert big["effective_leverage"] == pytest.approx(49.05, abs=0.01)
    assert big["blocked"]
    with pytest.raises(SizeError, match="equity"):
        run(sol, mgn_mode="cross", equity=None)


def test_fallback_when_tiers_are_missing(sol):
    out = run(sol, tiers=None, tiers_source="position tiers unavailable (URLError)")
    assert "tiers_fallback" in codes(out["warnings"])
    assert out["tier"]["mmr"] == pytest.approx(0.05)              # 0.5 / 10x
    with_tiers = run(sol)
    # the fallback is the more cautious of the two
    assert out["liquidation"]["price"] > with_tiers["liquidation"]["price"]


def test_inverse_and_spot(btc_inverse, sol_spot):
    inv = check_liquidation(btc_inverse.instrument, "long", Dec("47000"), Dec("46060"), Dec("47.6"),
                            Dec("5"), "isolated", None, TAKER, None, "n/a")
    mmr = 0.1
    assert inv["liquidation"]["price"] == pytest.approx(47000 * (1 + mmr + 0.0005) / 1.2, abs=0.06)
    spot = check_liquidation(sol_spot.instrument, "long", Dec("61.31"), Dec("58"), Dec("10"),
                             Dec("1"), "cross", Dec("5000"), TAKER, None)
    assert spot["ok"] and spot["liquidation"] is None


def test_stop_on_wrong_side(sol):
    with pytest.raises(SizeError, match="loss side"):
        run(sol, stop=Dec("62"))


def test_fetch_tiers_replay(replay_env):
    tiers, source = fetch_tiers("SWAP", "isolated", "SOL-USDT")
    assert len(tiers) == 12 and source == "OKX position tiers"
    tiers, source = fetch_tiers("SWAP", "cross", "DOGE-USDT")
    assert tiers is None and "no recorded tiers" in source


def test_fetch_tiers_network_failure_falls_back(monkeypatch):
    monkeypatch.delenv("OKX_RF_REPLAY_DIR", raising=False)
    monkeypatch.setenv("OKX_RF_PUBLIC_API", "https://127.0.0.1:9")
    tiers, source = fetch_tiers("SWAP", "isolated", "SOL-USDT", timeout=0.5)
    assert tiers is None and "unavailable" in source
    monkeypatch.setenv("OKX_RF_PUBLIC_API", "http://example.invalid")
    assert fetch_tiers("SWAP", "isolated", "SOL-USDT")[0] is None  # plain http is refused


def test_cli(replay_env, capsys):
    argv = ["--inst", "SOL-USDT-SWAP", "--side", "long", "--entry", "61.31", "--stop", "60.08",
            "--sz", "38.73", "--mgn-mode", "isolated"]
    assert liq_check.main(argv + ["--leverage", "10"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["tier"]["source"] == "OKX position tiers"
    assert liq_check.main(argv + ["--leverage", "75"]) == 2
    assert json.loads(capsys.readouterr().out)["blocked"]
    cross = [a if a != "isolated" else "cross" for a in argv]
    assert liq_check.main(cross) == 0                              # no cross tiers recorded -> fallback
    out = json.loads(capsys.readouterr().out)
    assert out["warnings"][0]["code"] == "tiers_fallback" and out["liquidation"]["price"] is None
    assert out["leverage"] == 3.0                                  # read from the exchange
