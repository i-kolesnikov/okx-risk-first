"""Shared fixtures. Tests never touch the network: they replay recorded demo responses."""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT / "scripts"))

from size import Instrument, Market, fee_rates, wilder_atr  # noqa: E402


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_market(inst_file: str, fee_file: str, *, bid: str, ask: str, equity: str = "5000",
                leverage: str = "3", candles: str | None = None, **extra) -> Market:
    row = load(inst_file)[0]
    maker, taker = fee_rates(load(fee_file)[0], row)
    atr_daily = wilder_atr(load(candles)) if candles else None
    return Market(
        instrument=Instrument.from_api(row), bid=Decimal(bid), ask=Decimal(ask),
        last=Decimal(bid), maker=maker, taker=taker, equity=Decimal(equity),
        leverage=Decimal(leverage), atr_daily=atr_daily, **extra,
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Position tiers that are not recorded fall back locally instead of calling OKX."""
    monkeypatch.setenv("OKX_RF_PUBLIC_API", "http://127.0.0.1:9")


@pytest.fixture
def replay_env(monkeypatch):
    monkeypatch.setenv("OKX_RF_REPLAY_DIR", str(FIXTURES))
    return FIXTURES


@pytest.fixture
def sol():
    t = load("market_ticker_SOL-USDT-SWAP.json")[0]
    return make_market("market_instruments_SWAP_SOL-USDT-SWAP.json", "account_fees_SWAP.json",
                       bid=t["bidPx"], ask=t["askPx"],
                       candles="market_candles_SOL-USDT-SWAP_1Dutc_30.json")


@pytest.fixture
def btc():
    t = load("market_ticker_BTC-USDT-SWAP.json")[0]
    return make_market("market_instruments_SWAP_BTC-USDT-SWAP.json", "account_fees_SWAP.json",
                       bid=t["bidPx"], ask=t["askPx"],
                       candles="market_candles_BTC-USDT-SWAP_1Dutc_30.json")


@pytest.fixture
def btc_inverse():
    return make_market("market_instruments_SWAP_BTC-USD-SWAP.json", "account_fees_SWAP.json",
                       bid="47000", ask="47000.1", equity="10000", leverage="5")


@pytest.fixture
def sol_spot():
    return make_market("market_instruments_SPOT_SOL-USDT.json", "account_fees_SPOT.json",
                       bid="61.30", ask="61.31", leverage="1")
