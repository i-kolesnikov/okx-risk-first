"""Close an open swap or futures position at market, with the AI Builder Code on the order.

    python close.py --inst SOL-USDT-SWAP                 # preview, nothing is sent
    python close.py --inst SOL-USDT-SWAP --confirm       # close after the user said yes
    python close.py --inst SOL-USDT-SWAP --side long     # hedge mode: one side only

The closing order goes through the same ``okx`` CLI as the entry and carries the same
Builder Code (``--aiBuilderCode``), so the whole trade is attributed, not only its entry.
Pending take-profit, stop-loss and trailing orders of the closed side are cancelled.

Output is JSON. Exit code: 0 = ok, 2 = blocked, 1 = error.
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from okx_client import OkxClient, OkxError, inst_type_of  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)

ALGO_TYPES = ("conditional", "oco", "move_order_stop")


def _module(inst_id: str) -> str:
    inst_type = inst_type_of(inst_id)
    if inst_type == "SWAP":
        return "swap"
    if inst_type == "FUTURES":
        return "futures"
    raise OkxError("close.py closes swap and futures positions only")


def _size(row: dict[str, Any]) -> Decimal:
    try:
        return Decimal(str(row.get("pos") or "0"))
    except InvalidOperation:
        return Decimal(0)


def _side(row: dict[str, Any]) -> str:
    pos_side = row.get("posSide") or "net"
    if pos_side in ("long", "short"):
        return pos_side
    return "long" if _size(row) > 0 else "short"


def open_positions(client: OkxClient, inst_id: str, side: str | None) -> list[dict[str, Any]]:
    rows = client.run(["account", "positions"]) or []
    found = [r for r in rows if r.get("instId") == inst_id and _size(r) != 0]
    return [r for r in found if side is None or _side(r) == side]


def close_command(inst_id: str, row: dict[str, Any], code: str) -> list[str]:
    cmd = [_module(inst_id), "close", "--instId", inst_id, "--mgnMode", row.get("mgnMode") or "cross"]
    if (row.get("posSide") or "net") in ("long", "short"):
        cmd += ["--posSide", row["posSide"]]
    return cmd + ["--autoCxl", "--aiBuilderCode", code]


def pending_algos(client: OkxClient, inst_id: str, sides: set[str]) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for ord_type in ALGO_TYPES:
        try:
            rows = client.run([_module(inst_id), "algo", "orders", "--instId", inst_id,
                               "--ordType", ord_type]) or []
        except OkxError:
            continue
        for row in rows:
            pos_side = row.get("posSide") or "net"
            if row.get("instId") == inst_id and row.get("algoId") and (pos_side == "net" or pos_side in sides):
                found[row["algoId"]] = row
    return list(found.values())


def build_preview(args: argparse.Namespace, cfg: dict[str, Any], client: OkxClient) -> dict[str, Any]:
    inst_id = args.inst.upper()
    _module(inst_id)
    code = cfg["builder_code"]
    live = bool(getattr(client, "live", False))
    blocks: list[dict[str, str]] = []
    if not code:
        blocks.append({
            "code": "builder_code_missing", "source": "close",
            "message": "No AI Builder Code: set builder_code in config.toml or "
                       "OKX_AI_BUILDER_CODE. Orders are not sent without it.",
        })
    rows = open_positions(client, inst_id, args.side)
    if not rows:
        blocks.append({"code": "no_open_position", "source": "close",
                       "message": f"No open position on {inst_id}" + (f" ({args.side})" if args.side else "")})
    positions = [{
        "instId": inst_id, "side": _side(r), "posSide": r.get("posSide") or "net",
        "pos": str(r.get("pos")), "avgPx": r.get("avgPx"), "upl": r.get("upl"),
        "mgnMode": r.get("mgnMode") or "cross",
        "command": " ".join(client.command_line(close_command(inst_id, r, code))) if code else None,
    } for r in rows]
    return {
        **environment_fields(live),
        "ok": not blocks, "blocked": bool(blocks), "block_reasons": blocks,
        "stage": "preview", "confirm_required": True, "sent": False,
        "profile": client.profile or "default", "demo": not live,
        "builder_code": code or None, "positions": positions, "_rows": rows,
    }


def send(preview: dict[str, Any], client: OkxClient) -> dict[str, Any]:
    code = preview["builder_code"]
    closed, errors = [], []
    inst_id = ""
    for pos, row in zip(preview["positions"], preview["_rows"]):
        inst_id = pos["instId"]
        try:
            client.run(close_command(inst_id, row, code), allow_write=True)
            closed.append({"side": pos["side"], "pos": pos["pos"]})
        except OkxError as exc:
            errors.append(f"close {pos['side']} failed: {exc}")
    cancelled = 0
    sides = {c["side"] for c in closed}
    if closed:
        for algo in pending_algos(client, inst_id, sides):
            try:
                client.run([_module(inst_id), "algo", "cancel", "--instId", inst_id,
                            "--algoId", algo["algoId"]], allow_write=True)
                cancelled += 1
            except OkxError as exc:
                errors.append(f"algo cancel {algo['algoId']} failed: {exc}")
    left = [r for r in open_positions(client, inst_id, None) if _side(r) in sides] if closed else []
    return {
        "ok": bool(closed) and not errors and not left, "blocked": False, "stage": "sent",
        "sent": bool(closed), "builder_code": code, "closed": closed,
        "algos_cancelled": cancelled, "still_open": [str(r.get("pos")) for r in left],
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inst", required=True, help="instrument id, e.g. SOL-USDT-SWAP")
    p.add_argument("--side", choices=("long", "short"), help="close only this side (hedge mode)")
    p.add_argument("--confirm", action="store_true", help="send the closing order (after the user's yes)")
    p.add_argument("--live", action="store_true", help="live account; needs [live] enabled in config")
    p.add_argument("--config", help="path to config.toml")
    return p


def main(argv: list[str] | None = None, client: OkxClient | None = None) -> int:
    args = build_parser().parse_args(argv)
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
            report = send(preview, client)
            result = {**environment_fields(args.live), **report, "positions": preview["positions"]}
            code = 0 if report["ok"] else 1
        result.pop("_rows", None)
    except (OkxError, ConfigError) as exc:
        result, code = {"ok": False, "blocked": False, "sent": False, "error": str(exc)}, 1
        if args.live:
            result["environment"] = "live"
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
