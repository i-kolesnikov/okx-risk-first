#!/usr/bin/env python3
"""Demo soak test: run a series of small risk-checked trades on the OKX DEMO account.

The series runs in batches: open ``--batch`` positions on different instruments (preview ->
entry with attached stop and exits -> verify on the exchange: Builder Code in ``tag``, ``rf``
client id, stop attached), then close them all, cancel what is left, confirm every instrument
is flat, and repeat. One JSON line per trade goes to the log file; a summary is printed at
the end. Instruments that already hold a position or an algo order are refused, so positions
that are not part of the test are never touched.

Demo only. This tool never builds a live client and refuses one. It is a development aid, not
part of the skill: it sends orders without a per-order question, so run it only when the
account owner asked for the series.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import execute  # noqa: E402
from okx_client import OkxClient, OkxError  # noqa: E402
from rf_config import ConfigError, load_config  # noqa: E402
from size import Instrument, SizeError  # noqa: E402
from targets import TargetError  # noqa: E402

D = Decimal
ALGO_TYPES = (None, "oco", "move_order_stop")

# Rotated over the series; every one is a market entry so that each cycle really fills.
VARIANTS: list[tuple[str, list[str]]] = [
    ("swing_default_atr_stop", ["--preset", "swing"]),
    ("intraday_pct_stop", ["--preset", "intraday", "--stop=-2%"]),
    ("runner_pct_stop", ["--preset", "runner", "--stop=-2.5%"]),
    ("custom_two_targets", ["--preset", "none", "--stop=-2%", "--tp", "50%@+5%, 50%@2R"]),
    ("custom_single_3r", ["--preset", "none", "--stop=-1.5%", "--tp", "3R"]),
]


class SoakError(RuntimeError):
    pass


def require_demo(client: OkxClient) -> None:
    if getattr(client, "live", False):
        raise SoakError("demo_soak.py runs on the demo account only")


def open_position(client: OkxClient, inst_id: str) -> list[dict[str, Any]]:
    rows = client.run(["account", "positions"]) or []
    return [r for r in rows if r.get("instId") == inst_id and D(str(r.get("pos") or "0")) != 0]


def pending_algos(client: OkxClient, inst_id: str) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for ord_type in ALGO_TYPES:
        cmd = ["swap", "algo", "orders", "--instId", inst_id]
        if ord_type:
            cmd += ["--ordType", ord_type]
        try:
            for row in client.run(cmd) or []:
                if row.get("instId") == inst_id and row.get("algoId"):
                    found[row["algoId"]] = row
        except OkxError:
            continue
    return list(found.values())


def flatten(client: OkxClient, inst_id: str, hedge: bool, code: str, mgn_mode: str = "cross") -> dict[str, Any]:
    """Close every open position on ``inst_id`` and cancel its pending algo orders."""
    require_demo(client)
    out: dict[str, Any] = {"closed": [], "algos_cancelled": 0, "errors": []}
    for pos in open_position(client, inst_id):
        cmd = ["swap", "close", "--instId", inst_id, "--mgnMode", pos.get("mgnMode") or mgn_mode]
        if hedge:
            cmd += ["--posSide", pos.get("posSide") or "net"]
        cmd += ["--autoCxl", "--aiBuilderCode", code]
        try:
            client.run(cmd, allow_write=True)
            out["closed"].append({"posSide": pos.get("posSide"), "pos": pos.get("pos")})
        except OkxError as exc:
            out["errors"].append(f"close failed: {exc}")
    for algo in pending_algos(client, inst_id):
        try:
            client.run(["swap", "algo", "cancel", "--instId", inst_id, "--algoId", algo["algoId"]],
                       allow_write=True)
            out["algos_cancelled"] += 1
        except OkxError as exc:
            out["errors"].append(f"algo cancel {algo['algoId']} failed: {exc}")
    out["flat"] = not open_position(client, inst_id) and not pending_algos(client, inst_id)
    return out


def one_cycle(client: OkxClient, cfg: dict[str, Any], index: int, inst_id: str, side: str,
              variant: tuple[str, list[str]], risk: str, hedge: bool, settle: float) -> dict[str, Any]:
    name, extra = variant
    argv = ["--inst", inst_id, "--side", side, "--risk", risk, *extra]
    rec: dict[str, Any] = {"n": index, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                           "environment": "demo", "inst": inst_id, "side": side, "variant": name,
                           "args": " ".join(argv), "ok": False}
    args = execute.build_parser().parse_args(argv)
    try:
        preview = execute.build_preview(args, cfg, client)
        rec["builder_code"] = preview.get("builder_code")
        if preview["blocked"]:
            rec.update(result="blocked", block_codes=[b["code"] for b in preview["block_reasons"]])
            return rec
        plan = preview["plan"]
        rec.update(sz=plan["size"]["sz"], entry=plan["entry"]["price"], stop=plan["stop"]["price"],
                   risk_usd=plan["risk"]["usd"], risk_pct=plan["risk"]["pct_equity"],
                   planned=[c["purpose"] for c in preview["commands"]])
        inst = Instrument.from_api(client.instrument(inst_id))
        report = execute.send(preview, inst, client, timeout=30.0, poll=1.0,
                              fallback_market=False, max_chase_pct=D("0.3"))
        orders = report.get("orders") or []
        steps = report.get("steps") or []
        placed = any(o.get("ordId") for o in orders)
        errors = report.get("errors") or []
        unavailable = not placed and any("permission" in e.lower() for e in errors)
        rec.update(
            result="sent" if placed else ("instrument_unavailable" if unavailable else "entry_failed"),
            run_id=report.get("run_id"), filled_sz=report.get("filled_sz"),
            avg_px=orders[0].get("avgPx") if orders else None,
            entry_clOrdId=orders[0].get("clOrdId") if orders else None,
            checks={
                "filled": bool(report.get("fully_filled")),
                "builder_code_on_entry": bool(orders) and all(o["builder_code_on_order"] for o in orders),
                "rf_prefix_on_entry": bool(orders) and all(o["clOrdId_has_rf_prefix"] for o in orders),
                "stop_attached": bool(orders) and all(o["stop_attached"] for o in orders),
                "no_errors": not report.get("errors"),
            },
            steps=[s.get("purpose") for s in steps], errors=report.get("errors") or [],
        )
        time.sleep(settle)
        rec["algos_live_before_close"] = sorted(
            f"{a.get('ordType')}:{a.get('tag')}" for a in pending_algos(client, inst_id))
        rec["checks"]["builder_code_on_algos"] = all(
            a.get("tag") == preview["builder_code"] for a in pending_algos(client, inst_id))
    except (SizeError, TargetError, OkxError, ConfigError, execute.ExecutionError) as exc:
        rec.update(result="error", error=str(exc))
    return rec


def close_cycle(client: OkxClient, cfg: dict[str, Any], rec: dict[str, Any], hedge: bool) -> None:
    try:
        rec["cleanup"] = flatten(client, rec["inst"], hedge, cfg["builder_code"])
    except (OkxError, SoakError) as exc:
        rec["cleanup"] = {"flat": False, "errors": [str(exc)]}
    checks = rec.get("checks") or {}
    rec["ok"] = rec.get("result") == "sent" and all(checks.values()) and bool(rec["cleanup"].get("flat"))


def run_series(client: OkxClient, cfg: dict[str, Any], *, count: int, insts: list[str], risk: str,
               log_path: Path | None, batch: int = 5, pause: float = 1.0, settle: float = 1.0,
               max_failures_in_a_row: int = 5) -> dict[str, Any]:
    """Run ``count`` trades in batches. ``insts`` is a candidate pool: an instrument whose entry
    the exchange refuses for lack of permission is dropped and the next candidate takes its slot.
    """
    require_demo(client)
    if not cfg["builder_code"]:
        raise SoakError("No AI Builder Code: set builder_code in config.toml or OKX_AI_BUILDER_CODE")
    if batch < 1:
        raise SoakError("--batch must be at least 1")
    busy = [i for i in insts if open_position(client, i) or pending_algos(client, i)]
    pool = [i for i in insts if i not in busy]
    if not pool:
        raise SoakError(f"Every candidate already has a position or algo orders: {busy}")
    hedge = client.account_config().get("posMode") == "long_short_mode"
    records: list[dict[str, Any]] = []
    unavailable: list[str] = []
    failures = 0
    stopped = None
    last_drop = ""
    n = 0

    def write(rec: dict[str, Any]) -> None:
        records.append(rec)
        if log_path:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    while n < count and not stopped:
        group: list[dict[str, Any]] = []
        queue = list(pool)
        batch_no = n // batch + 1
        while len(group) < min(batch, count - n + len(group)) and queue and not stopped:
            inst_id = queue.pop(0)
            k = n + 1
            rec = one_cycle(client, cfg, k, inst_id, "long" if k % 2 else "short",
                            VARIANTS[(k - 1) % len(VARIANTS)], risk, hedge, settle)
            rec["batch"] = batch_no
            if rec["result"] in ("instrument_unavailable", "error"):
                # refused for lack of permission, or the preview failed (e.g. not listed):
                # nothing was placed, so the next candidate takes the slot
                pool.remove(inst_id)
                unavailable.append(inst_id)
                last_drop = rec.get("error") or "; ".join(rec.get("errors") or [])
                close_cycle(client, cfg, rec, hedge)
                rec["n"] = None                      # does not count as one of the trades
                write(rec)
                continue
            n = k
            group.append(rec)
            failures = 0 if rec["result"] == "sent" else failures + 1
            if failures >= max_failures_in_a_row:
                stopped = (f"Stopped after {failures} trades in a row that were not sent: "
                           f"{rec.get('block_codes') or rec.get('errors') or rec.get('error')}")
            time.sleep(pause)
        open_now = sum(1 for r in group if open_position(client, r["inst"]))
        for rec in group:
            rec["open_test_positions_in_batch"] = open_now
            close_cycle(client, cfg, rec, hedge)
            write(rec)
        if not group and not stopped:
            stopped = f"Stopped: no candidate instrument could be traded. Last reason: {last_drop}"
        elif any(not r["cleanup"].get("flat") for r in group):
            stopped = f"Stopped: batch {batch_no} was not fully closed"
        time.sleep(pause)
    trades = [r for r in records if r["n"] is not None]
    sent = [r for r in records if r.get("result") == "sent"]
    check_names = sorted({k for r in sent for k in r["checks"]})
    return {
        "ok": len(trades) == count and all(r["ok"] for r in trades),
        "environment": "demo", "requested": count, "batch_size": batch, "cycles": len(trades),
        "sent": len(sent), "passed": sum(1 for r in trades if r["ok"]),
        "blocked": sum(1 for r in trades if r.get("result") == "blocked"),
        "entry_failed": sum(1 for r in trades if r.get("result") == "entry_failed"),
        "errors": sum(1 for r in trades if r.get("result") == "error"),
        "instruments_used": sorted({r["inst"] for r in sent}),
        "instruments_unavailable": unavailable, "instruments_busy": busy,
        "max_open_test_positions": max((r.get("open_test_positions_in_batch", 0) for r in trades),
                                       default=0),
        "checks": {k: sum(1 for r in sent if r["checks"].get(k)) for k in check_names},
        "orders_placed": sum(len(r.get("steps") or []) for r in sent),
        "failed_cycles": [{"n": r["n"], "inst": r["inst"], "variant": r["variant"],
                           "result": r.get("result"), "error": r.get("error"),
                           "errors": r.get("errors"), "block_codes": r.get("block_codes"),
                           "checks": r.get("checks"), "cleanup": r.get("cleanup")}
                          for r in trades if not r["ok"]],
        "stopped": stopped, "log": str(log_path) if log_path else None,
    }


def main(argv: list[str] | None = None, client: OkxClient | None = None) -> int:
    p = argparse.ArgumentParser(description="Demo soak test (prints JSON). Demo account only.")
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--batch", type=int, default=5, help="Positions opened before they are closed")
    p.add_argument("--insts", default="XRP-USDT-SWAP,BNB-USDT-SWAP,AVAX-USDT-SWAP,DOT-USDT-SWAP,BCH-USDT-SWAP,"
                           "TRX-USDT-SWAP,ETC-USDT-SWAP,UNI-USDT-SWAP,ATOM-USDT-SWAP,NEAR-USDT-SWAP,"
                           "FIL-USDT-SWAP,SUI-USDT-SWAP,TON-USDT-SWAP,APT-USDT-SWAP,ARB-USDT-SWAP,"
                           "OP-USDT-SWAP",
                   help="Candidate pool. Instruments with a position are skipped; instruments "
                        "the API key may not trade are dropped and replaced by the next one")
    p.add_argument("--risk", default="0.1%", help="Risk per test trade")
    p.add_argument("--log", default="demo_soak.jsonl")
    p.add_argument("--pause", type=float, default=1.0)
    p.add_argument("--flatten-first", action="store_true",
                   help="Close open positions and cancel algo orders on --insts before the series")
    p.add_argument("--ignore-loss-streak", action="store_true",
                   help="Test trades close at once with a small loss; without this the guard "
                        "pauses the series after the configured losing streak")
    p.add_argument("--config")
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
        client = client or OkxClient(profile=cfg["profile"])     # never live
        require_demo(client)
        insts = [x.strip().upper() for x in args.insts.split(",") if x.strip()]
        overrides = {}
        if args.ignore_loss_streak:
            cfg["risk"]["max_consecutive_losses"] = 10 ** 6
            overrides["max_consecutive_losses"] = "ignored for this series"
        pre = None
        if args.flatten_first:
            hedge = client.account_config().get("posMode") == "long_short_mode"
            pre = {i: flatten(client, i, hedge, cfg["builder_code"]) for i in insts}
        log_path = Path(args.log) if args.log else None
        result = run_series(client, cfg, count=args.count, insts=insts, risk=args.risk,
                            log_path=log_path, batch=args.batch, pause=args.pause,
                            settle=args.pause)
        result["limit_overrides"] = overrides
        result["flatten_first"] = pre
        code = 0 if result["ok"] else 1
    except (SoakError, OkxError, ConfigError, SizeError, TargetError) as exc:
        result, code = {"ok": False, "environment": "demo", "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
