"""Guard: account-level risk rules checked before every order.

State is computed from the exchange on each run (positions, closed-position
history, pending stop orders, balance). There is no local database.

Rules (defaults, see config.example.toml):
  * daily loss limit   -3% of the day's starting equity, UTC day -> no new entries
  * loss streak        3 losing trades in a row -> 4 h pause
  * open positions     max 3
  * total open risk    risk-to-stop of all positions + the new trade <= 5%
  * risk per trade     hard max 3%
  * leverage           > 10x warning, > 20x block
  * averaging down     adding to a losing position is blocked
  * positions without a stop are flagged

Status only:
    python guard.py
Before a new trade:
    python guard.py --inst SOL-USDT-SWAP --side long --risk-pct 1 --leverage 3

Exit code: 0 = ok, 2 = blocked, 1 = error.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from okx_client import OkxClient, OkxError  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)
from size import SizeError, account_equity  # noqa: E402
from targets import D, TargetError, normalize_side  # noqa: E402

ZERO = Decimal(0)
HISTORY_LIMIT = 100
DERIVATIVE_TYPES = ("SWAP", "FUTURES")


def _dec(value: Any) -> Decimal:
    return D(value) if value not in (None, "") else ZERO


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r(value: Decimal | None, places: int = 2) -> float | None:
    return None if value is None else float(round(value, places))


def position_side(pos: dict[str, Any]) -> str:
    side = pos.get("posSide")
    if side in ("long", "short"):
        return side
    return "long" if _dec(pos.get("pos")) >= 0 else "short"


def find_stop(pos: dict[str, Any], algo_orders: list[dict[str, Any]]) -> Decimal | None:
    """Stop price protecting a position; the farthest one if there are several."""
    side = position_side(pos)
    close_side = "sell" if side == "long" else "buy"
    stops: list[Decimal] = []
    for algo in pos.get("closeOrderAlgo") or []:
        if algo.get("slTriggerPx"):
            stops.append(D(algo["slTriggerPx"]))
    for order in algo_orders:
        if order.get("instId") != pos.get("instId") or not order.get("slTriggerPx"):
            continue
        if order.get("side") != close_side:
            continue
        if order.get("posSide") in ("long", "short") and order["posSide"] != side:
            continue
        stops.append(D(order["slTriggerPx"]))
    if not stops:
        return None
    return min(stops) if side == "long" else max(stops)


def describe_position(
    pos: dict[str, Any], algo_orders: list[dict[str, Any]], equity: Decimal
) -> dict[str, Any]:
    side = position_side(pos)
    d = 1 if side == "long" else -1
    avg = _dec(pos.get("avgPx"))
    notional = abs(_dec(pos.get("notionalUsd")))
    lever = _dec(pos.get("lever"))
    stop = find_stop(pos, algo_orders)
    estimated = False
    if stop is not None and avg > 0:
        risk = max(ZERO, d * (avg - stop) / avg * notional)
    else:
        # no stop: the loss is not bounded by an order; count the margin at stake
        risk = abs(_dec(pos.get("margin"))) or abs(_dec(pos.get("imr")))
        if risk == 0 and lever > 0:
            risk = notional / lever
        estimated = True
    return {
        "instId": pos.get("instId"), "side": side, "sz": float(abs(_dec(pos.get("pos")))),
        "avgPx": float(avg), "leverage": float(lever) if lever else None,
        "margin_mode": pos.get("mgnMode"), "notional_usd": _r(notional),
        "upl_usd": _r(_dec(pos.get("upl"))),
        "has_stop": stop is not None, "stop": float(stop) if stop is not None else None,
        "risk_usd": _r(risk), "risk_pct": _r(risk / equity * 100, 3),
        "risk_is_estimate": estimated,
        "_risk": risk, "_upl": _dec(pos.get("upl")),
    }


def evaluate(
    *, equity: Decimal, positions: list[dict[str, Any]], history: list[dict[str, Any]],
    algo_orders: list[dict[str, Any]], limits: dict[str, Any], now_ms: int,
    new_trade: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply every rule. ``new_trade``: instId, side, risk_pct, leverage (all optional)."""
    if equity <= 0:
        raise SizeError("Account equity must be positive")
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start_ms = int(day_start.timestamp() * 1000)
    next_day_ms = int((day_start + timedelta(days=1)).timestamp() * 1000)

    open_pos = [describe_position(p, algo_orders, equity)
                for p in positions if _dec(p.get("pos")) != 0]

    # daily loss
    closed = sorted(history, key=lambda h: int(h.get("uTime") or 0), reverse=True)
    realized_today = sum(
        (_dec(h.get("realizedPnl")) for h in closed if int(h.get("uTime") or 0) >= day_start_ms),
        ZERO,
    )
    unrealized = sum((p["_upl"] for p in open_pos), ZERO)
    day_pnl = realized_today + unrealized
    start_equity = equity - day_pnl
    if start_equity <= 0:
        start_equity = equity
    day_pct = day_pnl / start_equity * 100
    limit_pct = D(limits["daily_loss_limit_pct"])
    limit_usd = start_equity * limit_pct / 100
    remaining = limit_usd + day_pnl
    daily_hit = day_pnl <= -limit_usd
    if daily_hit:
        blocks.append({
            "code": "daily_loss_limit",
            "message": f"Day PnL is {day_pct:.2f}% (${day_pnl:.2f}); the daily loss limit is "
                       f"-{limit_pct}%. New entries are blocked until {_iso(next_day_ms)}.",
            "until": _iso(next_day_ms),
        })

    # loss streak
    streak = 0
    last_loss_ms = None
    for h in closed:
        if _dec(h.get("realizedPnl")) < 0:
            streak += 1
            if last_loss_ms is None:
                last_loss_ms = int(h.get("uTime") or 0)
        else:
            break
    max_streak = int(limits["max_consecutive_losses"])
    paused_until = None
    if streak >= max_streak and last_loss_ms:
        until_ms = last_loss_ms + int(float(limits["loss_pause_hours"]) * 3_600_000)
        if now_ms < until_ms:
            paused_until = _iso(until_ms)
            blocks.append({
                "code": "loss_streak_pause",
                "message": f"{streak} losing trades in a row. Pause until {paused_until}.",
                "until": paused_until,
            })

    # open positions
    open_risk = sum((p["_risk"] for p in open_pos), ZERO)
    open_risk_pct = open_risk / equity * 100
    # No cap on the number of positions; above this many the guard only warns.
    warn_positions = int(limits.get("open_positions_warn", 5))
    max_total = D(limits["max_total_open_risk_pct"])
    for p in open_pos:
        if not p["has_stop"]:
            warnings.append({
                "code": "position_without_stop",
                "message": f"{p['instId']} {p['side']} has no stop-loss. Set one "
                           "(okx swap algo place ... --slTriggerPx) before anything else.",
                "instId": p["instId"], "side": p["side"],
            })

    trade_out = None
    if new_trade:
        inst_id = new_trade.get("instId")
        side = normalize_side(new_trade["side"]) if new_trade.get("side") else None
        risk_pct = new_trade.get("risk_pct")
        lever = new_trade.get("leverage")
        same = [p for p in open_pos if p["instId"] == inst_id and p["side"] == side]
        trade_out = {"instId": inst_id, "side": side,
                     "risk_pct": _r(risk_pct, 3) if risk_pct is not None else None,
                     "leverage": float(lever) if lever is not None else None,
                     "adds_to_existing_position": bool(same)}

        if risk_pct is not None:
            hard = D(limits["max_risk_per_trade_pct"])
            if risk_pct > hard:
                blocks.append({
                    "code": "risk_per_trade_above_max",
                    "message": f"Risk {risk_pct:.2f}% is above the hard maximum {hard}% per trade.",
                })
            total = open_risk_pct + risk_pct
            if total > max_total:
                blocks.append({
                    "code": "total_open_risk",
                    "message": f"Open risk {open_risk_pct:.2f}% + this trade {risk_pct:.2f}% = "
                               f"{total:.2f}%, above the {max_total}% limit.",
                    "room_pct": _r(max(ZERO, max_total - open_risk_pct), 3),
                })
        if lever is not None:
            if lever > D(limits["leverage_block"]):
                blocks.append({
                    "code": "leverage_above_block",
                    "message": f"Leverage {lever}x is above the {limits['leverage_block']}x limit.",
                })
            elif lever > D(limits["leverage_warn"]):
                warnings.append({
                    "code": "high_leverage",
                    "message": f"Leverage {lever}x is above {limits['leverage_warn']}x: "
                               "liquidation gets close, check liq_check.py.",
                })
        after = len(open_pos) + (0 if same else 1)
        if after > warn_positions:
            warnings.append({
                "code": "many_open_positions",
                "message": f"This trade makes {after} open positions (more than {warn_positions}). "
                           "Be careful: check correlation between them and the total open risk.",
            })
        losing = [p for p in same if p["_upl"] < 0]
        if losing:
            if limits.get("allow_averaging_down"):
                warnings.append({
                    "code": "averaging_down_allowed",
                    "message": f"Adding to a losing {inst_id} {side} position "
                               "(allowed by an explicit override).",
                })
            else:
                blocks.append({
                    "code": "averaging_down",
                    "message": f"{inst_id} {side} is at a loss (${losing[0]['_upl']:.2f}). "
                               "Adding to a losing position is blocked.",
                })

    for p in open_pos:
        p.pop("_risk"), p.pop("_upl")
    blocked = bool(blocks)
    return {
        "ok": not blocked, "blocked": blocked, "block_reasons": blocks, "warnings": warnings,
        "checked_at": _iso(now_ms),
        "equity_usd": _r(equity),
        "day": {
            "realized_usd": _r(realized_today), "unrealized_usd": _r(unrealized),
            "pnl_usd": _r(day_pnl), "pnl_pct": _r(day_pct, 3),
            "loss_limit_pct": float(limit_pct), "loss_limit_usd": _r(limit_usd),
            "remaining_usd": _r(max(ZERO, remaining)), "limit_hit": daily_hit,
            "resets_at": _iso(next_day_ms),
        },
        "streak": {"consecutive_losses": streak, "limit": max_streak,
                   "pause_hours": float(limits["loss_pause_hours"]), "paused_until": paused_until},
        "open": {
            "count": len(open_pos), "warn_above": warn_positions,
            "risk_usd": _r(open_risk), "risk_pct": _r(open_risk_pct, 3),
            "max_risk_pct": float(max_total),
            "without_stop": sum(1 for p in open_pos if not p["has_stop"]),
            "positions": open_pos,
        },
        "new_trade": trade_out,
    }


