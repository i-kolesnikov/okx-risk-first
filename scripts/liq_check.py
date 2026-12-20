"""Liquidation check: is the stop hit well before the exchange liquidates the position?

Blocks the trade when the estimated liquidation price
  * is reached before the stop, or
  * is closer than ``min_liq_to_stop_ratio`` (default 1.5) stop distances from entry.

Maintenance margin comes from the OKX position tiers (public REST endpoint
``/api/v5/public/position-tiers`` - read-only, no credentials). If it cannot be
reached, a conservative fallback MMR of 0.5 / leverage is used and reported.

Formulas (fee = taker rate, mmr = tier maintenance margin ratio):
  linear  long : liq = entry * (1 - 1/lev) / (1 - mmr - fee)
  linear  short: liq = entry * (1 + 1/lev) / (1 + mmr + fee)
  inverse long : liq = entry * (1 + mmr + fee) / (1 + 1/lev)
  inverse short: liq = entry * (1 - mmr - fee) / (1 - 1/lev)
Isolated: lev = position leverage. Cross: lev = notional / equity, i.e. the
whole deposit backs this one position (other positions make it worse).

    python liq_check.py --inst SOL-USDT-SWAP --side long --entry 61.31 \
        --stop 60.08 --sz 38.73 --leverage 10 --mgn-mode isolated
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from okx_client import REPLAY_ENV, OkxClient, OkxError  # noqa: E402
from rf_config import (  # noqa: E402
    ConfigError, check_client_environment, environment_fields, load_config, select_environment,
)
from size import (  # noqa: E402
    Instrument, SizeError, account_equity, fee_rates, liquidation_estimate,
)
from targets import D, TargetError, normalize_side, round_to_step  # noqa: E402

PUBLIC_API_ENV = "OKX_RF_PUBLIC_API"
DEFAULT_PUBLIC_API = "https://www.okx.com"
ZERO = Decimal(0)


def tiers_replay_name(inst_type: str, td_mode: str, family: str) -> str:
    return f"public_position-tiers_{inst_type}_{td_mode}_{family}.json"


def _ca_bundles() -> list[str]:
    """Extra CA bundles for Python builds that ship without system roots (python.org on macOS)."""
    found = [p for p in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt")
             if os.path.isfile(p)]
    try:
        import certifi  # type: ignore[import-not-found]
        found.append(certifi.where())
    except ImportError:
        pass
    return found


def _get_json(url: str, timeout: float) -> dict[str, Any]:
    """HTTPS GET with certificate checks always on; retries with a known CA bundle."""
    request = urllib.request.Request(url, headers={"User-Agent": "okx-risk-first"})
    contexts: list[ssl.SSLContext | None] = [None]
    last: Exception | None = None
    while contexts:
        context = contexts.pop(0)
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            last = exc
            if context is None and isinstance(exc.reason, ssl.SSLCertVerificationError):
                contexts = [ssl.create_default_context(cafile=p) for p in _ca_bundles()]
    assert last is not None
    raise last


def fetch_tiers(
    inst_type: str, td_mode: str, family: str, timeout: float = 8.0
) -> tuple[list[dict[str, Any]] | None, str]:
    """Position tiers from the public API. Returns (tiers or None, source note)."""
    replay = os.environ.get(REPLAY_ENV)
    if replay:
        path = Path(replay) / tiers_replay_name(inst_type, td_mode, family)
        if not path.is_file():
            return None, f"no recorded tiers ({path.name})"
        payload = json.loads(path.read_text(encoding="utf-8"))
    else:
        base = os.environ.get(PUBLIC_API_ENV, DEFAULT_PUBLIC_API).rstrip("/")
        if not base.startswith("https://"):
            return None, "public API base must be https"
        query = urllib.parse.urlencode(
            {"instType": inst_type, "tdMode": td_mode, "instFamily": family}
        )
        url = f"{base}/api/v5/public/position-tiers?{query}"
        try:
            payload = _get_json(url, timeout)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return None, f"position tiers unavailable ({type(exc).__name__})"
    if str(payload.get("code")) != "0" or not payload.get("data"):
        return None, f"position tiers unavailable (code {payload.get('code')})"
    return payload["data"], "OKX position tiers"


def pick_tier(tiers: list[dict[str, Any]], sz: Decimal) -> dict[str, Any]:
    ordered = sorted(tiers, key=lambda t: D(t["minSz"]))
    for tier in ordered:
        if sz <= D(tier["maxSz"]):
            return tier
    return ordered[-1]


def check_liquidation(
    inst: Instrument, side: str, entry: Decimal, stop: Decimal, sz: Decimal, lever: Decimal,
    mgn_mode: str, equity: Decimal | None, taker: Decimal,
    tiers: list[dict[str, Any]] | None, tiers_source: str = "",
    min_ratio: Decimal = Decimal("1.5"), buffer_pct: Decimal = Decimal("10"),
) -> dict[str, Any]:
    side = normalize_side(side)
    d = 1 if side == "long" else -1
    if d * (entry - stop) <= 0:
        raise SizeError("Stop must be on the loss side of the entry")
    if sz <= 0 or lever <= 0:
        raise SizeError("Size and leverage must be positive")
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    stop_dist = abs(entry - stop)
    out: dict[str, Any] = {
        "instId": inst.inst_id, "side": side, "margin_mode": mgn_mode,
        "entry": float(entry), "stop": float(stop), "sz": float(sz), "leverage": float(lever),
    }
    if inst.kind == "spot":
        return {"ok": True, "blocked": False, "block_reasons": [], "warnings": [], **out,
                "liquidation": None, "note": "Spot without borrowing cannot be liquidated."}

    notional = inst.notional(sz, entry)
    if tiers:
        tier = pick_tier(tiers, sz)
        mmr, tier_max = D(tier["mmr"]), D(tier["maxLever"])
        tier_info = {"tier": tier.get("tier"), "mmr": float(mmr), "max_leverage": float(tier_max),
                     "source": tiers_source or "OKX position tiers"}
        if lever > tier_max:
            blocks.append({
                "code": "leverage_above_tier_limit",
                "message": f"{lever}x is above the {tier_max}x allowed for a position of "
                           f"{sz} contracts (tier {tier.get('tier')}).",
            })
    else:
        mmr = Decimal("0.5") / lever
        tier_info = {"tier": None, "mmr": float(mmr), "max_leverage": None,
                     "source": f"fallback 0.5/leverage: {tiers_source}"}
        warnings.append({
            "code": "tiers_fallback",
            "message": f"Could not load OKX position tiers ({tiers_source}); using a "
                       f"conservative MMR of {mmr * 100:.2f}%.",
        })

    def liq_for(lev: Decimal) -> Decimal | None:
        return liquidation_estimate(inst.kind, d, entry, lev, mmr, taker)

    if mgn_mode == "isolated":
        eff_lever = lever
    else:
        if equity is None or equity <= 0:
            raise SizeError("Cross margin needs the account equity")
        eff_lever = notional / equity
    liq = liq_for(eff_lever)

    def judge(liq_px: Decimal | None) -> tuple[Decimal | None, Decimal | None, str | None]:
        """(buffered liquidation price, ratio to the stop distance, block code)."""
        if liq_px is None:
            return None, None, None
        safe = entry - d * abs(entry - liq_px) * (1 - buffer_pct / 100)
        ratio = abs(entry - safe) / stop_dist
        if d * (stop - safe) <= 0:
            return safe, ratio, "liquidation_before_stop"
        if ratio < min_ratio:
            return safe, ratio, "liquidation_too_close"
        return safe, ratio, None

    safe, ratio, code = judge(liq)
    suggestion = None
    if code:
        if mgn_mode == "isolated":
            lev = lever.to_integral_value() if lever > 1 else lever
            best = None
            while lev >= 1:
                if judge(liq_for(lev))[2] is None:
                    best = lev
                    break
                lev -= 1
            suggestion = (
                {"max_safe_leverage": float(best),
                 "message": f"Use {best}x or lower, or tighten the stop."}
                if best is not None
                else {"message": "No leverage makes this stop safe; tighten the stop."}
            )
        else:
            suggestion = {"message": "Reduce the size, tighten the stop, or use isolated "
                                     "margin with lower leverage."}
        text = (
            f"Liquidation (~{round_to_step(safe, inst.tick_sz)} with safety buffer) is hit "
            f"before the stop {stop}."
            if code == "liquidation_before_stop"
            else f"Liquidation is only {ratio:.2f}x the stop distance away "
                 f"(minimum {min_ratio}x)."
        )
        blocks.append({"code": code, "message": text, "suggestion": suggestion})

    blocked = bool(blocks)
    return {
        "ok": not blocked, "blocked": blocked, "block_reasons": blocks, "warnings": warnings,
        **out,
        "notional_usd": float(round(notional, 2)),
        "effective_leverage": float(round(eff_lever, 4)),
        "tier": tier_info,
        "liquidation": {
            "price": float(round_to_step(liq, inst.tick_sz)) if liq is not None else None,
            "price_with_buffer": float(round_to_step(safe, inst.tick_sz)) if safe is not None else None,
            "distance_pct": float(round(abs(entry - liq) / entry * 100, 3)) if liq is not None else None,
            "stop_distance_pct": float(round(stop_dist / entry * 100, 3)),
            "ratio_to_stop": float(round(ratio, 2)) if ratio is not None else None,
            "min_ratio": float(min_ratio), "safety_buffer_pct": float(buffer_pct),
            "note": (
                "Cannot be liquidated by price alone at this size."
                if liq is None
                else "Isolated: margin of this position only."
                if mgn_mode == "isolated"
                else "Cross: assumes this is the only position; other positions bring "
                     "liquidation closer."
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Liquidation-vs-stop check (prints JSON).")
    p.add_argument("--inst", required=True)
    p.add_argument("--side", required=True)
    p.add_argument("--entry", required=True, help="Entry price (from size.py)")
    p.add_argument("--stop", required=True, help="Stop price (from size.py)")
    p.add_argument("--sz", required=True, help="Contracts (from size.py)")
    p.add_argument("--leverage", help="Default: current exchange setting")
    p.add_argument("--mgn-mode", choices=["cross", "isolated"], default="cross")
    p.add_argument("--equity", help="Override account equity (cross margin)")
    p.add_argument("--config")
    p.add_argument("--live", action="store_true", help="Use the live account. Works only with [live] enabled = true in config.toml")
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
        side = normalize_side(args.side)
        client = OkxClient(**select_environment(cfg, args.live))
        inst_row = client.instrument(args.inst.upper())
        inst = Instrument.from_api(inst_row)
        _, taker = fee_rates(client.fees(inst.inst_type), inst_row)
        lever = D(args.leverage.lower().rstrip("x")) if args.leverage else (
            client.leverage(inst.inst_id, args.mgn_mode, pos_side=side) or Decimal(1))
        equity = None
        if inst.kind != "spot" and args.mgn_mode == "cross":
            if args.equity:
                equity = D(args.equity.lstrip("$"))
            else:
                acct_lv = str(client.account_config().get("acctLv", ""))
                equity, _ = account_equity(client.balance(), acct_lv, inst.settle_ccy,
                                           usd_value=inst.kind == "inverse")
        tiers, source = (None, "spot")
        if inst.kind != "spot":
            family = inst_row.get("instFamily") or inst_row.get("uly") or ""
            tiers, source = fetch_tiers(inst.inst_type, args.mgn_mode, family)
        result = check_liquidation(
            inst, side, D(args.entry), D(args.stop), D(args.sz), lever, args.mgn_mode, equity,
            taker, tiers, source,
            min_ratio=D(cfg["liquidation"]["min_liq_to_stop_ratio"]),
            buffer_pct=D(cfg["liquidation"]["safety_buffer_pct"]),
        )
        result = {**environment_fields(args.live), **result}
        code = 2 if result["blocked"] else 0
    except (SizeError, TargetError, OkxError, ConfigError) as exc:
        result, code = {"ok": False, "blocked": False, "error": str(exc)}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
