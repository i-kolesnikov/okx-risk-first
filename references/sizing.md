# Sizing formulas

Everything below is implemented in `scripts/size.py` and `scripts/targets.py`. The agent never
applies these formulas by hand; this file explains what the scripts do.

`1R` = distance from entry to stop = the money at risk.

## Instrument data

`ctVal`, `ctValCcy`, `ctType`, `lotSz`, `minSz`, `tickSz` always come from
`okx market instruments`. Nothing is hard-coded. Fee rates come from `okx account fees`
(matched to the instrument by fee group), leverage from `okx swap leverage`.

## One model for every contract type

The position is expressed as **USD notional at entry**, `N`:

| Type | Example | Notional of `sz` at entry price `P` | Base quantity |
|---|---|---|---|
| Spot | SOL-USDT | `sz x P` (`sz` in base currency) | `sz` |
| Linear swap / futures | SOL-USDT-SWAP, `ctVal = 1 SOL` | `sz x ctVal x P` | `sz x ctVal` |
| Inverse swap / futures | BTC-USD-SWAP, `ctVal = 100 USD` | `sz x ctVal` | `sz x ctVal / P` |

With `d = +1` for a long and `-1` for a short:

```
pnl_usd(exit) = d x N x (exit / entry - 1)
```

For linear contracts and spot this is exact. For inverse contracts the PnL is paid in the coin:
`d x N x (1/entry - 1/exit)` coins; valued at the exit price it equals the same formula.

## Size from risk

```
budget         = equity x risk_pct                    (or a fixed $ amount)
stop_move      = |stop / entry - 1|
loss_per_N     = stop_move + fee_in + k x fee_out
N              = budget / loss_per_N
sz             = floor_to_lotSz( N converted to contracts )
```

- `fee_in` is the taker rate for market and plain limit entries and the maker rate for
  `post_only`; `fee_out` is the taker rate (stops and trigger take-profits execute at market).
- `k` scales the exit fee to the exit price: `stop/entry` for linear, `1` for inverse.
- The size is rounded **down** to `lotSz`, so the real risk never exceeds the budget.
- `sz < minSz` blocks the trade and reports the smallest risk that fits the stop.
- Equity: in Spot / Futures mode (`acctLv` 1, 2) the balance of the settlement currency;
  in multi-currency / portfolio margin (`acctLv` 3, 4) the total equity in USD.

Risk shown to the user: `N x stop_move` (price loss) plus `N x (fee_in + k x fee_out)` (fees).

## Targets

| Format | Long | Notes |
|---|---|---|
| Price `62.5` | as is | |
| `+5%` | `entry x (1 + p)` | a bare percent is a price move |
| `+3%dep` | `entry x (1 + equity x p / N_i)` | `N_i` is the notional of that tranche |
| `50%roe` | `entry x (1 + p / leverage)` | as shown in the OKX UI |
| `2R` | `entry + k x (entry - stop)` | |
| `+$100` | `entry x (1 + usd / N_i)` | |
| `atr1.5` (stop only) | `entry - 1.5 x ATR(14)` | ATR of `--atr-bar` |
| `trail2.5atr` (tranche only) | trailing stop, callback `2.5 x ATR(14, 1D)` | fixed at entry |

For a short every sign flips. Prices are rounded to `tickSz`.

ATR is Wilder's ATR(14) computed from `okx market candles` on confirmed candles only.

Every fixed target is reported in all representations: price, % of price, % ROE, $, % of
deposit and R, plus its fee and net profit.

## Reverse mode

Given a wanted net profit `T`:

```
gain_per_N = sum_i share_i x (|tp_i / entry - 1| - k_i x fee_out) - fee_in
N          = T / gain_per_N          (rounded up to lotSz)
risk       = N x loss_per_N
```

If `risk` is above the budget the trade is blocked with three alternatives: the size that fits
the limit (and the profit it gives), a further target, a tighter stop.

## R:R

- `rr.to_last_tp`: R of the furthest fixed take-profit. Below 1.5 the trade is blocked
  (`--force-rr` turns the block into a warning); below the preset level it is a warning.
- `rr.gross` / `rr.net`: size-weighted R of the fixed take-profits before and after fees,
  against their share of the risk. Trailing tranches have no fixed price and are excluded.

## Stops

- Structural: `--stop <level> --stop-buffer-atr 0.15` gives `level -/+ 0.15 x ATR`.
- Default: `1.5 x ATR(14)` of the entry timeframe.
- Warning when the stop is closer than `0.5 x ATR` or when fees take most of the risk budget.

## Break-even

`be_after = tp1 | <k>R | off`. The plan gives the trigger price and the new stop
`entry x (1 +/- (fee_in + fee_out))`, i.e. entry plus the fees already paid and to be paid.
The move is proposed to the user when the trigger is reached; it is not automatic.

## Liquidation (`scripts/liq_check.py`)

With maintenance margin ratio `m` from the OKX position tier of this size, taker fee `f` and
leverage `L` (isolated: the position leverage; cross: `notional / equity`):

| | Long | Short |
|---|---|---|
| Linear | `entry x (1 - 1/L) / (1 - m - f)` | `entry x (1 + 1/L) / (1 + m + f)` |
| Inverse | `entry x (1 + m + f) / (1 + 1/L)` | `entry x (1 - m - f) / (1 - 1/L)` |

The entry to liquidation distance is cut by a 10% safety buffer. The trade is blocked when
liquidation comes before the stop or closer than 1.5 stop distances; the script reports the
highest leverage that passes. Tiers come from the public endpoint
`/api/v5/public/position-tiers`; if it is unreachable a conservative `m = 0.5 / L` is used and
the result carries a `tiers_fallback` warning. Cross margin is computed as if this were the only
position: other positions bring liquidation closer.
