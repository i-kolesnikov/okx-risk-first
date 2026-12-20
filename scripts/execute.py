"""Executor: Guard -> Sizer -> Liq check -> preview -> (user says yes) -> orders.

Without ``--confirm`` nothing is sent: the script prints a JSON preview with the
exact ``okx`` commands. The agent shows it to the user and re-runs the same
command with ``--confirm`` only after an explicit "yes".

Rules enforced here:
  * no order without a stop-loss: the SL is attached to every entry order
    (slTriggerPx, market execution, mark-price trigger);
  * every order carries the AI Builder Code (``--aiBuilderCode``) from
    config.toml / $OKX_AI_BUILDER_CODE - the user never types it;
  * every order has a ``clOrdId`` starting with ``rf``;
  * a blocked plan (guard, sizing, liquidation) is never sent, with or without
    ``--confirm``.

Entry modes:
  market     one market order
  post_only  one maker limit at the best bid/ask (or --entry price)
  ladder     2-3 maker limits that follow the price; unfilled size is cancelled
             after --timeout, or sent as a market order with --fallback-market

One 100% take-profit rides on the entry order. Several take-profits are placed
as separate reduce-only trigger orders once the entry is filled.

    python execute.py --inst SOL-USDT-SWAP --side long --stop -2% \
        --tp "50%@+5%, 50%@2R" --risk 1%            # preview
    python execute.py ... --confirm                 # send
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import guard as guard_mod  # noqa: E402
from liq_check import check_liquidation, fetch_tiers  # noqa: E402
from okx_client import OkxClient, OkxError  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)
from size import (  # noqa: E402
    Instrument, SizeError, add_trade_arguments, build_request, compute_plan, gather_market,
)
from targets import (  # noqa: E402
    D, TargetError, join_signed_values, normalize_side, round_to_step,
)

CL_PREFIX = "rf"
ZERO = Decimal(0)
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


class ExecutionError(RuntimeError):
    pass


def _s(value: Decimal) -> str:
    return format(value.normalize(), "f")


def new_run_id(now_ms: int | None = None) -> str:
    """Short id shared by all orders of one execution: rf + base36 millis."""
    n = int(time.time() * 1000) if now_ms is None else now_ms
    digits = ""
    while n:
        n, rem = divmod(n, 36)
        digits = _B36[rem] + digits
    return CL_PREFIX + (digits or "0")


def split_sizes(total: Decimal, shares: list[Decimal], lot: Decimal) -> list[Decimal]:
    """Split ``total`` by shares, floored to the lot; a full split gives the rest to the last."""
    sizes: list[Decimal] = []
    used = ZERO
    full = abs(sum(shares, ZERO) - 1) < Decimal("1e-9")
    for i, share in enumerate(shares):
        if full and i == len(shares) - 1:
            part = total - used
        else:
            part = round_to_step(total * share, lot, "down")
        sizes.append(part)
        used += part
    return sizes


# ── command builders ─────────────────────────────────────────────────────────
def _module(inst: Instrument) -> str:
    return {"SPOT": "spot", "SWAP": "swap", "FUTURES": "futures"}[inst.inst_type]


def entry_command(
    inst: Instrument, side: str, sz: Decimal, ord_type: str, px: Decimal | None, stop: Decimal,
    td_mode: str, hedge: bool, cl_id: str, code: str, tp: Decimal | None = None,
) -> list[str]:
    trigger = "last" if inst.kind == "spot" else "mark"
    cmd = [_module(inst), "place", "--instId", inst.inst_id,
           "--side", "buy" if side == "long" else "sell",
           "--ordType", ord_type, "--sz", _s(sz), "--tdMode", td_mode]
    if inst.kind == "spot":
        cmd += ["--tgtCcy", "base_ccy"]
    elif hedge:
        cmd += ["--posSide", side]
    if px is not None:
        cmd += ["--px", _s(px)]
    cmd += ["--clOrdId", cl_id,
            "--slTriggerPx", _s(stop), "--slOrdPx=-1", "--slTriggerPxType", trigger]
    if tp is not None:
        cmd += ["--tpTriggerPx", _s(tp), "--tpOrdPx=-1", "--tpTriggerPxType", trigger]
    cmd += ["--aiBuilderCode", code]
    return cmd


def take_profit_command(
    inst: Instrument, side: str, sz: Decimal, price: Decimal, td_mode: str, hedge: bool,
    cl_id: str, code: str,
) -> list[str]:
    trigger = "last" if inst.kind == "spot" else "mark"
    cmd = [_module(inst), "algo", "place", "--instId", inst.inst_id,
           "--side", "sell" if side == "long" else "buy", "--sz", _s(sz),
           "--ordType", "conditional",
           "--tpTriggerPx", _s(price), "--tpOrdPx=-1", "--tpTriggerPxType", trigger,
           "--tdMode", td_mode]
    if inst.kind != "spot":
        cmd += ["--posSide", side] if hedge else ["--reduceOnly"]
    cmd += ["--clOrdId", cl_id, "--aiBuilderCode", code]
    return cmd


def trailing_command(
    inst: Instrument, side: str, sz: Decimal, spread: Decimal, td_mode: str, hedge: bool,
    cl_id: str, code: str,
) -> list[str]:
    """Trailing stop through the CLI (``algo place --ordType move_order_stop``).

    The CLI, unlike the MCP tool, carries the Builder Code; ``algo place`` also takes a
    client id, which the older ``algo trail`` shortcut does not.
    """
    cmd = [_module(inst), "algo", "place", "--instId", inst.inst_id,
           "--side", "sell" if side == "long" else "buy", "--sz", _s(sz),
           "--ordType", "move_order_stop", "--callbackSpread", _s(spread), "--tdMode", td_mode]
    cmd += ["--posSide", side] if hedge else ["--reduceOnly"]
    cmd += ["--clOrdId", cl_id, "--aiBuilderCode", code]
    return cmd


def leverage_command(inst: Instrument, lever: Decimal, mgn_mode: str, side: str, hedge: bool) -> list[str]:
    cmd = [_module(inst), "leverage", "--instId", inst.inst_id, "--lever", _s(lever),
           "--mgnMode", mgn_mode]
    if hedge and mgn_mode == "isolated":
        cmd += ["--posSide", side]
    return cmd


def display(client: OkxClient, cmd: list[str]) -> str:
    return " ".join(client.command_line(cmd))


# ── preview ──────────────────────────────────────────────────────────────────
def build_preview(args: argparse.Namespace, cfg: dict[str, Any], client: OkxClient,
                  now_ms: int | None = None) -> dict[str, Any]:
    side = normalize_side(args.side)
    inst_id = args.inst.upper()
    mode = args.mode
    code = cfg["builder_code"]
    lever_req = D(args.leverage.lower().rstrip("x")) if args.leverage else None
    atr_bar = args.atr_bar or cfg["sizing"]["atr_stop_bar"]

    mkt = gather_market(client, inst_id, side, args.mgn_mode, args.stop or "", atr_bar,
                        args.equity, lever_req)
    inst = mkt.instrument
    hedge = mkt.pos_mode == "long_short_mode" and inst.kind != "spot"
    td_mode = "cash" if inst.kind == "spot" else args.mgn_mode

    # entry price(s)
    steps = 1
    step_px = inst.tick_sz * args.ladder_step_ticks
    if mode == "market":
        if args.entry and args.entry.lower() not in ("market", "mkt"):
            raise SizeError("--mode market cannot be combined with an entry price")
        entry_arg, entry_type = "market", None
    else:
        if args.entry and args.entry.lower() not in ("market", "mkt"):
            top = round_to_step(D(args.entry), inst.tick_sz)
        else:
            top = mkt.bid if side == "long" else mkt.ask
        entry_arg, entry_type = _s(top), "post_only"
        if mode == "ladder":
            steps = args.ladder_steps
            if steps not in (2, 3):
                raise SizeError("--ladder-steps must be 2 or 3")

    risk_cfg = cfg["risk"]
    req = build_request(args, cfg, side=side, entry=entry_arg, entry_type=entry_type,
                        leverage=lever_req)
    plan = compute_plan(req, mkt)
    blocks = [dict(b, source="sizer") for b in plan["block_reasons"]]
    warnings = [dict(w, source="sizer") for w in plan["warnings"]]

    if not code:
        blocks.append({
            "code": "builder_code_missing", "source": "executor",
            "message": "No AI Builder Code: set builder_code in config.toml or "
                       "OKX_AI_BUILDER_CODE. Orders are not sent without it.",
        })

    # guard
    limits = dict(risk_cfg)
    if args.allow_averaging:
        limits["allow_averaging_down"] = True
    state = guard_mod.collect_state(client, cfg["sizing"]["equity_ccy"])
    risk_pct = D(plan["risk"]["pct_equity"]) if plan.get("risk", {}).get("pct_equity") is not None \
        else D(plan["risk"]["budget_pct"])
    lever = D(plan["size"]["leverage"]) if "size" in plan else (lever_req or mkt.leverage)
    guard_res = guard_mod.evaluate(
        equity=state["equity"], positions=state["positions"], history=state["history"],
        algo_orders=state["algo_orders"], limits=limits,
        now_ms=now_ms if now_ms is not None else int(time.time() * 1000),
        new_trade={"instId": inst_id, "side": side, "risk_pct": risk_pct,
                   "leverage": None if inst.kind == "spot" else lever},
    )
    blocks += [dict(b, source="guard") for b in guard_res["block_reasons"]]
    warnings += [dict(w, source="guard") for w in guard_res["warnings"]]

    # liquidation
    liq_res = None
    if "order" in plan and inst.kind != "spot":
        family = inst.inst_id.rsplit("-", 1)[0] if inst.inst_type == "SWAP" else \
            "-".join(inst.inst_id.split("-")[:2])
        tiers, source = fetch_tiers(inst.inst_type, args.mgn_mode, family)
        liq_res = check_liquidation(
            inst, side, D(plan["entry"]["price"]), D(plan["stop"]["price"]),
            D(plan["size"]["sz"]), lever, args.mgn_mode, mkt.equity, mkt.taker, tiers, source,
            min_ratio=D(cfg["liquidation"]["min_liq_to_stop_ratio"]),
            buffer_pct=D(cfg["liquidation"]["safety_buffer_pct"]),
        )
        blocks += [dict(b, source="liq_check") for b in liq_res["block_reasons"]]
        warnings += [dict(w, source="liq_check") for w in liq_res["warnings"]]
    # sizer's rough liquidation warning is superseded by liq_check
    warnings = [w for w in warnings if w["code"] != "liquidation_before_stop"]

    blocked = bool(blocks)
    live = bool(getattr(client, "live", False))
    preview: dict[str, Any] = {
        **environment_fields(live),
        "ok": not blocked, "blocked": blocked, "block_reasons": blocks, "warnings": warnings,
        "stage": "preview", "confirm_required": True, "sent": False,
        "mode": mode, "profile": client.profile or "default", "demo": not live,
        "builder_code": code or None,
        "plan": plan,
        "guard": {k: guard_res[k] for k in ("day", "streak", "open")},
        "liquidation": liq_res["liquidation"] if liq_res else None,
        "liquidation_tier": liq_res["tier"] if liq_res else None,
    }
    if blocked or "order" not in plan:
        preview["commands"] = []
        preview["next"] = "Blocked: do not send. Explain the reasons and the alternatives to the user."
        return preview

    order = plan["order"]
    sz, stop = D(order["sz"]), D(order["slTriggerPx"])
    run_id = new_run_id(now_ms)
    tps = [(D(t["sz"]), D(t["tpTriggerPx"])) for t in order["takeProfits"]]
    trails = [(D(t["sz"]), D(t["callbackSpread"])) for t in order.get("trailing", [])]
    # exits in plan order: ("tp", price) or ("trail", callback spread)
    exits = [("trail", D(str(t["callback_spread"]))) if t["type"] == "trailing"
             else ("tp", D(str(t["price"]))) for t in plan["targets"]]
    shares = [D(t["share_pct"]) / 100 for t in plan["targets"]]
    single_tp = tps[0][1] if len(tps) == 1 and not trails and tps[0][0] == sz else None
    commands: list[dict[str, Any]] = []

    def add(purpose: str, cmd: list[str], **extra: Any) -> None:
        commands.append({"step": len(commands) + 1, "purpose": purpose, "argv": cmd,
                         "command": display(client, cmd), **extra})

    current_lever = None
    if inst.kind != "spot" and lever_req is not None:
        current_lever = client.leverage(inst_id, args.mgn_mode, pos_side=side)
    if current_lever is not None and lever_req != current_lever:
        add("set_leverage", leverage_command(inst, lever_req, args.mgn_mode, side, hedge))

    if mode == "ladder":
        d = 1 if side == "long" else -1
        top = D(order["px"])
        parts = split_sizes(sz, [Decimal(1) / steps] * steps, inst.lot_sz)
        for i, part in enumerate(parts):
            if part < inst.min_sz:
                raise SizeError(f"Ladder step {i + 1} is below minSz; use fewer steps or post_only")
            px = top - d * step_px * i
            add("entry", entry_command(inst, side, part, "post_only", px, stop, td_mode, hedge,
                                       f"{run_id}e{i + 1}", code, single_tp),
                clOrdId=f"{run_id}e{i + 1}", sz=_s(part), ladder_index=i)
    else:
        px = None if mode == "market" else D(order["px"])
        add("entry", entry_command(inst, side, sz, order["ordType"], px, stop, td_mode, hedge,
                                   f"{run_id}e1", code, single_tp),
            clOrdId=f"{run_id}e1", sz=_s(sz))

    if single_tp is None:
        for i, t in enumerate(plan["targets"]):
            part = D(str(t["sz"]))
            if t["type"] == "trailing":
                add("trailing_stop",
                    trailing_command(inst, side, part, D(str(t["callback_spread"])), td_mode,
                                     hedge, f"{run_id}t{i + 1}", code),
                    clOrdId=f"{run_id}t{i + 1}", sz=_s(part), after="entry_filled",
                    target=t["index"])
            else:
                add("take_profit",
                    take_profit_command(inst, side, part, D(str(t["price"])), td_mode, hedge,
                                        f"{run_id}t{i + 1}", code),
                    clOrdId=f"{run_id}t{i + 1}", sz=_s(part), after="entry_filled",
                    target=t["index"])

    follow_up = []
    be = plan.get("breakeven")
    if be:
        follow_up.append(
            f"Break-even ({be['after']}): when the mark price reaches {be['trigger_price']}, "
            f"move the stop to {be['new_stop']}. Find the stop with "
            f"'okx {_module(inst)} algo orders --instId {inst.inst_id}' and amend it with "
            f"'okx {_module(inst)} algo amend --instId {inst.inst_id} --algoId <id> "
            f"--newSlTriggerPx {be['new_stop']}'. Ask the user before amending."
        )
    if trails:
        follow_up.append(
            "Trailing tranche: if the trailing order is rejected, that part stays protected by "
            "the stop-loss; trail it by hand by amending the stop with the same algo amend command."
        )
    preview.update({
        "run_id": run_id,
        "commands": commands,
        "ladder": {"steps": steps, "step_price": float(step_px), "timeout_s": args.timeout,
                   "fallback_market": args.fallback_market,
                   "max_chase_pct": args.max_chase_pct} if mode == "ladder" else None,
        "exec": {"inst": inst_id, "side": side, "td_mode": td_mode, "hedge": hedge,
                 "sz": _s(sz), "stop": _s(stop), "lot": _s(inst.lot_sz), "tick": _s(inst.tick_sz),
                 "shares": [_s(x) for x in shares],
                 "exits": [[kind, _s(val)] for kind, val in exits],
                 "single_tp": _s(single_tp) if single_tp is not None else None},
        "follow_up": follow_up,
        "next": ("LIVE ACCOUNT, REAL MONEY. Show this preview with the banner first and say "
                 "plainly that it is the live account. Send only after an explicit yes for this "
                 "live order, by re-running the same command (with --live) plus --confirm."
                 if live else
                 "Show this preview to the user. Send only after an explicit yes, by re-running "
                 "the same command with --confirm."),
    })
    return preview


# ── sending ──────────────────────────────────────────────────────────────────
def _first(rows: Any) -> dict[str, Any]:
    if isinstance(rows, list) and rows:
        return rows[0]
    if isinstance(rows, dict):
        return rows
    return {}


def _send(client: OkxClient, cmd: list[str]) -> dict[str, Any]:
    row = _first(client.run(cmd, allow_write=True))
    if str(row.get("sCode", "0")) not in ("0", ""):
        raise ExecutionError(f"{row.get('sMsg') or 'order rejected'} (sCode {row.get('sCode')})")
    return row


def _order_state(client: OkxClient, inst: Instrument, cl_id: str) -> dict[str, Any]:
    return _first(client.run([_module(inst), "get", "--instId", inst.inst_id, "--clOrdId", cl_id]))


def send(preview: dict[str, Any], inst: Instrument, client: OkxClient, *,
         timeout: float, poll: float, fallback_market: bool, max_chase_pct: Decimal,
         sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    if preview["blocked"] or not preview.get("commands"):
        raise ExecutionError("Refusing to send a blocked or empty plan")
    ex = preview["exec"]
    code = preview["builder_code"]
    side, hedge, td_mode = ex["side"], ex["hedge"], ex["td_mode"]
    d = 1 if side == "long" else -1
    stop, planned = D(ex["stop"]), D(ex["sz"])
    lot, tick = D(ex["lot"]), D(ex["tick"])
    module = _module(inst)
    steps_done: list[dict[str, Any]] = []
    report: dict[str, Any] = {"stage": "sent", "sent": True, "run_id": preview["run_id"],
                              "steps": steps_done, "errors": []}

    def log(cmd_info: dict[str, Any], result: dict[str, Any]) -> None:
        steps_done.append({"step": cmd_info.get("step"), "purpose": cmd_info["purpose"],
                           "command": cmd_info.get("command"), "result": result})

    entries = [c for c in preview["commands"] if c["purpose"] == "entry"]
    try:
        for c in preview["commands"]:
            if c["purpose"] == "set_leverage":
                log(c, _first(client.run(c["argv"], allow_write=True)))
        for c in entries:
            log(c, _send(client, c["argv"]))
    except (OkxError, ExecutionError) as exc:
        report["errors"].append(f"Entry failed: {exc}")
        report["ok"] = False
        # a rejected entry sent nothing (a leverage change, if any, is still listed in steps)
        report["sent"] = any(s.get("purpose") == "entry" for s in steps_done)
        _cancel_live(client, inst, entries, steps_done, report)
        return report

    # wait for fills
    mode = preview["mode"]
    states: dict[str, dict[str, Any]] = {}

    def refresh() -> Decimal:
        filled = ZERO
        for c in entries:
            st = _order_state(client, inst, c["clOrdId"])
            states[c["clOrdId"]] = st
            filled += D(st.get("accFillSz") or "0")
        return filled

    filled = refresh()
    if mode != "market":
        deadline = clock() + timeout
        first = entries[0]["argv"]
        top0 = D(first[first.index("--px") + 1])
        chase_limit = top0 * (1 + d * max_chase_pct / 100)
        step_px = D(str(preview["ladder"]["step_price"])) if preview.get("ladder") else ZERO
        while filled < planned and clock() < deadline:
            sleep(poll)
            if mode == "ladder":
                tk = client.ticker(inst.inst_id)
                best = D(tk["bidPx"]) if side == "long" else D(tk["askPx"])
                for c in entries:
                    st = states.get(c["clOrdId"], {})
                    if st.get("state") not in ("live", "partially_filled"):
                        continue
                    want = best - d * step_px * c["ladder_index"]
                    if d * (want - chase_limit) > 0:
                        want = round_to_step(chase_limit - d * step_px * c["ladder_index"], tick)
                    cur = D(st.get("px") or "0")
                    if d * (want - cur) > 0 and st.get("ordId"):   # only follow the price away
                        try:
                            res = _first(client.run(
                                [module, "amend", "--instId", inst.inst_id, "--ordId",
                                 st["ordId"], "--newPx", _s(want)], allow_write=True))
                            steps_done.append({"purpose": "reprice", "clOrdId": c["clOrdId"],
                                               "newPx": _s(want), "result": res})
                        except OkxError as exc:
                            report["errors"].append(f"Reprice failed: {exc}")
            filled = refresh()
        if filled < planned:
            _cancel_live(client, inst, entries, steps_done, report, states)
            filled = refresh()
            rest = round_to_step(planned - filled, lot, "down")
            if fallback_market and rest > 0:
                cl_id = f"{preview['run_id']}m1"
                single = D(ex["single_tp"]) if ex["single_tp"] else None
                cmd = entry_command(inst, side, rest, "market", None, stop, td_mode, hedge,
                                    cl_id, code, single)
                info = {"purpose": "entry", "clOrdId": cl_id, "command": display(client, cmd),
                        "argv": cmd, "sz": _s(rest)}
                try:
                    log(info, _send(client, cmd))
                    entries.append(info)
                    filled = refresh()
                except (OkxError, ExecutionError) as exc:
                    report["errors"].append(f"Market fallback failed: {exc}")

    # take-profits for the filled size
    tp_cmds = [c for c in preview["commands"] if c["purpose"] in ("take_profit", "trailing_stop")]
    if tp_cmds and filled > 0:
        shares = [D(x) for x in ex["shares"]]
        sizes = [D(c["sz"]) for c in tp_cmds] if filled == planned else split_sizes(filled, shares, lot)
        for c, tp_sz, (kind, value) in zip(tp_cmds, sizes, ex["exits"]):
            if tp_sz <= 0:
                continue
            if kind == "trail":
                cmd = trailing_command(inst, side, tp_sz, D(value), td_mode, hedge,
                                       c["clOrdId"], code)
                label = f"Trailing stop for TP{c.get('target')}"
            else:
                cmd = take_profit_command(inst, side, tp_sz, D(value), td_mode, hedge,
                                          c["clOrdId"], code)
                label = f"Take-profit {c['clOrdId']}"
            try:
                log({**c, "command": display(client, cmd)}, _send(client, cmd))
            except (OkxError, ExecutionError) as exc:
                report["errors"].append(
                    f"{label} failed: {exc}. The position is still protected by the "
                    "stop-loss" + ("; trail that part by hand by amending the stop."
                                   if kind == "trail" else "."))
    elif tp_cmds:
        report["note"] = "Entry not filled: take-profits were not placed."

    # verification
    checks = []
    for c in entries:
        st = states.get(c["clOrdId"]) or {}
        attach = st.get("attachAlgoOrds") or []
        checks.append({
            "clOrdId": c["clOrdId"], "ordId": st.get("ordId"), "state": st.get("state"),
            "filled": st.get("accFillSz"), "avgPx": st.get("avgPx"),
            "clOrdId_has_rf_prefix": str(st.get("clOrdId", "")).startswith(CL_PREFIX),
            "builder_code_on_order": st.get("tag") == code,
            "stop_attached": any(a.get("slTriggerPx") for a in attach) or bool(st.get("slTriggerPx")),
            "tag": st.get("tag"),
        })
    report.update({
        "filled_sz": _s(filled), "planned_sz": _s(planned),
        "fully_filled": filled == planned, "orders": checks,
        # true only if the exchange accepted at least one order; a rejected entry sent nothing
        "sent": any(s.get("purpose") not in ("reprice", "cancel_unfilled") for s in steps_done),
        "ok": not report["errors"] and filled > 0
        and all(k["builder_code_on_order"] and k["clOrdId_has_rf_prefix"] for k in checks if k["ordId"]),
        "follow_up": preview.get("follow_up", []),
    })
    return report


def _cancel_live(client: OkxClient, inst: Instrument, entries: list[dict[str, Any]],
                 steps_done: list[dict[str, Any]], report: dict[str, Any],
                 states: dict[str, dict[str, Any]] | None = None) -> None:
    for c in entries:
        try:
            st = (states or {}).get(c["clOrdId"]) or _order_state(client, inst, c["clOrdId"])
        except OkxError:
            continue
        if st.get("state") in ("live", "partially_filled") and st.get("ordId"):
            try:
                res = _first(client.run([_module(inst), "cancel", inst.inst_id, "--ordId",
                                         st["ordId"]], allow_write=True))
                steps_done.append({"purpose": "cancel_unfilled", "clOrdId": c["clOrdId"],
                                   "result": res})
            except OkxError as exc:
                report["errors"].append(f"Cancel of {c['clOrdId']} failed: {exc}")


# ── CLI ──────────────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Risk-first order executor (prints JSON).")
    p.add_argument("--inst", required=True)
    p.add_argument("--side", required=True)
    p.add_argument("--mode", choices=["market", "post_only", "ladder"], default="market")
    p.add_argument("--entry", help="Limit price for post_only / top of the ladder")
    p.add_argument("--stop", help="Default: 1.5 x ATR(14) of the entry timeframe")
    p.add_argument("--tp")
    p.add_argument("--risk")
    p.add_argument("--target-profit")
    p.add_argument("--leverage")
    p.add_argument("--mgn-mode", choices=["cross", "isolated"], default="cross")
    p.add_argument("--atr-bar")
    p.add_argument("--equity")
    p.add_argument("--ladder-steps", type=int, default=3)
    p.add_argument("--ladder-step-ticks", type=int, default=2)
    p.add_argument("--timeout", type=float, default=60.0, help="Seconds to wait for maker fills")
    p.add_argument("--poll", type=float, default=3.0)
    p.add_argument("--max-chase-pct", default="0.3",
                   help="Ladder never follows the price further than this from its first price")
    p.add_argument("--fallback-market", action="store_true",
                   help="After the timeout send the unfilled size as a market order")
    p.add_argument("--allow-averaging", action="store_true")
    add_trade_arguments(p)
    p.add_argument("--confirm", action="store_true",
                   help="Send the orders. Only after the user approved the preview.")
    return p


def main(argv: list[str] | None = None, client: OkxClient | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(
        join_signed_values(raw, ["--stop", "--tp", "--risk", "--target-profit", "--entry"])
    )
    try:
        cfg = load_config(args.config)
        env = select_environment(cfg, args.live)
        client = client or OkxClient(**env)
        check_client_environment(client, args.live)
        preview = build_preview(args, cfg, client)
        if preview["blocked"]:
            result, code = preview, 2
        elif not args.confirm:
            result, code = preview, 0
        else:
            inst = Instrument.from_api(client.instrument(args.inst.upper()))
            report = send(preview, inst, client, timeout=args.timeout, poll=args.poll,
                          fallback_market=args.fallback_market,
                          max_chase_pct=D(args.max_chase_pct))
            result = {**environment_fields(args.live), **report,
                      "mode": preview["mode"], "builder_code": preview["builder_code"],
                      "plan": preview["plan"]}
            code = 0 if report.get("ok") else 1
    except (SizeError, TargetError, OkxError, ConfigError, ExecutionError) as exc:
        result, code = {"ok": False, "blocked": False, "sent": False, "error": str(exc)}, 1
        if args.live:
            result["environment"] = "live"
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