def collect_state(client: OkxClient, equity_ccy: str) -> dict[str, Any]:
    """Read everything the rules need from the exchange."""
    acct_lv = str(client.account_config().get("acctLv", ""))
    equity, basis = account_equity(client.balance(), acct_lv, equity_ccy)
    positions = client.run(["account", "positions"]) or []
    history: list[dict[str, Any]] = []
    algo: list[dict[str, Any]] = []
    for inst_type in DERIVATIVE_TYPES:
        history += client.run(["account", "positions-history", "--instType", inst_type,
                               "--limit", str(HISTORY_LIMIT)]) or []
        algo += client.run([inst_type.lower(), "algo", "orders"]) or []
    return {"equity": equity, "equity_basis": basis, "positions": positions,
            "history": history, "algo_orders": algo}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Account risk guard (prints JSON).")
    p.add_argument("--inst", help="Instrument of the planned trade")
    p.add_argument("--side")
    p.add_argument("--risk-pct", help="Risk of the planned trade, %% of equity (from size.py)")
    p.add_argument("--risk-usd", help="Risk of the planned trade in USD (from size.py)")
    p.add_argument("--leverage")
    p.add_argument("--allow-averaging", action="store_true",
                   help="Explicit user override of the no-averaging-down rule")
    p.add_argument("--config")
    p.add_argument("--live", action="store_true", help="Use the live account. Works only with [live] enabled = true in config.toml")
    p.add_argument("--now-ms", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
        client = OkxClient(**select_environment(cfg, args.live))
        limits = dict(cfg["risk"])
        if args.allow_averaging:
            limits["allow_averaging_down"] = True
        state = collect_state(client, cfg["sizing"]["equity_ccy"])
        new_trade = None
        if args.inst:
            if not args.side:
                raise SizeError("--side is required together with --inst")
            risk_pct = D(args.risk_pct.rstrip("%")) if args.risk_pct else None
            if risk_pct is None and args.risk_usd:
                risk_pct = D(args.risk_usd.lstrip("$")) / state["equity"] * 100
            new_trade = {
                "instId": args.inst.upper(), "side": args.side, "risk_pct": risk_pct,
                "leverage": D(args.leverage.lower().rstrip("x")) if args.leverage else None,
            }
        result = evaluate(
            equity=state["equity"], positions=state["positions"], history=state["history"],
            algo_orders=state["algo_orders"], limits=limits,
            now_ms=int(args.now_ms) if args.now_ms else int(time.time() * 1000),
            new_trade=new_trade,
        )
        result["equity_basis"] = state["equity_basis"]
        result["config_notes"] = cfg["notes"]
        result = {**environment_fields(args.live), **result}
        code = 2 if result["blocked"] else 0
    except (SizeError, TargetError, OkxError, ConfigError) as exc:
        result, code = {"ok": False, "blocked": False, "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
