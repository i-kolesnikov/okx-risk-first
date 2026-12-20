"""Hedge quote: put, collar and perp short for a spot holding (recorded SOL-USD demo chain)."""
import json
from decimal import Decimal as Dec

import pytest

import hedge_quote
from conftest import FIXTURES, load
from hedge_quote import (
    HedgeError, black76, build_quote, option_spec, parse_pct, pick_call, pick_expiry, pick_put,
    premium_usd_per_coin,
)
from okx_client import OkxClient

NOW = 1797786800000          # 2026-12-20 17:13 UTC, when the chain was recorded
PUT, CALL = "SOL-USD_UM-270129-50-P", "SOL-USD_UM-270129-72-C"


class Chain(OkxClient):
    """Recorded responses, with optional overrides of single option tickers."""

    def __init__(self, tickers=None, drop=()):
        super().__init__(replay_dir=FIXTURES)
        self.tickers, self.drop = tickers or {}, set(drop)

    def run(self, args, allow_write=False):
        words = [a for a in args if not a.startswith("--")]
        if words[0] in self.drop:
            from okx_client import OkxError
            raise OkxError(f"{words[0]} unavailable")
        rows = super().run(args, allow_write)
        if words[:2] == ["market", "ticker"] and words[2] in self.tickers:
            return [{**rows[0], **self.tickers[words[2]]}]
        return rows


def quote(client=None, **over):
    args = dict(asset="SOL", qty=Dec("50"), max_dd=Dec("0.20"), horizon_days=30, now_ms=NOW)
    args.update(over)
    return build_quote(client or Chain(), **args)


def variant(out, name):
    return next(v for v in out["variants"] if v["variant"] == name)


def codes(items):
    return [i["code"] for i in items]


# ── contract conventions ─────────────────────────────────────────────────────
def test_linear_option_spec_from_the_api():
    row = next(r for r in load("option_instruments_SOL-USD.json") if r["instId"] == PUT)
    spec = option_spec(row)
    assert (spec["kind"], spec["coins"], spec["strike"], spec["type"]) == ("linear", Dec("0.1"), Dec("50"), "P")
    assert spec["settle"] == "USD" and spec["lot"] == Dec("1")


def test_inverse_option_premium_is_quoted_in_the_coin():
    # field layout of a coin-margined OKX option (BTC-USD): ctVal 1, ctMult 0.01, settle BTC
    row = {"instId": "BTC-USD-270129-40000-P", "stk": "40000", "optType": "P",
           "expTime": "1801209600000", "ctVal": "1", "ctMult": "0.01", "ctType": "",
           "settleCcy": "BTC", "lotSz": "1", "minSz": "1", "tickSz": "0.0001"}
    spec = option_spec(row)
    assert (spec["kind"], spec["coins"]) == ("inverse", Dec("0.01"))
    # 0.02 BTC per BTC at spot 47000 = 940 USD per BTC; a linear quote is already in USD
    assert premium_usd_per_coin(Dec("0.02"), "inverse", Dec("47000")) == Dec("940")
    assert premium_usd_per_coin(Dec("0.69"), "linear", Dec("60")) == Dec("0.69")


def test_strike_and_expiry_selection():
    specs = [option_spec(r) for r in load("option_instruments_SOL-USD.json")]
    exp, covers = pick_expiry(specs, NOW, 30)
    chain = [s for s in specs if s["exp_ms"] == exp]
    assert covers and chain[0]["instId"].split("-")[-3] == "270129"
    assert pick_expiry(specs, NOW, 3)[0] < exp                 # the weekly covers 3 days
    assert pick_expiry(specs, NOW, 90) == (exp, False)         # nothing covers 90 days
    assert pick_put(chain, Dec("48.168"))["strike"] == Dec("50")   # lowest strike >= floor
    assert pick_put(chain, Dec("50"))["strike"] == Dec("50")
    assert pick_call(chain, Dec("72.252"), Dec("60.21"))["strike"] == Dec("72")
    with pytest.raises(HedgeError):
        pick_expiry(specs, NOW + 400 * 86_400_000, 30)


