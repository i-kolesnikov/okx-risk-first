from decimal import Decimal as Dec

import pytest

import targets
from targets import (
    TargetError, TradeContext, check_side, describe, parse_spec, parse_take_profits,
    resolve_price, round_to_step,
)

LONG = TradeContext(side="long", entry=Dec("100"), leverage=Dec("10"), equity=Dec("5000"),
                    stop=Dec("98"), notional=Dec("2000"), atr=Dec("4"))
SHORT = TradeContext(side="short", entry=Dec("100"), leverage=Dec("10"), equity=Dec("5000"),
                     stop=Dec("102"), notional=Dec("2000"), atr=Dec("4"))


@pytest.mark.parametrize("text,kind,value,sign", [
    ("62.5", "price", "62.5", 0),
    ("+5%", "pct", "0.05", 1),
    ("-2%", "pct", "0.02", -1),
    ("5%", "pct", "0.05", 0),
    ("+3%dep", "dep", "0.03", 1),
    ("3% DEP", "dep", "0.03", 0),
    ("50%roe", "roe", "0.5", 0),
    ("-20%ROE", "roe", "0.2", -1),
    ("2R", "r", "2", 0),
    ("-1R", "r", "1", -1),
    ("+2.5r", "r", "2.5", 1),
    ("+$100", "usd", "100", 1),
    ("-$50", "usd", "50", -1),
    ("100usd", "usd", "100", 0),
    ("atr1.5", "atr", "1.5", 0),
    ("1.5atr", "atr", "1.5", 0),
    ("ATR*2", "atr", "2", 0),
])
def test_parse_spec_formats(text, kind, value, sign):
    spec = parse_spec(text)
    assert (spec.kind, spec.value, spec.sign) == (kind, Dec(value), sign)


@pytest.mark.parametrize("text", ["", "abc", "+62.5", "5%%", "2RR", "$", "%", "0", "atr"])
def test_parse_spec_rejects_garbage(text):
    with pytest.raises(TargetError):
        parse_spec(text)


@pytest.mark.parametrize("text,long_px,short_px", [
    ("110", "110", None),             # absolute price, as is
    ("+5%", "105", "95"),             # % of price
    ("5%", "105", "95"),              # bare percent = price move
    ("+3%dep", "107.5", "92.5"),      # 3% of 5000 = 150 on 2000 notional -> 7.5%
    ("50%roe", "105", "95"),          # 50% / 10x = 5%
    ("2R", "104", "96"),              # 2 * |100-98|
    ("+$100", "105", "95"),           # 100 / (2000/100) = 5 per unit
])
def test_take_profit_prices_long_and_short(text, long_px, short_px):
    spec = parse_spec(text)
    assert resolve_price(spec, LONG, "tp") == Dec(long_px)
    if short_px is not None:
        assert resolve_price(spec, SHORT, "tp") == Dec(short_px)


@pytest.mark.parametrize("text,long_px,short_px", [
    ("-2%", "98", "102"),
    ("2%", "98", "102"),              # unsigned stop goes to the loss side
    ("-20%roe", "98", "102"),
    ("atr1.5", "94", "106"),
])
def test_stop_prices_long_and_short(text, long_px, short_px):
    spec = parse_spec(text)
    base_long = TradeContext(side="long", entry=Dec("100"), leverage=Dec("10"), atr=Dec("4"))
    base_short = TradeContext(side="short", entry=Dec("100"), leverage=Dec("10"), atr=Dec("4"))
    assert resolve_price(spec, base_long, "stop") == Dec(long_px)
    assert resolve_price(spec, base_short, "stop") == Dec(short_px)


def test_role_and_sign_conflicts():
    with pytest.raises(TargetError, match="loss side"):
        resolve_price(parse_spec("-5%"), LONG, "tp")
    with pytest.raises(TargetError, match="profit side"):
        resolve_price(parse_spec("+2%"), LONG, "stop")
    with pytest.raises(TargetError, match="cannot be given in R"):
        resolve_price(parse_spec("-1R"), LONG, "stop")
    with pytest.raises(TargetError, match="stops only"):
        resolve_price(parse_spec("atr2"), LONG, "tp")
    with pytest.raises(TargetError, match="risk amount"):
        resolve_price(parse_spec("-$50"), LONG, "stop")


