"""Quote three ways to protect a spot holding. Read-only: nothing is ever ordered here.

    python hedge_quote.py --asset SOL --qty 50 --max-drawdown 20% --horizon 30

Variants:

  put     buy a protective put (floor at the strike, upside kept)
  collar  buy the put and sell a call (cheaper, upside capped at the call strike)
  perp    short the USDT perpetual as a delta hedge (value locked, funding paid/received)

For each one: cost in USD and % per year, break-even, maximum loss, upside given up (collar)
and funding (perp). Option contracts may be linear (USD-margined, premium quoted in USD per
coin) or inverse (coin-margined, premium quoted in the coin); `ctType` / `settleCcy` decide.
Liquidity is checked: bid/ask spread above 10%, no quotes, no volume and thin books are flagged.

Output is JSON. Exit code: 0 = ok, 1 = error.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from okx_client import OkxClient, OkxError  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)
from size import Instrument, SizeError, fee_rates  # noqa: E402
from targets import D, TargetError, join_signed_values, round_to_step  # noqa: E402

ZERO = Decimal(0)
DAY_MS = 86_400_000
SPREAD_WARN = Decimal("0.10")
STABLE = ("USD", "USDT", "USDC")


class HedgeError(ValueError):
    pass


def _n(value: Decimal | None, places: int = 2) -> float | None:
    return None if value is None else float(round(value, places))


def parse_pct(text: str) -> Decimal:
    """'20%', '-20%' or '0.2' -> 0.20 (always positive)."""
    s = text.strip().replace(" ", "").lstrip("+-")
    try:
        value = D(s[:-1]) / 100 if s.endswith("%") else D(s)
    except TargetError as exc:
        raise HedgeError(f"Cannot read a percentage from '{text}'") from exc
    if not ZERO < value < 1:
        raise HedgeError(f"Percentage must be between 0 and 100%: '{text}'")
    return value


# ── option contract maths ────────────────────────────────────────────────────
def option_spec(row: dict[str, Any]) -> dict[str, Any]:
    """Contract size and quoting convention of one option instrument.

    One contract covers ``ctVal x ctMult`` coins for both kinds. A linear (USD-margined)
    option quotes its premium in USD per coin; an inverse (coin-margined) one quotes it in the
    coin per coin, so its USD cost is ``price x spot``. The payoff valued in USD is the same:
    ``max(K - S, 0)`` per coin for a put.
    """
    mult = D(row.get("ctMult") or "1")
    coins = D(row["ctVal"]) * mult
    linear = row.get("ctType") == "linear" or row.get("settleCcy") in STABLE
    return {
        "instId": row["instId"], "strike": D(row["stk"]), "type": row["optType"],
        "exp_ms": int(row["expTime"]), "coins": coins, "kind": "linear" if linear else "inverse",
        "settle": row.get("settleCcy"), "lot": D(row["lotSz"]), "min": D(row["minSz"]),
        "tick": D(row["tickSz"]),
    }


def premium_usd_per_coin(price: Decimal, kind: str, spot: Decimal) -> Decimal:
    return price if kind == "linear" else price * spot


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black76(forward: Decimal, strike: Decimal, vol: Decimal, years: Decimal, opt_type: str) -> Decimal:
    """Undiscounted Black-76 value in USD per coin; used only when OKX gives no mark price."""
    f, k, s, t = float(forward), float(strike), float(vol), float(years)
    if t <= 0 or s <= 0:
        intrinsic = max(f - k, 0.0) if opt_type == "C" else max(k - f, 0.0)
        return D(repr(intrinsic))
    d1 = (math.log(f / k) + 0.5 * s * s * t) / (s * math.sqrt(t))
    d2 = d1 - s * math.sqrt(t)
    value = f * _cdf(d1) - k * _cdf(d2) if opt_type == "C" else k * _cdf(-d2) - f * _cdf(-d1)
    return D(repr(max(value, 0.0)))


def pick_expiry(specs: list[dict[str, Any]], now_ms: int, horizon_days: int) -> tuple[int, bool]:
    """Nearest expiry that covers the horizon; otherwise the latest one (flagged)."""
    expiries = sorted({s["exp_ms"] for s in specs if s["exp_ms"] > now_ms})
    if not expiries:
        raise HedgeError("No unexpired options for this underlying")
    target = now_ms + horizon_days * DAY_MS
    for exp in expiries:
        if exp >= target:
            return exp, True
    return expiries[-1], False


def pick_put(specs: list[dict[str, Any]], floor: Decimal) -> dict[str, Any]:
    """Lowest strike at or above the floor: the loss before premium stays within the limit."""
    puts = sorted((s for s in specs if s["type"] == "P"), key=lambda s: s["strike"])
    if not puts:
        raise HedgeError("No puts for this expiry")
    for s in puts:
        if s["strike"] >= floor:
            return s
    return puts[-1]


def pick_call(specs: list[dict[str, Any]], cap: Decimal, spot: Decimal) -> dict[str, Any]:
    calls = [s for s in specs if s["type"] == "C" and s["strike"] > spot]
    if not calls:
        raise HedgeError("No calls above spot for this expiry")
    return min(calls, key=lambda s: (abs(s["strike"] - cap), s["strike"]))


def quote_leg(
    client: OkxClient, spec: dict[str, Any], action: str, contracts: Decimal, spot: Decimal,
    greeks: dict[str, dict[str, Any]], years: Decimal,
) -> dict[str, Any]:
    """Price one option leg: ask for a buy, bid for a sell, mark price when the book is empty."""
    inst_id = spec["instId"]
    tick = client.ticker(inst_id)
    bid = D(tick["bidPx"]) if tick.get("bidPx") else None
    ask = D(tick["askPx"]) if tick.get("askPx") else None
    greek = greeks.get(inst_id, {})

    mark = None
    try:
        rows = client.run(["market", "mark-price", "--instType", "OPTION", "--instId", inst_id])
        if rows and rows[0].get("markPx"):
            mark = D(rows[0]["markPx"])
    except OkxError:
        mark = None
    mark_source = "OKX mark price"
    if mark is None and greek.get("markVol") and greek.get("fwdPx"):
        usd = black76(D(greek["fwdPx"]), spec["strike"], D(greek["markVol"]), years, spec["type"])
        mark = usd if spec["kind"] == "linear" else usd / spot
        mark_source = "Black-76 from OKX mark volatility"

    warnings: list[dict[str, str]] = []
    side_px = ask if action == "buy" else bid
    if side_px is not None:
        price, basis = side_px, "ask" if action == "buy" else "bid"
    elif mark is not None:
        price, basis = mark, f"mark ({mark_source})"
        warnings.append({
            "code": "no_quotes",
            "message": f"{inst_id}: no {'ask' if action == 'buy' else 'bid'} in the book; the "
                       "mark price is used. A real fill can be much worse or impossible.",
        })
    else:
        raise HedgeError(f"{inst_id}: no quotes and no mark price")

    spread_pct = None
    if bid is not None and ask is not None and bid + ask > 0:
        spread_pct = (ask - bid) / ((ask + bid) / 2)
        if spread_pct > SPREAD_WARN:
            warnings.append({
                "code": "wide_spread",
                "message": f"{inst_id}: bid/ask spread is {spread_pct * 100:.1f}% (above "
                           f"{SPREAD_WARN * 100:.0f}%); use limit orders.",
            })
    if D(tick.get("vol24h") or "0") == 0:
        warnings.append({"code": "no_volume",
                         "message": f"{inst_id}: no trades in the last 24 hours."})
    book = D((tick.get("askSz") if action == "buy" else tick.get("bidSz")) or "0")
    if side_px is not None and book < contracts:
        warnings.append({
            "code": "thin_book",
            "message": f"{inst_id}: only {book} contracts at the best price, {contracts} needed.",
        })

    per_coin = premium_usd_per_coin(price, spec["kind"], spot)
    return {
        "instId": inst_id, "action": action, "type": "put" if spec["type"] == "P" else "call",
        "strike": _n(spec["strike"], 4), "contracts": _n(contracts, 4),
        "coins_per_contract": _n(spec["coins"], 8), "kind": spec["kind"],
        "settle_ccy": spec["settle"],
        "price": _n(price, 6), "price_unit": "USD per coin" if spec["kind"] == "linear"
        else "coin per coin", "price_basis": basis,
        "bid": _n(bid, 6), "ask": _n(ask, 6), "mark": _n(mark, 6),
        "spread_pct": _n(spread_pct * 100 if spread_pct is not None else None),
        "vol24h": tick.get("vol24h"), "premium_usd_per_coin": _n(per_coin, 6),
        "premium_usd": _n(per_coin * contracts * spec["coins"]),
        "delta": _n(D(greek["delta"]), 4) if greek.get("delta") else None,
        "iv_pct": _n(D(greek["markVol"]) * 100) if greek.get("markVol") else None,
        "warnings": warnings,
        "_per_coin": per_coin,
    }


# ── variants ─────────────────────────────────────────────────────────────────
def annualized(pct: Decimal, days: Decimal) -> Decimal:
    return pct * Decimal(365) / days if days > 0 else ZERO


def put_variant(leg: dict[str, Any], spot: Decimal, qty: Decimal, hedged: Decimal,
                days: Decimal, max_dd: Decimal) -> dict[str, Any]:
    value = spot * qty
    strike = D(str(leg["strike"]))
    cost = leg["_per_coin"] * hedged
    floor_loss = (spot - strike) * hedged if strike < spot else ZERO
    max_loss = floor_loss + cost
    warnings = list(leg["warnings"])
    if max_loss / (spot * hedged) > max_dd:
        warnings.append({
            "code": "drawdown_above_limit_after_premium",
            "message": f"Loss at the floor plus the premium is "
                       f"{max_loss / (spot * hedged) * 100:.1f}%, above the "
                       f"{max_dd * 100:.0f}% limit. Take a higher strike for a tighter floor.",
        })
    return {
        "variant": "put",
        "summary": f"Buy {leg['contracts']} x {leg['instId']}",
        "legs": [_public(leg)],
        "cost_usd": _n(cost), "cost_pct": _n(cost / value * 100, 3),
        "cost_pct_annualized": _n(annualized(cost / value * 100, days)),
        "floor_price": _n(strike, 4),
        "breakeven_price": _n(spot + cost / hedged, 4),
        "max_loss_usd": _n(max_loss), "max_loss_pct": _n(max_loss / (spot * hedged) * 100),
        "upside": "unlimited, less the premium",
        "warnings": warnings,
    }


def collar_variant(put: dict[str, Any], call: dict[str, Any], spot: Decimal, qty: Decimal,
                   hedged: Decimal, days: Decimal, max_dd: Decimal) -> dict[str, Any]:
    value = spot * qty
    k_put, k_call = D(str(put["strike"])), D(str(call["strike"]))
    net = (put["_per_coin"] - call["_per_coin"]) * hedged     # > 0 = you pay, < 0 = you receive
    floor_loss = (spot - k_put) * hedged if k_put < spot else ZERO
    max_loss = floor_loss + net
    max_gain = (k_call - spot) * hedged - net
    warnings = put["warnings"] + [w for w in call["warnings"] if w not in put["warnings"]]
    if max_loss / (spot * hedged) > max_dd:
        warnings.append({
            "code": "drawdown_above_limit_after_premium",
            "message": f"Loss at the floor plus the net premium is "
                       f"{max_loss / (spot * hedged) * 100:.1f}%, above the "
                       f"{max_dd * 100:.0f}% limit.",
        })
    warnings.append({
        "code": "short_call_needs_margin",
        "message": "The sold call needs margin on OKX and can be assigned a loss above the "
                   "call strike; it is covered only while you keep the spot coins.",
    })
    return {
        "variant": "collar",
        "summary": f"Buy {put['contracts']} x {put['instId']}, sell {call['contracts']} x {call['instId']}",
        "legs": [_public(put), _public(call)],
        "cost_usd": _n(net), "cost_pct": _n(net / value * 100, 3),
        "cost_pct_annualized": _n(annualized(net / value * 100, days)),
        "floor_price": _n(k_put, 4), "cap_price": _n(k_call, 4),
        "breakeven_price": _n(spot + net / hedged, 4),
        "max_loss_usd": _n(max_loss), "max_loss_pct": _n(max_loss / (spot * hedged) * 100),
        "max_gain_usd": _n(max_gain), "max_gain_pct": _n(max_gain / (spot * hedged) * 100),
        "upside_given_up": f"Everything above {_n(k_call, 4)} "
                           f"(+{(k_call / spot - 1) * 100:.1f}% from spot)",
        "warnings": warnings,
    }


def perp_variant(client: OkxClient, asset: str, spot: Decimal, qty: Decimal, days: Decimal,
                 leverage: Decimal) -> dict[str, Any]:
    inst_id = f"{asset}-USDT-SWAP"
    inst_row = client.instrument(inst_id)
    inst = Instrument.from_api(inst_row)
    tick = client.ticker(inst_id)
    bid = D(tick["bidPx"])
    sz = round_to_step(qty / inst.unit, inst.lot_sz, "down")
    if sz < inst.min_sz:
        raise HedgeError(f"{qty} {asset} is below the minimum size of {inst_id}")
    hedged = sz * inst.unit
    notional = hedged * bid
    _, taker = fee_rates(client.fees("SWAP"), inst_row)
    fees = notional * taker * 2

    current = client.run(["market", "funding-rate", inst_id])[0]
    history = client.run(["market", "funding-rate", inst_id, "--history", "--limit", "90"])
    rates = [D(r.get("realizedRate") or r["fundingRate"]) for r in history]
    avg = sum(rates, ZERO) / len(rates) if rates else D(current["fundingRate"])
    period_ms = int(current["nextFundingTime"]) - int(current["fundingTime"])
    if period_ms <= 0:
        period_ms = 8 * 3_600_000
    periods = days * DAY_MS / period_ms
    funding = notional * avg * periods      # a short RECEIVES funding when the rate is positive
    net_cost = fees - funding
    value = spot * qty
    liq = bid * (1 + 1 / leverage) / (1 + Decimal("0.01"))
    warnings = [{
        "code": "full_delta_hedge",
        "message": "A perp short locks the value: no loss on the way down, no gain on the way "
                   "up. It is a full hedge, tighter than the drawdown you allowed.",
    }, {
        "code": "short_can_be_liquidated",
        "message": f"If the price rises to about {_n(liq, 4)} (+{(liq / bid - 1) * 100:.0f}%) "
                   f"the {leverage}x short is liquidated unless margin is added; the spot "
                   "coins do not back it automatically.",
    }, {
        "code": "funding_is_variable",
        "message": "Funding is an estimate from recent history and can change sign.",
    }]
    return {
        "variant": "perp",
        "summary": f"Short {_n(sz, 4)} x {inst_id} ({_n(hedged, 6)} {asset})",
        "instId": inst_id, "contracts": _n(sz, 4), "hedged_qty": _n(hedged, 6),
        "unhedged_qty": _n(qty - hedged, 6),
        "entry_price": _n(bid, 6), "notional_usd": _n(notional),
        "leverage": _n(leverage), "margin_usd": _n(notional / leverage),
        "fees_usd": _n(fees),
        "funding": {
            "current_rate_pct": _n(D(current["fundingRate"]) * 100, 4),
            "average_rate_pct": _n(avg * 100, 4), "sample_periods": len(rates),
            "period_hours": _n(Decimal(period_ms) / 3_600_000, 1),
            "expected_usd": _n(funding),
            "annualized_pct": _n(avg * Decimal(365 * DAY_MS) / period_ms * 100),
            "direction": "received by the short" if avg >= 0 else "paid by the short",
        },
        "cost_usd": _n(net_cost), "cost_pct": _n(net_cost / value * 100, 3),
        "cost_pct_annualized": _n(annualized(net_cost / value * 100, days)),
        "breakeven_price": None,
        "locked_price": _n(bid - net_cost / hedged, 4),
        # worst case from price alone: fees plus selling the hedge below spot; funding excluded
        "max_loss_usd": _n(fees + max(spot - bid, ZERO) * hedged),
        "max_loss_pct": _n((fees + max(spot - bid, ZERO) * hedged) / value * 100, 3),
        "upside_given_up": "All of it while the short is open",
        "approx_liquidation_price": _n(liq, 4),
        "warnings": warnings,
    }


def _public(leg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in leg.items() if not k.startswith("_") and k != "warnings"}


# ── main quote ───────────────────────────────────────────────────────────────
def build_quote(
    client: OkxClient, *, asset: str, qty: Decimal, max_dd: Decimal, horizon_days: int,
    now_ms: int, cap_pct: Decimal | None = None, uly: str | None = None,
    perp_leverage: Decimal = Decimal(3), spot_price: Decimal | None = None,
) -> dict[str, Any]:
    asset = asset.upper()
    if qty <= 0:
        raise HedgeError("Quantity must be positive")
    if horizon_days <= 0:
        raise HedgeError("Horizon must be at least one day")
    spot = spot_price or D(client.ticker(f"{asset}-USDT")["last"])
    floor = spot * (1 - max_dd)
    cap = spot * (1 + (cap_pct if cap_pct is not None else max_dd))
    uly = uly or f"{asset}-USD"
    variants: list[dict[str, Any]] = []
    notes: list[dict[str, str]] = []
    expiry: dict[str, Any] | None = None

    try:
        rows = client.run(["option", "instruments", "--uly", uly])
        specs = [option_spec(r) for r in rows if r.get("state", "live") == "live"]
        exp_ms, covers = pick_expiry(specs, now_ms, horizon_days)
        chain = [s for s in specs if s["exp_ms"] == exp_ms]
        days = Decimal(exp_ms - now_ms) / DAY_MS
        years = days / Decimal(365)
        exp_code = chain[0]["instId"].split("-")[-3]
        expiry = {"code": exp_code, "days_to_expiry": _n(days, 1), "covers_horizon": covers}
        if not covers:
            notes.append({
                "code": "expiry_before_horizon",
                "message": f"The longest listed expiry ({exp_code}) ends before the "
                           f"{horizon_days}-day horizon; the protection must be rolled.",
            })
        try:
            greek_rows = client.run(["option", "greeks", "--uly", uly, "--expTime", exp_code])
        except OkxError:
            greek_rows = []
        greeks = {g["instId"]: g for g in greek_rows}

        put_spec = pick_put(chain, floor)
        coins = put_spec["coins"]
        contracts = round_to_step(qty / coins, put_spec["lot"], "down")
        if contracts < put_spec["min"]:
            raise HedgeError(f"{qty} {asset} is below one option contract ({coins} {asset})")
        hedged = contracts * coins
        put_leg = quote_leg(client, put_spec, "buy", contracts, spot, greeks, years)
        variants.append(put_variant(put_leg, spot, qty, hedged, days, max_dd))
        try:
            call_spec = pick_call(chain, cap, spot)
            call_leg = quote_leg(client, call_spec, "sell", contracts, spot, greeks, years)
            variants.append(collar_variant(put_leg, call_leg, spot, qty, hedged, days, max_dd))
        except (HedgeError, OkxError) as exc:
            notes.append({"code": "collar_unavailable", "message": str(exc)})
        if qty - hedged > 0:
            notes.append({
                "code": "partly_unhedged",
                "message": f"{_n(qty - hedged, 6)} {asset} stays unhedged: one contract "
                           f"covers {coins} {asset}.",
            })
    except (HedgeError, OkxError) as exc:
        notes.append({"code": "options_unavailable", "message": str(exc)})
        days = Decimal(horizon_days)

    try:
        variants.append(perp_variant(client, asset, spot, qty, Decimal(horizon_days), perp_leverage))
    except (HedgeError, OkxError, SizeError, KeyError) as exc:
        notes.append({"code": "perp_unavailable", "message": str(exc)})

    if not variants:
        raise HedgeError("No hedge could be quoted: " + "; ".join(n["message"] for n in notes))
    return {
        "ok": True,
        "asset": asset, "qty": _n(qty, 8), "spot_price": _n(spot, 6),
        "position_value_usd": _n(spot * qty),
        "max_drawdown_pct": _n(max_dd * 100), "floor_price": _n(floor, 4),
        "cap_target_price": _n(cap, 4), "horizon_days": horizon_days,
        "underlying": uly, "expiry": expiry,
        "variants": variants,
        "notes": notes,
        "fees_note": "Option trading fees are not included in the option variants.",
        "next": "This is a quote only. Nothing was ordered. Show the variants with their "
                "warnings; placing any of them needs the user's explicit yes per order.",
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Hedge quote for a spot holding (prints JSON).")
    p.add_argument("--asset", required=True, help="Coin held on spot, e.g. SOL")
    p.add_argument("--qty", required=True, help="Amount of the coin, e.g. 50")
    p.add_argument("--max-drawdown", default="20%", help="Tolerated drawdown, e.g. 20%%")
    p.add_argument("--horizon", type=int, default=30, help="Protection horizon in days")
    p.add_argument("--cap", help="Collar: upside you agree to cap, e.g. 20%% (default: = drawdown)")
    p.add_argument("--uly", help="Option underlying, default <ASSET>-USD")
    p.add_argument("--perp-leverage", default="3")
    p.add_argument("--spot-price", help="Override the spot price")
    p.add_argument("--now-ms", type=int, help=argparse.SUPPRESS)
    p.add_argument("--config")
    p.add_argument("--live", action="store_true", help="Use the live account. Works only with [live] enabled = true in config.toml")
    return p


def main(argv: list[str] | None = None, client: OkxClient | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(join_signed_values(raw, ["--max-drawdown", "--cap"]))
    try:
        cfg = load_config(args.config)
        env = select_environment(cfg, args.live)
        client = client or OkxClient(**env)
        check_client_environment(client, args.live)
        result = build_quote(
            client, asset=args.asset, qty=D(args.qty), max_dd=parse_pct(args.max_drawdown),
            horizon_days=args.horizon,
            now_ms=args.now_ms if args.now_ms is not None else int(time.time() * 1000),
            cap_pct=parse_pct(args.cap) if args.cap else None, uly=args.uly,
            perp_leverage=D(args.perp_leverage.lower().rstrip("x")),
            spot_price=D(args.spot_price) if args.spot_price else None,
        )
        result = {**environment_fields(args.live), **result}
        code = 0
    except (HedgeError, OkxError, TargetError, ConfigError, SizeError) as exc:
        result, code = {"ok": False, "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