def test_parse_pct_and_black76():
    assert parse_pct("20%") == parse_pct("-20%") == parse_pct("0.2") == Dec("0.2")
    with pytest.raises(HedgeError):
        parse_pct("150%")
    # put-call parity (undiscounted): C - P = F - K
    f, k, vol, t = Dec("63.85"), Dec("60"), Dec("0.55"), Dec("0.11")
    assert float(black76(f, k, vol, t, "C") - black76(f, k, vol, t, "P")) == pytest.approx(3.85, abs=1e-6)
    assert black76(f, k, vol, Dec(0), "P") == 0


# ── the quote on the recorded demo chain ─────────────────────────────────────
def test_quote_overview():
    out = quote()
    assert out["ok"] and out["spot_price"] == 60.21 and out["position_value_usd"] == 3010.5
    assert out["floor_price"] == 48.168 and out["underlying"] == "SOL-USD"
    assert out["expiry"]["code"] == "270129" and out["expiry"]["covers_horizon"]
    assert [v["variant"] for v in out["variants"]] == ["put", "collar", "perp"]
    assert "Nothing was ordered" in out["next"]


def test_protective_put():
    put = variant(quote(), "put")
    leg = put["legs"][0]
    assert leg["instId"] == PUT and leg["contracts"] == 500.0 and leg["coins_per_contract"] == 0.1
    assert leg["kind"] == "linear" and leg["price_unit"] == "USD per coin"
    # demo book is empty: priced at the OKX mark and flagged
    assert leg["price_basis"].startswith("mark") and leg["bid"] is None and leg["ask"] is None
    assert codes(put["warnings"]) == ["no_quotes", "no_volume"]
    # 0.688656 USD per coin x 50 SOL
    assert put["cost_usd"] == 34.43 and put["cost_pct"] == pytest.approx(1.144, abs=0.001)
    assert put["cost_pct_annualized"] == pytest.approx(1.144 * 365 / 39.6, abs=0.05)
    assert put["floor_price"] == 50.0
    assert put["breakeven_price"] == pytest.approx(60.21 + 0.6887, abs=0.001)
    # (60.21 - 50) x 50 + premium
    assert put["max_loss_usd"] == pytest.approx(510.5 + 34.43, abs=0.01)
    assert put["max_loss_pct"] == pytest.approx(18.1, abs=0.05)
    assert leg["delta"] == pytest.approx(-0.1002, abs=1e-4) and leg["iv_pct"] == 63.09


def test_collar():
    col = variant(quote(), "collar")
    assert [l["instId"] for l in col["legs"]] == [PUT, CALL]
    assert [l["action"] for l in col["legs"]] == ["buy", "sell"]
    # put 34.43 paid, call 93.64 received
    assert col["cost_usd"] == pytest.approx(34.43 - 93.64, abs=0.01)
    assert col["floor_price"] == 50.0 and col["cap_price"] == 72.0
    assert col["max_loss_usd"] == pytest.approx(510.5 - 59.21, abs=0.02)
    assert col["max_gain_usd"] == pytest.approx((72 - 60.21) * 50 + 59.21, abs=0.02)
    assert "72.0" in col["upside_given_up"]
    assert "short_call_needs_margin" in codes(col["warnings"])
    assert codes(col["warnings"]).count("no_quotes") == 2      # one per leg


def test_perp_delta_hedge():
    perp = variant(quote(), "perp")
    assert perp["instId"] == "SOL-USDT-SWAP" and perp["contracts"] == 50.0
    assert perp["hedged_qty"] == 50.0 and perp["unhedged_qty"] == 0.0
    f = perp["funding"]
    assert f["average_rate_pct"] == 0.01 and f["period_hours"] == 8.0 and f["sample_periods"] == 9
    assert f["direction"] == "received by the short"
    # notional x 0.01% x 3 periods a day x 30 days
    assert f["expected_usd"] == pytest.approx(perp["notional_usd"] * 0.0001 * 90, abs=0.01)
    assert f["annualized_pct"] == pytest.approx(10.95, abs=0.01)
    assert perp["fees_usd"] == pytest.approx(perp["notional_usd"] * 0.0005 * 2, abs=0.01)
    assert perp["cost_usd"] == pytest.approx(perp["fees_usd"] - f["expected_usd"], abs=0.01)
    assert {"full_delta_hedge", "short_can_be_liquidated", "funding_is_variable"} <= set(codes(perp["warnings"]))
    assert perp["approx_liquidation_price"] > perp["entry_price"]