def test_missing_context_is_reported():
    bare = TradeContext(side="long", entry=Dec("100"))
    with pytest.raises(TargetError, match="need a stop"):
        resolve_price(parse_spec("2R"), bare, "tp")
    with pytest.raises(TargetError, match="position size"):
        resolve_price(parse_spec("+$100"), bare, "tp")
    with pytest.raises(TargetError, match="ATR is not available"):
        resolve_price(parse_spec("atr1"), bare, "stop")
    with pytest.raises(TargetError, match="equity"):
        resolve_price(parse_spec("+1%dep"), TradeContext("long", Dec("100"), notional=Dec("10")), "tp")


def test_check_side():
    check_side(Dec("98"), LONG, "stop")
    check_side(Dec("102"), SHORT, "stop")
    with pytest.raises(TargetError, match="zero"):
        check_side(Dec("100"), LONG, "stop")
    with pytest.raises(TargetError):
        check_side(Dec("101"), LONG, "stop")
    with pytest.raises(TargetError):
        check_side(Dec("99"), LONG, "tp")
    with pytest.raises(TargetError):
        check_side(Dec("101"), SHORT, "tp")


@pytest.mark.parametrize("ctx", [LONG, SHORT])
@pytest.mark.parametrize("text,key,expected", [
    ("+5%", "pct_price", "5"),
    ("50%roe", "pct_roe", "50"),
    ("3R", "r", "3"),
    ("+$100", "usd", "100"),
    ("+3%dep", "pct_dep", "3"),
])
def test_describe_round_trips_every_format(ctx, text, key, expected):
    price = resolve_price(parse_spec(text), ctx, "tp")
    assert describe(price, ctx)[key] == Dec(expected)


def test_describe_stop_is_minus_one_r():
    view = describe(LONG.stop, LONG)
    assert view["r"] == Dec("-1")
    assert view["pct_price"] == Dec("-2")
    assert view["pct_roe"] == Dec("-20")
    assert view["usd"] == Dec("-40")
    assert view["pct_dep"] == Dec("-0.8")


def test_parse_take_profits_with_shares_and_flag():
    levels, flags = parse_take_profits("50%@+3%, 50%@3R, move_sl_to_be_after_tp1")
    assert [(lv.fraction, lv.spec.kind) for lv in levels] == [(Dec("0.5"), "pct"), (Dec("0.5"), "r")]
    assert flags == ["move_sl_to_be_after_tp1"]


def test_parse_take_profits_equal_split_and_remainder():
    levels, _ = parse_take_profits("+3%, 2R, 3R, 110")
    assert [lv.fraction for lv in levels] == [Dec("0.25")] * 4
    levels, _ = parse_take_profits("40%@+3%, 2R, 3R")
    assert [lv.fraction for lv in levels] == [Dec("0.4"), Dec("0.3"), Dec("0.3")]
    levels, _ = parse_take_profits("30%@2R")       # the rest is a runner
    assert levels[0].fraction == Dec("0.3")
    assert parse_take_profits(None) == ([], [])


def test_parse_take_profits_errors():
    with pytest.raises(TargetError, match="more than 100%"):
        parse_take_profits("60%@+3%, 60%@2R")
    with pytest.raises(TargetError, match="Bad share"):
        parse_take_profits("half@+3%")
    with pytest.raises(TargetError, match="No share left"):
        parse_take_profits("100%@+3%, 2R")


def test_round_to_step():
    assert round_to_step(Dec("60.0838"), Dec("0.01")) == Dec("60.08")
    assert round_to_step(Dec("60.085"), Dec("0.01")) == Dec("60.09")
    assert round_to_step(Dec("47001.16"), Dec("0.1")) == Dec("47001.2")
    assert round_to_step(Dec("38.739"), Dec("0.01"), "down") == Dec("38.73")
    assert round_to_step(Dec("38.731"), Dec("0.01"), "up") == Dec("38.74")
    assert round_to_step(Dec("7.9"), Dec("1"), "down") == Dec("7")
    assert str(round_to_step(Dec("1.23456789"), Dec("0.000001"), "down")) == "1.234567"


def test_cli_accepts_signed_values(capsys):
    code = targets.main(["--side", "short", "--entry", "100", "--stop", "102", "--leverage", "10",
                         "--role", "tp", "--spec", "+5%", "--tick", "0.1"])
    out = capsys.readouterr().out
    assert code == 0 and '"price": 95.0' in out and '"r": 2.5' in out
    code = targets.main(["--side", "long", "--entry", "100", "--role", "stop", "--spec", "-2%"])
    assert code == 0 and '"price": 98.0' in capsys.readouterr().out
    code = targets.main(["--side", "long", "--entry", "100", "--role", "tp", "--spec", "-2%"])
    assert code == 1 and '"ok": false' in capsys.readouterr().out
