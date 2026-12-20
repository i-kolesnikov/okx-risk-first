"""Risk-first position sizer.

Risk comes first: the size is derived from the money you accept to lose at the
stop (price move plus entry and exit fees), never the other way round.

    python size.py --inst SOL-USDT-SWAP --side long --entry market \
        --stop -2% --tp "50%@+5%, 50%@2R" --risk 1%

Reverse mode: give the profit you want and the script returns the size and the
risk that comes with it. If that risk is above the limit the trade is blocked
and alternatives are listed.

    python size.py --inst BTC-USDT-SWAP --side short --entry 47000 \
        --stop 47600 --tp 45500 --target-profit '$200'

Output is JSON. Exit code: 0 = ok, 2 = blocked, 1 = error.
All money figures are in the quote currency (USDT/USD); for inverse contracts
coin PnL is valued at the exit price.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from okx_client import OkxClient, OkxError, inst_type_of  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, environment_fields, load_config, resolve_preset, select_environment,
)
from targets import (  # noqa: E402
    D,
    TargetError,
    TradeContext,
    check_side,
    describe,
    join_signed_values,
    normalize_side,
    parse_spec,
    parse_take_profits,
    resolve_price,
    round_to_step,
)

DEFAULT_RISK_PCT = Decimal("1")
HARD_MAX_RISK_PCT = Decimal("3")
RR_WARN = Decimal("5")
MIN_RR_BLOCK = Decimal("1.5")
ATR_MULT_WARN = Decimal("3")
ATR_PERIOD = 14
CANDLE_LIMIT = 30
ZERO = Decimal(0)
ONE = Decimal(1)
TRAIL_KINDS = ("trail_atr", "trail_pct")


class SizeError(ValueError):
    """The request cannot be sized."""


# ── instrument ───────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Instrument:
    inst_id: str
    inst_type: str
    kind: str            # "spot" | "linear" | "inverse"
    unit: Decimal        # ctVal * ctMult (1 for spot)
    unit_ccy: str
    settle_ccy: str
    lot_sz: Decimal
    min_sz: Decimal
    tick_sz: Decimal
    max_mkt_sz: Decimal | None
    max_lever: Decimal | None
    group_id: str
    state: str

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> "Instrument":
        inst_type = row["instType"]
        if inst_type == "SPOT":
            kind, unit, unit_ccy, settle = "spot", ONE, row["baseCcy"], row["quoteCcy"]
        elif inst_type in ("SWAP", "FUTURES"):
            kind = row["ctType"]
            if kind not in ("linear", "inverse"):
                raise SizeError(f"Unknown contract type '{kind}' for {row['instId']}")
            unit = D(row["ctVal"]) * D(row.get("ctMult") or "1")
            unit_ccy, settle = row["ctValCcy"], row["settleCcy"]
        else:
            raise SizeError(f"{inst_type} is not sized here (options go through hedge_quote.py)")

        def opt(key: str) -> Decimal | None:
            return D(row[key]) if row.get(key) else None

        return cls(
            inst_id=row["instId"], inst_type=inst_type, kind=kind, unit=unit, unit_ccy=unit_ccy,
            settle_ccy=settle, lot_sz=D(row["lotSz"]), min_sz=D(row["minSz"]),
            tick_sz=D(row["tickSz"]), max_mkt_sz=opt("maxMktSz"), max_lever=opt("lever"),
            group_id=str(row.get("groupId", "")), state=row.get("state", ""),
        )

    def notional(self, sz: Decimal, price: Decimal) -> Decimal:
        """USD notional at ``price`` of ``sz`` contracts (or base units for spot)."""
        return sz * self.unit if self.kind == "inverse" else sz * self.unit * price

    def sz_for_notional(self, notional: Decimal, price: Decimal) -> Decimal:
        return notional / self.unit if self.kind == "inverse" else notional / (self.unit * price)

    def base_qty(self, sz: Decimal, price: Decimal) -> Decimal:
        return sz * self.unit / price if self.kind == "inverse" else sz * self.unit

    def exit_fee_factor(self, entry: Decimal, exit_px: Decimal) -> Decimal:
        """Exit notional relative to entry notional (the base of the exit fee)."""
        return ONE if self.kind == "inverse" else exit_px / entry


@dataclass(frozen=True)
class Market:
    instrument: Instrument
    bid: Decimal
    ask: Decimal
    last: Decimal
    maker: Decimal            # fee rate as a positive cost, e.g. 0.0002
    taker: Decimal
    equity: Decimal
    equity_basis: str = "override"
    leverage: Decimal = ONE
    atr_stop: Decimal | None = None
    atr_stop_bar: str | None = None
    atr_daily: Decimal | None = None
    acct_lv: str | None = None
    pos_mode: str | None = None


@dataclass(frozen=True)
class Request:
    side: str
    entry: str = "market"
    stop: str = ""
    tp: str | None = None
    risk: str | None = None
    target_profit: str | None = None
    leverage: Decimal | None = None
    mgn_mode: str = "cross"
    entry_type: str | None = None      # market | limit | post_only
    default_risk_pct: Decimal = DEFAULT_RISK_PCT
    max_risk_pct: Decimal = HARD_MAX_RISK_PCT
    mmr: Decimal | None = None
    preset: str | None = None
    be_after: str = "off"                       # tp1 | <k>R | off
    be_after_explicit: bool = False             # --be-after given: beats a flag inside --tp
    min_rr_block: Decimal | None = MIN_RR_BLOCK  # block below this R:R to the last take-profit
    force_rr: bool = False                      # --force-rr: turn that block into a warning
    min_rr_warn: Decimal | None = None          # preset: warn below this R:R
    max_target_atr_daily: Decimal | None = ATR_MULT_WARN  # warn beyond k x ATR(14, 1D); None = off
    levels: tuple[Decimal, ...] = ()            # strong levels supplied by the user/agent
    stop_buffer_atr: Decimal = ZERO             # structure stop: level -/+ k x ATR
    default_stop_atr: Decimal = Decimal("1.5")  # no stop given: k x ATR of the entry timeframe
    min_stop_atr: Decimal = Decimal("0.5")      # warn if the stop is closer than k x ATR


# ── helpers ──────────────────────────────────────────────────────────────────
def wilder_atr(candles: list[list[str]], period: int = ATR_PERIOD) -> Decimal | None:
    """Wilder ATR over confirmed candles. OKX rows: [ts, o, h, l, c, ..., confirm]."""
    rows = [r for r in candles if len(r) < 9 or r[8] == "1"]
    rows.sort(key=lambda r: int(r[0]))
    if len(rows) < period + 1:
        return None
    trs: list[Decimal] = []
    for prev, cur in zip(rows, rows[1:]):
        high, low, prev_close = D(cur[2]), D(cur[3]), D(prev[4])
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    atr = sum(trs[:period], ZERO) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def fee_rates(fee_row: dict[str, Any], inst_row: dict[str, Any]) -> tuple[Decimal, Decimal]:
    """(maker, taker) as positive costs from ``okx account fees``. Rebates count as 0."""
    maker = taker = None
    group = str(inst_row.get("groupId", ""))
    for g in fee_row.get("feeGroup") or []:
        if str(g.get("groupId")) == group and g.get("maker") and g.get("taker"):
            maker, taker = g["maker"], g["taker"]
            break
    if maker is None:
        suffix = ""
        if inst_row.get("ctType") == "linear":
            suffix = {"USDT": "U", "USDC": "USDC"}.get(inst_row.get("settleCcy", ""), "")
        maker = fee_row.get(f"maker{suffix}") or fee_row.get("maker")
        taker = fee_row.get(f"taker{suffix}") or fee_row.get("taker")
    if not maker or not taker:
        raise SizeError("Fee rates are missing in the account fees response")
    return max(ZERO, -D(maker)), max(ZERO, -D(taker))


def parse_risk(text: str, equity: Decimal) -> tuple[Decimal, Decimal]:
    """'1%' / '1' -> percent of equity, '$100' / '100usd' -> USD. Returns (usd, pct)."""
    s = text.strip().lower().replace(" ", "")
    if equity <= 0:
        raise SizeError("Account equity must be positive")
    try:
        if s.startswith("$") or s.endswith(("$", "usd", "usdt")):
            usd = D(s.strip("$").removesuffix("usdt").removesuffix("usd"))
            pct = usd / equity * 100
        else:
            pct = D(s.rstrip("%"))
            usd = equity * pct / 100
    except TargetError as exc:
        raise SizeError(f"Cannot parse risk '{text}' (use 1% or $100)") from exc
    if usd <= 0:
        raise SizeError("Risk must be positive")
    return usd, pct


def parse_usd(text: str) -> Decimal:
    s = text.strip().lower().replace(" ", "").lstrip("+")
    try:
        value = D(s.strip("$").removesuffix("usdt").removesuffix("usd"))
    except TargetError as exc:
        raise SizeError(f"Cannot parse amount '{text}' (use $200)") from exc
    if value <= 0:
        raise SizeError("Target profit must be positive")
    return value


def liquidation_estimate(
    kind: str, direction: int, entry: Decimal, eff_lever: Decimal, mmr: Decimal, fee: Decimal
) -> Decimal | None:
    """Single-position liquidation price. None = cannot be liquidated at this leverage."""
    if kind == "spot" or eff_lever <= 0:
        return None
    inv = ONE / eff_lever
    if kind == "linear":
        if direction > 0:
            price = entry * (1 - inv) / (1 - mmr - fee)
        else:
            price = entry * (1 + inv) / (1 + mmr + fee)
    else:
        if direction > 0:
            price = entry * (1 + mmr + fee) / (1 + inv)
        else:
            if inv >= 1:
                return None
            price = entry * (1 - mmr - fee) / (1 - inv)
    return price if price > 0 else None


def _n(value: Decimal | None, places: int = 2) -> float | None:
    if value is None:
        return None
    return float(round(value, places))


def _px(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _s(value: Decimal) -> str:
    return format(value.normalize(), "f")


# ── core ─────────────────────────────────────────────────────────────────────
def compute_plan(req: Request, mkt: Market) -> dict[str, Any]:
    inst = mkt.instrument
    warnings: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []

    side = normalize_side(req.side)
    d = 1 if side == "long" else -1
    if inst.kind == "spot" and side == "short":
        raise SizeError("Spot cannot be sold short here; use a perpetual swap for a short")
    if inst.state and inst.state != "live":
        raise SizeError(f"{inst.inst_id} is not tradable (state={inst.state})")
    if req.mgn_mode not in ("cross", "isolated"):
        raise SizeError("mgn_mode must be cross or isolated")
    equity = mkt.equity
    if equity <= 0:
        raise SizeError("Account equity must be positive")

    # entry
    if req.entry.strip().lower() in ("market", "mkt", ""):
        entry = mkt.ask if side == "long" else mkt.bid
        entry_type = "market"
    else:
        entry = round_to_step(D(req.entry), inst.tick_sz)
        entry_type = req.entry_type or "limit"
        if entry_type == "market":
            raise SizeError("entry_type=market cannot be combined with an entry price")
        crosses = entry >= mkt.ask if side == "long" else entry <= mkt.bid
        if crosses:
            warnings.append({
                "code": "limit_crosses_book",
                "message": f"Limit {entry} is through the market ({mkt.bid}/{mkt.ask}): "
                           "it fills at once as a taker; a post_only order would be rejected.",
            })
    if entry <= 0:
        raise SizeError("Entry price must be positive")
    if entry_type not in ("market", "limit", "post_only"):
        raise SizeError("entry_type must be market, limit or post_only")

    lever = ONE if inst.kind == "spot" else (req.leverage or mkt.leverage or ONE)
    if lever <= 0:
        raise SizeError("Leverage must be positive")
    if inst.max_lever and inst.kind != "spot" and lever > inst.max_lever:
        raise SizeError(f"Leverage {lever}x is above the instrument maximum {inst.max_lever}x")

    fee_in = mkt.maker if entry_type == "post_only" else mkt.taker
    fee_out = mkt.taker  # stops and trigger take-profits execute as market orders

    # stop
    stop_text = (req.stop or "").strip()
    stop_basis = "given"
    if not stop_text:
        # No structural level supplied: fall back to k x ATR(14) of the entry timeframe.
        if not mkt.atr_stop:
            raise SizeError("A stop is mandatory: give --stop, or make ATR available for the "
                            "default ATR stop")
        stop_text = f"atr{_s(req.default_stop_atr)}"
        stop_basis = f"default {_s(req.default_stop_atr)} x ATR({ATR_PERIOD}, {mkt.atr_stop_bar})"
    ctx = TradeContext(side=side, entry=entry, leverage=lever, equity=equity, atr=mkt.atr_stop)
    stop_spec = parse_spec(stop_text)
    stop_raw = resolve_price(stop_spec, ctx, "stop")
    structure_level = None
    if req.stop_buffer_atr > 0:
        if stop_spec.kind != "price":
            raise SizeError("--stop-buffer-atr needs the stop given as a price level")
        if not mkt.atr_stop:
            raise SizeError("ATR is not available for the stop buffer")
        structure_level = stop_raw
        stop_raw = stop_raw - d * req.stop_buffer_atr * mkt.atr_stop
        stop_basis = (f"structure level {_s(structure_level)} + {_s(req.stop_buffer_atr)} x "
                      f"ATR({ATR_PERIOD}, {mkt.atr_stop_bar})")
    stop = round_to_step(stop_raw, inst.tick_sz)
    check_side(stop, ctx, "stop")
    ctx = replace(ctx, stop=stop)
    stop_move = abs(stop / entry - 1)
    k_stop = inst.exit_fee_factor(entry, stop)
    loss_per_notional = stop_move + fee_in + k_stop * fee_out

    # risk budget
    budget_usd, budget_pct = parse_risk(req.risk or f"{req.default_risk_pct}%", equity)
    if budget_pct > req.max_risk_pct:
        blocks.append({
            "code": "risk_above_hard_max",
            "message": f"Risk {budget_pct:.2f}% of equity is above the hard maximum "
                       f"{req.max_risk_pct}% per trade.",
        })

    levels, flags = parse_take_profits(req.tp)
    reverse = req.target_profit is not None
    covered = sum((lv.fraction for lv in levels), ZERO)
    full_cover = abs(covered - ONE) < Decimal("1e-9")

    # size
    gain_per_notional: Decimal | None = None
    target_profit: Decimal | None = None
    if reverse:
        target_profit = parse_usd(req.target_profit or "")
        if not levels:
            raise SizeError("Reverse mode needs at least one take-profit (--tp)")
        gain = -fee_in
        for lv in levels:
            if lv.spec.kind in TRAIL_KINDS:
                raise SizeError(
                    "Reverse mode needs fixed take-profits: give --tp without trailing tranches"
                )
            if lv.spec.kind in ("usd", "dep"):
                raise SizeError(
                    f"Take-profit '{lv.spec.raw}' is itself a money amount; in reverse mode "
                    "give targets as price, %, %ROE or R"
                )
            px = round_to_step(resolve_price(lv.spec, ctx, "tp"), inst.tick_sz)
            check_side(px, ctx, "tp")
            gain += lv.fraction * (abs(px / entry - 1) - inst.exit_fee_factor(entry, px) * fee_out)
        if gain <= 0:
            raise SizeError("Targets are too close: fees eat the whole profit")
        gain_per_notional = gain
        sz = round_to_step(
            inst.sz_for_notional(target_profit / gain, entry), inst.lot_sz, "up"
        )
    else:
        sz = round_to_step(
            inst.sz_for_notional(budget_usd / loss_per_notional, entry), inst.lot_sz, "down"
        )

    base = {
        "instrument": {
            "instId": inst.inst_id, "instType": inst.inst_type, "kind": inst.kind,
            "ctVal": _px(inst.unit), "ctValCcy": inst.unit_ccy, "settleCcy": inst.settle_ccy,
            "lotSz": _px(inst.lot_sz), "minSz": _px(inst.min_sz), "tickSz": _px(inst.tick_sz),
        },
        "mode": "reverse" if reverse else "risk",
        "side": side,
        "equity": {"usd": _n(equity), "basis": mkt.equity_basis},
        "entry": {"price": _px(entry), "type": entry_type,
                  "bid": _px(mkt.bid), "ask": _px(mkt.ask)},
    }

    if sz < inst.min_sz:
        min_notional = inst.notional(inst.min_sz, entry)
        min_risk = min_notional * loss_per_notional
        blocks.append({
            "code": "below_min_size",
            "message": f"The risk budget ${budget_usd:.2f} buys less than the minimum order "
                       f"size {inst.min_sz}. The smallest order risks ${min_risk:.2f} "
                       f"({min_risk / equity * 100:.2f}% of equity) with this stop.",
            "min_sz": _px(inst.min_sz),
            "min_risk_usd": _n(min_risk),
            "min_risk_pct": _n(min_risk / equity * 100, 4),
        })
        return {"ok": False, "blocked": True, "block_reasons": blocks, "warnings": warnings,
                **base, "stop": {"input": stop_spec.raw, "price": _px(stop)},
                "risk": {"budget_usd": _n(budget_usd), "budget_pct": _n(budget_pct, 4)}}

    notional = inst.notional(sz, entry)
    ctx = replace(ctx, notional=notional)
    margin = notional / lever
    price_loss = notional * stop_move
    fees_at_stop = notional * (fee_in + k_stop * fee_out)
    risk_usd = price_loss + fees_at_stop
    risk_pct = risk_usd / equity * 100

    if risk_pct > req.max_risk_pct and not any(b["code"] == "risk_above_hard_max" for b in blocks):
        blocks.append({
            "code": "risk_above_hard_max",
            "message": f"This size risks {risk_pct:.2f}% of equity, above the hard maximum "
                       f"{req.max_risk_pct}% per trade.",
        })

    alternatives: list[dict[str, Any]] = []
    if reverse and risk_usd > budget_usd * Decimal("1.0001"):
        blocks.append({
            "code": "reverse_risk_above_limit",
            "message": f"A ${target_profit:.2f} profit at these targets needs {risk_pct:.2f}% "
                       f"risk (${risk_usd:.2f}); the limit is {budget_pct:.2f}% "
                       f"(${budget_usd:.2f}). See alternatives.",
        })
        alternatives = _reverse_alternatives(
            inst, d, entry, stop, stop_move, fee_in, fee_out, budget_usd, loss_per_notional,
            gain_per_notional or ZERO, target_profit or ZERO, notional, ctx,
        )

    # take-profit tranches
    targets: list[dict[str, Any]] = []
    tp_orders: list[dict[str, str]] = []
    trail_orders: list[dict[str, str]] = []
    allocated = fixed_sz = ZERO
    gross_profit = net_profit = weighted_r = ZERO
    last_r: Decimal | None = None
    first_fixed_px: Decimal | None = None
    for i, lv in enumerate(levels):
        last = i == len(levels) - 1
        if last and full_cover:
            sz_i = sz - allocated
        else:
            sz_i = round_to_step(sz * lv.fraction, inst.lot_sz, "down")
        allocated += sz_i
        notional_i = inst.notional(sz_i, entry)
        if sz_i <= 0:
            warnings.append({
                "code": "tranche_rounds_to_zero",
                "message": f"TP{i + 1} ({lv.spec.raw}) gets no size after rounding to lotSz; "
                           "use fewer take-profits or a bigger position.",
            })
            continue
        if lv.spec.kind in TRAIL_KINDS:
            if inst.kind == "spot":
                raise SizeError("Trailing tranches are supported for swaps and futures only")
            if lv.spec.kind == "trail_atr":
                if not mkt.atr_daily:
                    raise SizeError("ATR(14, 1D) is not available for the trailing tranche")
                spread = round_to_step(lv.spec.value * mkt.atr_daily, inst.tick_sz)
                basis = f"{_s(lv.spec.value)} x ATR({ATR_PERIOD}, 1D) at entry"
            else:
                spread = round_to_step(lv.spec.value * entry, inst.tick_sz)
                basis = f"{_s(lv.spec.value * 100)}% of the entry price"
            spread = max(spread, inst.tick_sz)
            if sz_i < inst.min_sz:
                warnings.append({
                    "code": "tranche_below_min_size",
                    "message": f"TP{i + 1} size {sz_i} is below minSz {inst.min_sz}; "
                               "it cannot be placed as a separate order.",
                })
            targets.append({
                "index": i + 1, "input": lv.spec.raw, "type": "trailing",
                "share_pct": _n(lv.fraction * 100), "sz": _px(sz_i),
                "callback_spread": _px(spread), "callback_pct": _n(spread / entry * 100, 3),
                "callback_r": _n(spread / abs(entry - stop), 2), "basis": basis,
                "activation": "immediate",
                "note": "Trails the best price by a fixed distance; it only ever tightens. "
                        "Until it is tighter than the stop-loss, the stop-loss protects this part.",
            })
            trail_orders.append({"sz": _s(sz_i), "callbackSpread": _s(spread)})
            continue
        price = round_to_step(resolve_price(lv.spec, ctx, "tp", notional_i), inst.tick_sz)
        check_side(price, ctx, "tp")
        view = describe(price, ctx, notional_i)
        fixed_sz += sz_i
        if first_fixed_px is None:
            first_fixed_px = price
        if view["r"] is not None and (last_r is None or view["r"] > last_r):
            last_r = view["r"]
        fee_i = notional_i * (fee_in + inst.exit_fee_factor(entry, price) * fee_out)
        usd = view["usd"] or ZERO
        gross_profit += usd
        net_profit += usd - fee_i
        weighted_r += sz_i * (view["r"] or ZERO)
        if sz_i < inst.min_sz:
            warnings.append({
                "code": "tranche_below_min_size",
                "message": f"TP{i + 1} size {sz_i} is below minSz {inst.min_sz}; "
                           "it cannot be placed as a separate order.",
            })
        target = {
            "index": i + 1, "input": lv.spec.raw, "share_pct": _n(lv.fraction * 100),
            "type": "fixed", "sz": _px(sz_i), "price": _px(price),
            "pct_price": _n(view["pct_price"], 3), "pct_roe": _n(view["pct_roe"], 2),
            "usd": _n(usd), "usd_net": _n(usd - fee_i), "pct_dep": _n(view["pct_dep"], 3),
            "r": _n(view["r"], 2), "fee_usd": _n(fee_i),
        }
        reach = _reachability(view, price, entry, d, ctx, mkt, inst, req.max_target_atr_daily)
        if reach:
            target["warning"] = reach["message"]
            warnings.append({**reach, "target": i + 1})
        targets.append(target)
        tp_orders.append({"sz": _s(sz_i), "tpTriggerPx": _s(price)})

    runner = sz - allocated
    rr = None
    if targets:
        rr = {
            "gross": _n(weighted_r / fixed_sz, 2) if fixed_sz else None,
            # both figures cover the fixed take-profits only, against their share of the risk
            "net": _n(net_profit / (risk_usd * fixed_sz / sz), 2) if fixed_sz else None,
            "basis": "fixed take-profits only" if allocated > fixed_sz else "all take-profits",
            "to_last_tp": _n(last_r, 2),
            "covered_pct": _n(allocated / sz * 100),
            "fixed_pct": _n(fixed_sz / sz * 100),
            "trailing_pct": _n((allocated - fixed_sz) / sz * 100),
        }

    # R:R rules. 1R = entry->stop distance; measured to the furthest fixed take-profit.
    if last_r is not None:
        if req.min_rr_block is not None and last_r < req.min_rr_block:
            item = {
                "code": "rr_below_minimum",
                "message": f"R:R to the last take-profit is {last_r:.2f}, below the minimum "
                           f"{req.min_rr_block}. Move the target, tighten the stop, or pass "
                           "--force-rr to override.",
            }
            if req.force_rr:
                warnings.append({**item, "message": item["message"].rsplit(" Move", 1)[0]
                                 + " Allowed by --force-rr."})
            else:
                blocks.append(item)
        elif req.min_rr_warn and last_r < req.min_rr_warn:
            warnings.append({
                "code": "rr_below_preset",
                "message": f"R:R to the last take-profit is {last_r:.2f}; the "
                           f"{req.preset or 'chosen'} preset expects at least {req.min_rr_warn}.",
            })

    # strong levels: a take-profit beyond the nearest one is likely to stall there
    ahead = sorted((lv for lv in req.levels if d * (lv - entry) > 0), key=lambda x: d * x)
    if ahead:
        nearest = ahead[0]
        for t in targets:
            if t["type"] == "fixed" and d * (D(t["price"]) - nearest) > 0:
                warnings.append({
                    "code": "target_beyond_level", "target": t["index"],
                    "message": f"TP{t['index']} {t['price']} is beyond the nearest strong level "
                               f"{_s(nearest)}; price may stall there first.",
                })

    # break-even move
    breakeven = None
    be = (req.be_after or "off").lower()
    if "move_sl_to_be_after_tp1" in flags and not req.be_after_explicit:
        be = "tp1"
    if be != "off":
        if be == "tp1":
            trigger = first_fixed_px
        else:
            trigger = round_to_step(entry + d * D(be.rstrip("r")) * abs(entry - stop), inst.tick_sz)
        if trigger is not None:
            be_px = round_to_step(entry * (1 + d * (fee_in + fee_out)), inst.tick_sz,
                                  "up" if d > 0 else "down")
            breakeven = {
                "after": "tp1" if be == "tp1" else be.upper(),
                "trigger_price": _px(trigger), "new_stop": _px(be_px),
                "note": "When the mark price reaches the trigger, move the stop-loss to "
                        "new_stop (entry plus fees). Not automatic: amend the stop then.",
            }
        else:
            warnings.append({"code": "be_after_without_target",
                             "message": "be_after=tp1 needs a fixed take-profit; ignored."})

    # generic warnings
    if stop_move < 3 * mkt.taker:
        warnings.append({
            "code": "stop_too_tight_for_fees",
            "message": f"Stop is {stop_move * 100:.3f}% away; fees take "
                       f"{fees_at_stop / risk_usd * 100:.0f}% of the risk budget.",
        })
    if mkt.atr_stop and abs(entry - stop) < mkt.atr_stop * req.min_stop_atr:
        warnings.append({
            "code": "stop_inside_noise",
            "message": f"Stop distance {abs(entry - stop)} is under {_s(req.min_stop_atr)} x "
                       f"ATR({ATR_PERIOD}, {mkt.atr_stop_bar}) = {mkt.atr_stop:.4f}: "
                       "normal noise can take it out.",
        })
    if entry_type == "market" and inst.max_mkt_sz and sz > inst.max_mkt_sz:
        warnings.append({
            "code": "above_max_market_size",
            "message": f"Size {sz} is above the market-order limit {inst.max_mkt_sz}; "
                       "use limit orders or split the entry.",
        })
    if margin > equity:
        warnings.append({
            "code": "margin_above_equity",
            "message": f"Required margin ${margin:.2f} at {lever}x is above equity "
                       f"${equity:.2f}; the order would be rejected. Raise the leverage or cut the risk.",
        })
    if inst.kind != "spot" and mkt.acct_lv == "1":
        warnings.append({
            "code": "account_spot_mode",
            "message": "Account is in Spot mode (acctLv=1): derivatives cannot be traded "
                       "until the account mode is switched to Futures or Multi-currency margin.",
        })
    if runner > 0 and targets:
        warnings.append({
            "code": "runner_without_target",
            "message": f"{runner} of {sz} has no take-profit and stays open until the stop "
                       "or a manual close.",
        })

    # liquidation (single-position estimate; liq_check.py refines it with OKX tiers)
    liquidation = None
    if inst.kind != "spot":
        eff_lever = lever if req.mgn_mode == "isolated" else notional / equity
        mmr = req.mmr if req.mmr is not None else ZERO
        liq = liquidation_estimate(inst.kind, d, entry, eff_lever, mmr, mkt.taker)
        if liq is not None:
            liq = round_to_step(liq, inst.tick_sz)
        liquidation = {
            "price": _px(liq),
            "margin_mode": req.mgn_mode,
            "mmr_used": _px(mmr),
            "approximate": True,
            "note": (
                "Isolated: margin of this position only."
                if req.mgn_mode == "isolated"
                else "Cross: assumes this is the only position and all equity backs it."
            ) + (
                " At this size the position cannot be liquidated by price alone."
                if liq is None
                else " MMR not supplied, so this is the bankruptcy price; real liquidation "
                     "comes earlier. Run liq_check.py."
                if req.mmr is None
                else ""
            ),
        }
        if liq is not None and d * (stop - liq) <= 0:
            warnings.append({
                "code": "liquidation_before_stop",
                "message": f"Estimated liquidation {liq} is hit before the stop {stop}. "
                           "Lower the leverage or tighten the stop.",
            })

    stop_view = describe(stop, ctx, notional)
    blocked = bool(blocks)
    result: dict[str, Any] = {
        "ok": not blocked,
        "blocked": blocked,
        "block_reasons": blocks,
        "warnings": warnings,
        **base,
        "stop": {
            "input": stop_spec.raw, "price": _px(stop), "basis": stop_basis,
            "structure_level": _px(structure_level),
            "atr_multiple": _n(abs(entry - stop) / mkt.atr_stop, 2) if mkt.atr_stop else None,
            "pct_price": _n(stop_view["pct_price"], 3), "pct_roe": _n(stop_view["pct_roe"], 2),
            "usd": _n(stop_view["usd"]), "pct_dep": _n(stop_view["pct_dep"], 3), "r": -1.0,
            "distance": _px(abs(entry - stop)),
        },
        "size": {
            "sz": _px(sz),
            "unit": "base" if inst.kind == "spot" else "contracts",
            "base_qty": _n(inst.base_qty(sz, entry), 8), "base_ccy": inst.inst_id.split("-")[0],
            "notional_usd": _n(notional), "margin_usd": _n(margin),
            "leverage": _px(lever), "margin_mode": req.mgn_mode if inst.kind != "spot" else "cash",
        },
        "risk": {
            "usd": _n(risk_usd), "pct_equity": _n(risk_pct, 3),
            "budget_usd": _n(budget_usd), "budget_pct": _n(budget_pct, 3),
            "price_loss_usd": _n(price_loss), "fees_usd": _n(fees_at_stop),
        },
        "preset": req.preset,
        "targets": targets,
        "flags": flags,
        "rr": rr,
        "breakeven": breakeven,
        "fees": {
            "maker_rate": _px(mkt.maker), "taker_rate": _px(mkt.taker),
            "entry_rate": _px(fee_in), "exit_rate": _px(fee_out),
            "entry_usd": _n(notional * fee_in),
            "exit_at_stop_usd": _n(notional * k_stop * fee_out),
            "all_targets_usd": _n(gross_profit - net_profit) if targets else None,
        },
        "liquidation": liquidation,
        "atr": {
            "daily": _px(round(mkt.atr_daily, 6)) if mkt.atr_daily else None,
            "stop_bar": mkt.atr_stop_bar,
            "stop": _px(round(mkt.atr_stop, 6)) if mkt.atr_stop else None,
        },
    }
    if reverse:
        result["reverse"] = {
            "target_profit_usd": _n(target_profit),
            "profit_net_usd": _n(net_profit),
            "alternatives": alternatives,
        }
    if not blocked:
        result["order"] = {
            "instId": inst.inst_id,
            "side": "buy" if side == "long" else "sell",
            "ordType": entry_type,
            "px": None if entry_type == "market" else _s(entry),
            "sz": _s(sz),
            "tdMode": "cash" if inst.kind == "spot" else req.mgn_mode,
            "lever": None if inst.kind == "spot" else _s(lever),
            "slTriggerPx": _s(stop),
            "slTriggerPxType": "mark" if inst.kind != "spot" else "last",
            "takeProfits": tp_orders,
            "trailing": trail_orders,
        }
    return result


def _reachability(
    view: dict[str, Decimal | None], price: Decimal, entry: Decimal, d: int,
    ctx: TradeContext, mkt: Market, inst: Instrument,
    atr_mult: Decimal | None = ATR_MULT_WARN,
) -> dict[str, Any] | None:
    reasons: list[str] = []
    r = view["r"]
    if r is not None and r > RR_WARN:
        reasons.append(f"needs R:R {r:.1f} (above {RR_WARN})")
    atr = mkt.atr_daily
    if atr and atr_mult and abs(price - entry) > atr_mult * atr:
        reasons.append(
            f"is {abs(price - entry) / atr:.1f}x ATR({ATR_PERIOD}, 1D) away "
            f"(above {atr_mult}x)"
        )
    if not reasons:
        return None
    options: list[dict[str, Any]] = []

    def add(label: str, px: Decimal) -> None:
        px = round_to_step(px, inst.tick_sz)
        if px <= 0 or d * (px - entry) <= 0 or d * (price - px) <= 0:
            return  # keep only levels between entry and the requested target
        v = describe(px, ctx)
        options.append({"label": label, "price": _px(px), "pct_price": _n(v["pct_price"], 3),
                        "pct_roe": _n(v["pct_roe"], 2), "r": _n(v["r"], 2)})

    if atr:
        add(f"{ATR_MULT_WARN}x ATR(1D)", entry + d * (atr_mult or ATR_MULT_WARN) * atr)
        add("1x ATR(1D)", entry + d * atr)
    if ctx.stop is not None:
        dist = abs(entry - ctx.stop)
        add("3R", entry + d * 3 * dist)
        add("2R", entry + d * 2 * dist)
    options.sort(key=lambda o: abs(o["price"] - float(entry)), reverse=True)
    return {
        "code": "target_hard_to_reach",
        "message": f"Target {price} " + " and ".join(reasons) + ".",
        "alternatives": options,
    }


def _reverse_alternatives(
    inst: Instrument, d: int, entry: Decimal, stop: Decimal, stop_move: Decimal,
    fee_in: Decimal, fee_out: Decimal, budget_usd: Decimal, loss_per_notional: Decimal,
    gain_per_notional: Decimal, target_profit: Decimal, notional: Decimal, ctx: TradeContext,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    linear = inst.kind != "inverse"

    # (a) keep stop and targets, cut the size to the risk limit
    sz_a = round_to_step(
        inst.sz_for_notional(budget_usd / loss_per_notional, entry), inst.lot_sz, "down"
    )
    if sz_a >= inst.min_sz:
        n_a = inst.notional(sz_a, entry)
        out.append({
            "option": "size_at_risk_limit",
            "description": "Keep the stop and targets, take the size the risk limit allows.",
            "sz": _px(sz_a), "risk_usd": _n(n_a * loss_per_notional),
            "profit_net_usd": _n(n_a * gain_per_notional),
        })
        # (b) same size as (a), move a single target far enough for the wanted profit
        need = target_profit / n_a + fee_in + fee_out
        move = need / (1 - d * fee_out) if linear else need
        px_b = round_to_step(entry * (1 + d * move), inst.tick_sz, "up" if d > 0 else "down")
        if px_b > 0:
            out.append({
                "option": "further_target",
                "description": "Risk-limit size, one take-profit far enough for the wanted profit.",
                "sz": _px(sz_a), "tp_price": _px(px_b),
                "pct_price": _n(move * 100, 3), "r": _n(move / stop_move, 2),
            })

    # (c) keep size and targets, tighten the stop until the risk fits the limit
    room = budget_usd / notional - fee_in - fee_out
    move_c = room / (1 - d * fee_out) if linear else room
    if move_c > 0:
        px_c = round_to_step(entry * (1 - d * move_c), inst.tick_sz, "up" if d > 0 else "down")
        if d * (entry - px_c) > 0:
            out.append({
                "option": "tighter_stop",
                "description": "Keep size and targets, move the stop closer so risk fits the limit.",
                "stop_price": _px(px_c), "pct_price": _n(-move_c * 100, 3),
            })
    return out


def account_equity(
    balance: dict[str, Any], acct_lv: str, ccy: str, usd_value: bool = False
) -> tuple[Decimal, str]:
    """Deposit used for risk maths.

    Multi-currency / portfolio margin (acctLv 3, 4): total account equity in USD.
    Spot / futures mode (acctLv 1, 2): only the settlement currency backs a position.
    """
    if acct_lv in ("3", "4"):
        return D(balance["totalEq"]), "totalEq (multi-currency margin)"
    detail = next((x for x in balance.get("details", []) if x.get("ccy") == ccy), None)
    if detail is None:
        raise SizeError(f"No {ccy} balance in the trading account")
    key = "eqUsd" if usd_value else "eq"
    return D(detail[key]), f"{ccy} balance ({key})"


# ── CLI ──────────────────────────────────────────────────────────────────────
def gather_market(
    client: OkxClient, inst_id: str, side: str, mgn_mode: str, stop_text: str,
    atr_bar: str, equity_override: str | None, leverage_override: Decimal | None,
) -> Market:
    inst_row = client.instrument(inst_id)
    inst = Instrument.from_api(inst_row)
    tick = client.ticker(inst_id)
    maker, taker = fee_rates(client.fees(inst.inst_type), inst_row)
    cfg = client.account_config()
    acct_lv = str(cfg.get("acctLv", ""))

    if equity_override:
        equity, basis = D(equity_override.strip().lstrip("$")), "override"
    else:
        equity, basis = account_equity(client.balance(), acct_lv, inst.settle_ccy,
                                       usd_value=inst.kind == "inverse")

    lever = leverage_override
    if lever is None and inst.kind != "spot":
        lever = client.leverage(inst_id, mgn_mode, pos_side=side)

    atr_daily = wilder_atr(client.candles(inst_id, "1Dutc", CANDLE_LIMIT))
    # ATR of the entry timeframe: default stop, stop buffer and the "stop inside noise" check.
    needs_atr = not stop_text.strip() or parse_spec(stop_text).kind == "atr"
    try:
        atr_stop = atr_daily if atr_bar == "1Dutc" else wilder_atr(
            client.candles(inst_id, atr_bar, CANDLE_LIMIT)
        )
    except OkxError:
        if needs_atr:
            raise
        atr_stop = None
    return Market(
        instrument=inst, bid=D(tick["bidPx"]), ask=D(tick["askPx"]), last=D(tick["last"]),
        maker=maker, taker=taker, equity=equity, equity_basis=basis, leverage=lever or ONE,
        atr_stop=atr_stop, atr_stop_bar=atr_bar if atr_stop else None, atr_daily=atr_daily,
        acct_lv=acct_lv, pos_mode=cfg.get("posMode"),
    )


def add_trade_arguments(p: argparse.ArgumentParser) -> None:
    """Preset and rule flags shared by size.py and execute.py."""
    p.add_argument("--preset", help="intraday | swing | runner | none (default: config default_preset)")
    p.add_argument("--be-after", help="Move the stop to break-even after: tp1 | 2R | off")
    p.add_argument("--force-rr", action="store_true",
                   help="Allow a trade whose R:R to the last take-profit is below the minimum")
    p.add_argument("--levels", help="Strong levels ahead, comma separated prices, e.g. 63.5,66")
    p.add_argument("--stop-buffer-atr",
                   help="Structure stop: push the --stop price level away by k x ATR (0.1-0.2)")
    p.add_argument("--config", help="Path to config.toml")
    p.add_argument("--live", action="store_true", help="Use the live account. Works only with [live] enabled = true in config.toml")


def build_request(
    args: argparse.Namespace, cfg: dict[str, Any], *, side: str, entry: str,
    entry_type: str | None, leverage: Decimal | None, mmr: Decimal | None = None,
) -> Request:
    """Merge the preset, the config limits and the command-line overrides into a Request."""
    preset = resolve_preset(cfg, args.preset, risk=args.risk, tp=args.tp, be_after=args.be_after)
    risk_cfg, stop_cfg = cfg["risk"], cfg["stop"]
    levels = tuple(D(x) for x in (args.levels or "").replace(";", ",").split(",") if x.strip())
    atr_cap = D(preset["max_target_atr_daily"])
    return Request(
        side=side, entry=entry, stop=args.stop or "", tp=preset["tp"], risk=preset["risk"],
        target_profit=args.target_profit, leverage=leverage, mgn_mode=args.mgn_mode,
        entry_type=entry_type, default_risk_pct=D(preset["risk_pct"]),
        max_risk_pct=D(risk_cfg["max_risk_per_trade_pct"]), mmr=mmr,
        preset=preset["name"], be_after=preset["be_after"],
        be_after_explicit=preset["be_after_explicit"],
        min_rr_block=D(risk_cfg["min_rr_block"]), force_rr=args.force_rr,
        min_rr_warn=D(preset["min_rr_warn"]) or None,
        max_target_atr_daily=atr_cap if atr_cap > 0 else None,
        levels=levels,
        stop_buffer_atr=D(args.stop_buffer_atr) if args.stop_buffer_atr else ZERO,
        default_stop_atr=D(stop_cfg["default_atr_mult"]),
        min_stop_atr=D(stop_cfg["min_atr_mult_warn"]),
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Risk-first position sizer (prints JSON).")
    p.add_argument("--inst", required=True, help="Instrument, e.g. SOL-USDT-SWAP")
    p.add_argument("--side", required=True, help="long | short")
    p.add_argument("--entry", default="market", help="'market' or a limit price")
    p.add_argument("--entry-type", choices=["market", "limit", "post_only"])
    p.add_argument("--stop", help="62.5 | -2%% | -20%%roe | atr1.5 (default: 1.5 x ATR of --atr-bar)")
    p.add_argument("--tp", help='e.g. "25%%@2R, 25%%@4R, 50%%@trail2.5atr" (default: preset)')
    p.add_argument("--risk", help="1%% (of equity) or $100 (default: preset)")
    p.add_argument("--target-profit", help="Reverse mode: wanted net profit, e.g. $200")
    p.add_argument("--leverage", help="Planned leverage; default: current exchange setting")
    p.add_argument("--mgn-mode", choices=["cross", "isolated"], default="cross")
    p.add_argument("--atr-bar", help="Entry timeframe for ATR stops (default: config, 4H)")
    p.add_argument("--equity", help="Override account equity in USD")
    p.add_argument("--mmr", help="Maintenance margin ratio for the liquidation estimate")
    p.add_argument("--profile", help="okx CLI profile name (default: config)")
    add_trade_arguments(p)
    return p


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(
        join_signed_values(raw, ["--stop", "--tp", "--risk", "--target-profit", "--entry"])
    )
    try:
        side = normalize_side(args.side)
        inst_type_of(args.inst)
        lever = D(args.leverage.lower().rstrip("x")) if args.leverage else None
        cfg = load_config(args.config)
        client = OkxClient(**select_environment(cfg, args.live, args.profile))
        mkt = gather_market(
            client, args.inst.upper(), side, args.mgn_mode, args.stop or "",
            args.atr_bar or cfg["sizing"]["atr_stop_bar"], args.equity, lever,
        )
        req = build_request(args, cfg, side=side, entry=args.entry, entry_type=args.entry_type,
                            leverage=lever, mmr=D(args.mmr) if args.mmr else None)
        result = {**environment_fields(args.live), **compute_plan(req, mkt)}
        code = 2 if result["blocked"] else 0
    except (SizeError, TargetError, OkxError, ConfigError) as exc:
        result, code = {"ok": False, "blocked": False, "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