# ── liquidity checks (synthetic books on top of the recorded chain) ──────────
def test_wide_spread_warns_and_buy_uses_the_ask():
    book = {PUT: {"bidPx": "0.60", "askPx": "0.80", "bidSz": "900", "askSz": "900", "vol24h": "120"}}
    put = variant(quote(Chain(tickers=book)), "put")
    leg = put["legs"][0]
    assert leg["price"] == 0.8 and leg["price_basis"] == "ask"
    assert leg["spread_pct"] == pytest.approx(28.57, abs=0.01)
    assert codes(put["warnings"]) == ["wide_spread"]
    assert put["cost_usd"] == 40.0


def test_tight_spread_and_thin_book():
    book = {PUT: {"bidPx": "0.68", "askPx": "0.70", "bidSz": "900", "askSz": "100", "vol24h": "120"},
            CALL: {"bidPx": "1.85", "askPx": "1.90", "bidSz": "900", "askSz": "900", "vol24h": "50"}}
    out = quote(Chain(tickers=book))
    put, col = variant(out, "put"), variant(out, "collar")
    assert codes(put["warnings"]) == ["thin_book"]           # 100 offered, 500 needed
    assert col["legs"][1]["price"] == 1.85 and col["legs"][1]["price_basis"] == "bid"
    assert col["cost_usd"] == pytest.approx((0.70 - 1.85) * 50, abs=0.01)


def test_premium_can_break_the_drawdown_limit():
    book = {PUT: {"bidPx": "3.9", "askPx": "4.0", "bidSz": "900", "askSz": "900", "vol24h": "9"}}
    put = variant(quote(Chain(tickers=book)), "put")
    # (60.21 - 50 + 4.0) / 60.21 = 23.6% > 20%
    assert "drawdown_above_limit_after_premium" in codes(put["warnings"])
    assert put["max_loss_pct"] == pytest.approx(23.6, abs=0.05)


# ── partial and failure paths ────────────────────────────────────────────────
def test_fractional_holding_leaves_a_remainder_unhedged():
    out = quote(qty=Dec("50.07"))
    assert variant(out, "put")["legs"][0]["contracts"] == 500.0
    assert codes(out["notes"]) == ["partly_unhedged"]
    assert variant(out, "perp")["unhedged_qty"] == 0.0        # swap lot is 0.01 SOL


def test_horizon_longer_than_any_expiry_is_flagged():
    out = quote(horizon_days=90)
    assert not out["expiry"]["covers_horizon"] and "expiry_before_horizon" in codes(out["notes"])


def test_without_options_the_perp_is_still_quoted():
    out = quote(Chain(drop={"option"}))
    assert [v["variant"] for v in out["variants"]] == ["perp"]
    assert codes(out["notes"]) == ["options_unavailable"]


def test_bad_input():
    with pytest.raises(HedgeError):
        quote(qty=Dec("0"))
    with pytest.raises(HedgeError):
        quote(horizon_days=0)
    small = quote(qty=Dec("0.05"))          # less than one 0.1 SOL option contract
    assert [v["variant"] for v in small["variants"]] == ["perp"]
    assert "below one option contract" in small["notes"][0]["message"]


def test_cli_prints_json_and_never_writes(monkeypatch, capsys, replay_env):
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)
    code = hedge_quote.main(["--asset", "sol", "--qty", "50", "--max-drawdown", "-20%",
                             "--horizon", "30", "--now-ms", str(NOW)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] and len(out["variants"]) == 3
    code = hedge_quote.main(["--asset", "DOGE", "--qty", "50", "--now-ms", str(NOW)])
    assert code == 1 and "error" in json.loads(capsys.readouterr().out)
