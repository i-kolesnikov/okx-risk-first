from decimal import Decimal

import pytest

from okx_client import OkxClient, OkxError, OkxSafetyError, inst_type_of, is_read_only, replay_name


@pytest.mark.parametrize("inst_id,expected", [
    ("SOL-USDT", "SPOT"), ("SOL-USDT-SWAP", "SWAP"), ("BTC-USD-SWAP", "SWAP"),
    ("BTC-USDT-270326", "FUTURES"), ("SOL-USD-270129-60-P", "OPTION"),
])
def test_inst_type_of(inst_id, expected):
    assert inst_type_of(inst_id) == expected


def test_inst_type_of_rejects_unknown():
    with pytest.raises(OkxError):
        inst_type_of("SOL")


def test_command_line_always_pins_demo():
    line = OkxClient(profile="demo").command_line(["market", "ticker", "SOL-USDT-SWAP"])
    assert line == ["okx", "--profile", "demo", "--demo", "market", "ticker", "SOL-USDT-SWAP", "--json"]


@pytest.mark.parametrize("args", [
    ["swap", "place", "--instId", "SOL-USDT-SWAP", "--side", "buy", "--ordType", "market", "--sz", "1"],
    ["swap", "close", "--instId", "SOL-USDT-SWAP", "--mgnMode", "cross"],
    ["swap", "leverage", "--instId", "SOL-USDT-SWAP", "--lever", "5", "--mgnMode", "cross"],
    ["swap", "algo", "place", "--instId", "SOL-USDT-SWAP"],
    ["swap", "cancel", "SOL-USDT-SWAP", "--ordId", "1"],
    ["spot", "place", "--instId", "SOL-USDT"],
    ["earn", "savings", "purchase"],
])
def test_writes_are_refused_without_allow_write(args, replay_env):
    assert not is_read_only(args)
    with pytest.raises(OkxSafetyError):
        OkxClient().run(args)


@pytest.mark.parametrize("args", [
    ["market", "ticker", "SOL-USDT-SWAP", "--live"],
    ["config", "show"],
    ["auth", "status"],
    ["account", "transfer", "--ccy", "USDT", "--amt", "1", "--from", "18", "--to", "6"],
    ["account", "set-position-mode", "--posMode", "net_mode"],
    ["market", "ticker", "SOL-USDT-SWAP", "--profile", "live"],
])
def test_forbidden_commands_are_refused_even_with_allow_write(args, replay_env):
    with pytest.raises(OkxSafetyError):
        OkxClient().run(args, allow_write=True)


def test_replay_mode_never_writes(replay_env):
    with pytest.raises(OkxSafetyError, match="Replay"):
        OkxClient().run(["swap", "place", "--instId", "SOL-USDT-SWAP"], allow_write=True)


def test_read_commands_and_replay(replay_env):
    client = OkxClient()
    assert is_read_only(["swap", "algo", "orders", "--instId", "SOL-USDT-SWAP"])
    assert replay_name(["market", "candles", "SOL-USDT-SWAP", "--bar", "4H", "--limit", "30"]) == (
        "market_candles_SOL-USDT-SWAP_4H_30.json")
    assert client.instrument("SOL-USDT-SWAP")["ctVal"] == "1"
    assert client.ticker("BTC-USDT-SWAP")["bidPx"] == "47001"
    assert client.leverage("SOL-USDT-SWAP", "cross", pos_side="short") == Decimal("3")
    assert client.leverage("SOL-USDT", "cross") is None
    assert client.account_config()["acctLv"] == "1"
    with pytest.raises(OkxError, match="No recorded response"):
        client.ticker("ETH-USDT-SWAP")


def test_missing_binary_is_reported(monkeypatch):
    monkeypatch.delenv("OKX_RF_REPLAY_DIR", raising=False)
    with pytest.raises(OkxError, match="not found"):
        OkxClient(okx_bin="okx-binary-that-does-not-exist").run(["market", "ticker", "SOL-USDT-SWAP"])


def test_default_profile_omits_flag():
    line = OkxClient().command_line(["account", "balance"])
    assert line == ["okx", "--demo", "account", "balance", "--json"]


def test_bad_profile_name():
    with pytest.raises(OkxSafetyError):
        OkxClient(profile="demo --live")
