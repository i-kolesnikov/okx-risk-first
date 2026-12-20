"""Daily risk report: PnL of the day, what is left of the limits, open risk, missing stops.

    python daily_check.py

Read-only. State comes from the exchange on every run (positions, closed positions, algo
orders, balance); nothing is stored locally.

Output is JSON. Exit code: 0 = new entries allowed, 2 = new entries blocked, 1 = error.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import guard as guard_mod  # noqa: E402
from okx_client import OkxClient, OkxError  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)
from size import SizeError  # noqa: E402
from targets import TargetError  # noqa: E402


def build_report(state: dict[str, Any], limits: dict[str, Any], now_ms: int) -> dict[str, Any]:
    res = guard_mod.evaluate(
        equity=state["equity"], positions=state["positions"], history=state["history"],
        algo_orders=state["algo_orders"], limits=limits, now_ms=now_ms, new_trade=None,
    )
    day, streak, open_ = res["day"], res["streak"], res["open"]
    positions = open_["positions"]
    no_stop = [p for p in positions if not p["has_stop"]]
    risk_left_pct = round(open_["max_risk_pct"] - open_["risk_pct"], 3)
    many = open_["count"] > open_["warn_above"]

    actions: list[str] = []
    for p in no_stop:
        actions.append(f"{p['instId']} {p['side']} has no stop-loss: propose one to the user "
                       "(structure level or 1.5 x ATR) before anything else.")
    if day["limit_hit"]:
        actions.append(f"Daily loss limit reached: no new entries until {day['resets_at']}.")
    if streak["paused_until"]:
        actions.append(f"Loss-streak pause: no new entries until {streak['paused_until']}.")
    if many:
        actions.append(f"{open_['count']} positions are open (more than {open_['warn_above']}): "
                       "be careful, check correlation and the total open risk.")
    if risk_left_pct <= 0:
        actions.append("Total open risk is at the limit: no room for a new trade.")
    if not actions:
        actions.append("No action needed.")

    return {
        "ok": not res["blocked"],
        "blocked": res["blocked"],
        "can_open_new_trade": not res["blocked"] and risk_left_pct > 0,
        "as_of": datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "equity_usd": float(round(state["equity"], 2)),
        "equity_basis": state.get("equity_basis"),
        "day": day,
        "streak": streak,
        "open": {
            "count": open_["count"], "warn_above": open_["warn_above"], "many_positions": many,
            "risk_usd": open_["risk_usd"], "risk_pct": open_["risk_pct"],
            "max_risk_pct": open_["max_risk_pct"], "risk_left_pct": risk_left_pct,
            "without_stop": open_["without_stop"],
        },
        "positions": positions,
        "positions_without_stop": [{"instId": p["instId"], "side": p["side"], "sz": p["sz"],
                                    "avgPx": p["avgPx"]} for p in no_stop],
        "block_reasons": res["block_reasons"],
        "warnings": res["warnings"],
        "actions": actions,
    }


def main(argv: list[str] | None = None, client: OkxClient | None = None) -> int:
    p = argparse.ArgumentParser(description="Daily risk report (prints JSON).")
    p.add_argument("--config")
    p.add_argument("--live", action="store_true", help="Use the live account. Works only with [live] enabled = true in config.toml")
    p.add_argument("--now-ms", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
        env = select_environment(cfg, args.live)
        client = client or OkxClient(**env)
        check_client_environment(client, args.live)
        state = guard_mod.collect_state(client, cfg["sizing"]["equity_ccy"])
        now_ms = int(args.now_ms) if args.now_ms else int(time.time() * 1000)
        result = build_report(state, dict(cfg["risk"]), now_ms)
        result["config_notes"] = cfg["notes"]
        result = {**environment_fields(args.live), **result}
        code = 2 if result["blocked"] else 0
    except (SizeError, TargetError, OkxError, ConfigError) as exc:
        result, code = {"ok": False, "blocked": False, "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
