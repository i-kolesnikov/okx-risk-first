"""Parse take-profit / stop-loss specs and convert them to prices and back.

Supported formats (long shown; for a short every sign flips):

    62.5        absolute price
    +5%  -2%    % of price move          entry * (1 +/- p)
    +3%dep      % of account equity      entry + equity*p / qty
    50%roe      % ROE (as in the OKX UI) entry * (1 + p / leverage)
    2R  -1R     R-multiple               entry + k * (entry - stop)
    +$100       profit/loss in USD       entry + usd / qty
    atr1.5      stop only                entry - 1.5 * ATR(14)
    trail2.5atr take-profit tranche only: trailing stop, callback 2.5 * ATR(14, 1D)
    trail3%     take-profit tranche only: trailing stop, callback 3% of price

A percent without a suffix is a price move. An unsigned value takes the sign
of its role: profit side for a take-profit, loss side for a stop.

Several take-profits: ``50%@+3%, 50%@3R, move_sl_to_be_after_tp1``.

USD maths is the same for linear and inverse contracts once the position is
expressed as *USD notional at entry*:

    pnl_usd(exit) = direction * notional * (exit / entry - 1)

(for inverse contracts the coin PnL is valued at the exit price).

Run as a script to convert one spec:

    python targets.py --side long --entry 60 --stop 58 --leverage 5 \
        --equity 5000 --notional 3000 --role tp --spec 2R
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

KINDS = ("price", "pct", "dep", "roe", "r", "usd", "atr", "trail_atr", "trail_pct")
FLAGS = {
    "move_sl_to_be_after_tp1": "move_sl_to_be_after_tp1",
    "sl_to_be_after_tp1": "move_sl_to_be_after_tp1",
    "be_after_tp1": "move_sl_to_be_after_tp1",
}

_NUM = r"(\d+(?:\.\d+)?|\.\d+)"
_SIGN = r"([+-])?"
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("trail_atr", re.compile(rf"^trail(?:ing)?{_NUM}\*?atr$")),
    ("trail_atr", re.compile(rf"^trail(?:ing)?atr\*?{_NUM}$")),
    ("trail_pct", re.compile(rf"^trail(?:ing)?{_NUM}%$")),
    ("atr", re.compile(rf"^-?atr\*?{_NUM}$")),
    ("atr", re.compile(rf"^-?{_NUM}\*?atr$")),
    ("r", re.compile(rf"^{_SIGN}{_NUM}r$")),
    ("usd", re.compile(rf"^{_SIGN}\${_NUM}$")),
    ("usd", re.compile(rf"^{_SIGN}{_NUM}(?:\$|usdt?)$")),
    ("dep", re.compile(rf"^{_SIGN}{_NUM}%(?:dep|depo|deposit|eq|equity)$")),
    ("roe", re.compile(rf"^{_SIGN}{_NUM}%roe$")),
    ("pct", re.compile(rf"^{_SIGN}{_NUM}%(?:px|price)?$")),
    ("price", re.compile(rf"^{_NUM}$")),
]


class TargetError(ValueError):
    """A spec cannot be parsed or cannot be applied to this trade."""


def D(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise TargetError(f"Not a number: {value!r}") from exc


@dataclass(frozen=True)
class Spec:
    kind: str       # one of KINDS
    value: Decimal  # magnitude; percentages are stored as fractions (5% -> 0.05)
    sign: int       # +1 / -1 as written, 0 when no sign was given
    raw: str


@dataclass(frozen=True)
class TakeLevel:
    fraction: Decimal | None  # share of the position (0..1); None = not given
    spec: Spec


@dataclass(frozen=True)
class TradeContext:
    side: str                       # "long" | "short"
    entry: Decimal
    leverage: Decimal = Decimal(1)
    equity: Decimal | None = None   # account equity in USD
    stop: Decimal | None = None
    notional: Decimal | None = None  # USD notional at entry of the position
    atr: Decimal | None = None

    @property
    def direction(self) -> int:
        return 1 if self.side == "long" else -1


def normalize_side(side: str) -> str:
    s = side.strip().lower()
    if s in ("long", "buy"):
        return "long"
    if s in ("short", "sell"):
        return "short"
    raise TargetError(f"Unknown side '{side}' (use long/short)")


def parse_spec(text: str) -> Spec:
    raw = text.strip()
    s = raw.lower().replace(" ", "").replace("_", "")
    if not s:
        raise TargetError("Empty target")
    for kind, pattern in _PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        groups = m.groups()
        if kind in ("atr", "price", "trail_atr", "trail_pct"):
            sign, number = 0, groups[-1]
        else:
            sign = {"+": 1, "-": -1, None: 0}[groups[0]]
            number = groups[1]
        value = D(number)
        if kind in ("pct", "dep", "roe", "trail_pct"):
            value = value / Decimal(100)
        if kind in ("trail_atr", "trail_pct") and value <= 0:
            raise TargetError(f"Trailing callback must be positive: '{raw}'")
        if kind == "price" and value <= 0:
            raise TargetError(f"Price must be positive: '{raw}'")
        return Spec(kind=kind, value=value, sign=sign, raw=raw)
    raise TargetError(
        f"Cannot parse '{raw}'. Use a price (62.5), +5%, +3%dep, 50%roe, 2R, +$100 or atr1.5"
    )


def parse_take_profits(text: str | None) -> tuple[list[TakeLevel], list[str]]:
    """Parse ``"50%@+3%, 50%@3R, move_sl_to_be_after_tp1"``.

    Returns the levels with fractions filled in and the list of flags.
    Levels without a fraction share whatever is left equally.
    """
    levels: list[TakeLevel] = []
    flags: list[str] = []
    if not text or not text.strip():
        return levels, flags
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        key = token.lower().replace(" ", "")
        if key in FLAGS:
            if FLAGS[key] not in flags:
                flags.append(FLAGS[key])
            continue
        fraction: Decimal | None = None
        spec_text = token
        if "@" in token:
            left, spec_text = token.split("@", 1)
            m = re.fullmatch(rf"\s*{_NUM}\s*%\s*", left)
            if not m:
                raise TargetError(f"Bad share '{left.strip()}' in '{token}' (expected e.g. 50%@+3%)")
            fraction = D(m.group(1)) / Decimal(100)
            if fraction <= 0:
                raise TargetError(f"Share must be positive in '{token}'")
        levels.append(TakeLevel(fraction=fraction, spec=parse_spec(spec_text)))

    given = sum((lv.fraction for lv in levels if lv.fraction is not None), Decimal(0))
    missing = [i for i, lv in enumerate(levels) if lv.fraction is None]
    if given > Decimal(1):
        raise TargetError(f"Take-profit shares add up to {given * 100:.4g}% (more than 100%)")
    if missing:
        rest = Decimal(1) - given
        if rest <= 0:
            raise TargetError("No share left for take-profits without an explicit share")
        each = rest / len(missing)
        levels = [
            TakeLevel(fraction=each, spec=lv.spec) if lv.fraction is None else lv for lv in levels
        ]
    return levels, flags


def _effective_sign(spec: Spec, role: str) -> int:
    default = 1 if role == "tp" else -1
    sign = spec.sign or default
    if role == "tp" and sign < 0:
        raise TargetError(f"Take-profit '{spec.raw}' points to the loss side")
    if role == "stop" and sign > 0:
        raise TargetError(
            f"Stop '{spec.raw}' points to the profit side; give a plain price for a stop in profit"
        )
    return sign


def resolve_price(
    spec: Spec, ctx: TradeContext, role: str, notional: Decimal | None = None
) -> Decimal:
    """Convert a spec to an (unrounded) price. ``role`` is "tp" or "stop"."""
    if role not in ("tp", "stop"):
        raise TargetError(f"Unknown role '{role}'")
    d = ctx.direction
    entry = ctx.entry
    if entry <= 0:
        raise TargetError("Entry price must be positive")

    if spec.kind in ("trail_atr", "trail_pct"):
        raise TargetError(
            f"'{spec.raw}' is a trailing stop: it has no fixed price and is valid only as a "
            "take-profit tranche"
        )
    if spec.kind == "price":
        price = spec.value
    elif spec.kind == "atr":
        if role != "stop":
            raise TargetError("ATR format is supported for stops only")
        if ctx.atr is None or ctx.atr <= 0:
            raise TargetError("ATR is not available for this instrument/timeframe")
        price = entry - d * spec.value * ctx.atr
    else:
        s = _effective_sign(spec, role)
        if spec.kind == "pct":
            price = entry * (1 + d * s * spec.value)
        elif spec.kind == "roe":
            if ctx.leverage <= 0:
                raise TargetError("Leverage must be positive for %ROE targets")
            price = entry * (1 + d * s * spec.value / ctx.leverage)
        elif spec.kind == "r":
            if role == "stop":
                raise TargetError("A stop cannot be given in R: R is defined by the stop itself")
            if ctx.stop is None:
                raise TargetError("R-multiple targets need a stop")
            price = entry + d * s * spec.value * abs(entry - ctx.stop)
        else:  # usd / dep
            if role == "stop":
                raise TargetError(
                    f"A stop in {'$' if spec.kind == 'usd' else '%dep'} is the risk amount itself: "
                    "pass it as --risk and give the stop as a price, %, %ROE or ATR"
                )
            size = notional if notional is not None else ctx.notional
            if size is None or size <= 0:
                raise TargetError(f"'{spec.raw}' needs the position size")
            usd = spec.value
            if spec.kind == "dep":
                if ctx.equity is None or ctx.equity <= 0:
                    raise TargetError("%dep targets need account equity")
                usd = spec.value * ctx.equity
            price = entry * (1 + d * s * usd / size)

    if price <= 0:
        raise TargetError(f"'{spec.raw}' resolves to a non-positive price")
    return price


def check_side(price: Decimal, ctx: TradeContext, role: str) -> None:
    """Raise if a price sits on the wrong side of the entry for its role."""
    favourable = ctx.direction * (price - ctx.entry)
    if role == "stop" and favourable >= 0:
        if price == ctx.entry:
            raise TargetError("Stop equals entry: the stop distance is zero")
        raise TargetError(
            f"Stop {price} is on the profit side of entry {ctx.entry} for a {ctx.side}"
        )
    if role == "tp" and favourable <= 0:
        raise TargetError(
            f"Take-profit {price} is not on the profit side of entry {ctx.entry} for a {ctx.side}"
        )


def pnl_usd(ctx: TradeContext, price: Decimal, notional: Decimal) -> Decimal:
    return ctx.direction * notional * (price / ctx.entry - 1)


def describe(price: Decimal, ctx: TradeContext, notional: Decimal | None = None) -> dict[str, Decimal | None]:
    """All representations of one price level (gross, before fees)."""
    move = ctx.direction * (price / ctx.entry - 1)
    size = notional if notional is not None else ctx.notional
    usd = move * size if size is not None else None
    return {
        "price": price,
        "pct_price": move * 100,
        "pct_roe": move * ctx.leverage * 100,
        "usd": usd,
        "pct_dep": (usd / ctx.equity * 100) if usd is not None and ctx.equity else None,
        "r": (ctx.direction * (price - ctx.entry) / abs(ctx.entry - ctx.stop))
        if ctx.stop is not None and ctx.stop != ctx.entry
        else None,
    }


# ── rounding helpers ─────────────────────────────────────────────────────────
def round_to_step(value: Decimal, step: Decimal, mode: str = "nearest") -> Decimal:
    """Round to a multiple of ``step`` (tickSz / lotSz). mode: nearest|down|up."""
    if step <= 0:
        raise TargetError("Step must be positive")
    rounding = {"nearest": ROUND_HALF_UP, "down": ROUND_FLOOR, "up": ROUND_CEILING}[mode]
    units = (value / step).to_integral_value(rounding=rounding)
    result = units * step
    exponent = step.as_tuple().exponent
    if isinstance(exponent, int) and exponent < 0:
        result = result.quantize(Decimal(1).scaleb(exponent))
    return result


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Not serializable: {type(obj)}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Convert one TP/SL spec to a price and all its views.")
    p.add_argument("--spec", required=True)
    p.add_argument("--role", choices=["tp", "stop"], default="tp")
    p.add_argument("--side", required=True)
    p.add_argument("--entry", required=True)
    p.add_argument("--stop")
    p.add_argument("--leverage", default="1")
    p.add_argument("--equity")
    p.add_argument("--notional", help="USD notional of the position at entry")
    p.add_argument("--atr")
    p.add_argument("--tick")
    raw = list(sys.argv[1:] if argv is None else argv)
    args = p.parse_args(join_signed_values(raw, ["--spec", "--stop"]))
    try:
        ctx = TradeContext(
            side=normalize_side(args.side),
            entry=D(args.entry),
            leverage=D(args.leverage),
            equity=D(args.equity) if args.equity else None,
            stop=D(args.stop) if args.stop else None,
            notional=D(args.notional) if args.notional else None,
            atr=D(args.atr) if args.atr else None,
        )
        spec = parse_spec(args.spec)
        price = resolve_price(spec, ctx, args.role)
        if args.tick:
            price = round_to_step(price, D(args.tick))
        check_side(price, ctx, args.role)
        out = {"ok": True, "input": spec.raw, "kind": spec.kind, "role": args.role, **describe(price, ctx)}
        code = 0
    except TargetError as exc:
        out, code = {"ok": False, "error": str(exc)}, 1
    print(json.dumps(out, default=_json_default, indent=2))
    return code


def join_signed_values(argv: list[str], flags: list[str]) -> list[str]:
    """argparse rejects ``--stop -2%``; turn it into ``--stop=-2%``."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        cur = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if cur in flags and nxt is not None and nxt.startswith("-") and not nxt.startswith("--"):
            out.append(f"{cur}={nxt}")
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


if __name__ == "__main__":
    sys.exit(main())
