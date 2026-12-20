# Hedge playbook

`scripts/hedge_quote.py` quotes three ways to protect a spot holding. It is read-only: it never
places an order. Placing a hedge is a separate, explicitly confirmed step.

```bash
python3 scripts/hedge_quote.py --asset SOL --qty 50 --max-drawdown 20% --horizon 30
```

Inputs: the coin and amount held on spot, the drawdown the user tolerates, the horizon in days.
Optional: `--cap 25%` (upside the user agrees to give up in a collar, default = the drawdown),
`--perp-leverage 3`, `--uly SOL-USD`.

## The three variants

| | Protective put | Collar | Perp short |
|---|---|---|---|
| What | buy a put | buy the put, sell a call | short the USDT perpetual |
| Downside | floor at the put strike | floor at the put strike | value locked |
| Upside | kept, less the premium | capped at the call strike | given up completely |
| Cost | premium, known upfront | net premium, can be a credit | fees, plus or minus funding |
| Margin | none (long option) | the short call needs margin | margin for the short |
| Fits | "insure it, keep the upside" | "cheap protection, I would sell higher anyway" | "pause exposure for a while" |

## How the script chooses

- **Expiry**: the nearest one that covers the horizon. If none does, the latest listed expiry is
  used and `expiry_before_horizon` says the protection has to be rolled.
- **Put strike**: the lowest strike at or above `spot x (1 - drawdown)`, so the loss before the
  premium stays within the limit. If premium pushes the total above the limit the variant
  carries `drawdown_above_limit_after_premium`.
- **Call strike** (collar): the strike nearest to `spot x (1 + cap)`.
- **Size**: `qty / (ctVal x ctMult)` contracts, rounded down to `lotSz`. The remainder is
  reported as `partly_unhedged`.
- **Prices**: a buy is priced at the ask, a sell at the bid. If the book is empty the OKX mark
  price is used (or Black-76 from the mark volatility) and the leg carries `no_quotes`.

## Linear and inverse options

One contract covers `ctVal x ctMult` coins in both cases.

| | Linear (USD-margined, e.g. `SOL-USD_UM-...`) | Inverse (coin-margined, e.g. `BTC-USD-...`) |
|---|---|---|
| Detected by | `ctType = linear` or `settleCcy` in USD / USDT / USDC | otherwise |
| Premium quote | USD per coin | coin per coin |
| Premium in USD | `price x coins` | `price x coins x spot` |
| Put payoff in USD | `max(K - S, 0) x coins` | the same, paid in the coin |

## Numbers in each variant

- `cost_usd`, `cost_pct` of the position value, `cost_pct_annualized = cost_pct x 365 / days`.
- `breakeven_price`: spot plus the (net) premium per coin.
- `max_loss_usd`: `(spot - put strike) x hedged qty + net premium`.
- Collar: `max_gain_usd = (call strike - spot) x hedged qty - net premium`, `upside_given_up`.
- Perp: `funding` (current and average rate, expected amount over the horizon, who receives
  it), `fees_usd`, `locked_price`, `approx_liquidation_price` of the short.

Option trading fees are not included in the option variants.

## Liquidity warnings

SOL options on OKX exist but are thin. Always read the warnings to the user.

| Code | Meaning |
|---|---|
| `wide_spread` | bid/ask spread above 10%: use limit orders, expect a worse fill |
| `no_quotes` | nothing on the needed side of the book: the quote is theoretical |
| `no_volume` | no trades in 24 hours |
| `thin_book` | best price holds fewer contracts than needed |
| `short_call_needs_margin` | the collar's sold call is covered only while the spot is held |
| `short_can_be_liquidated` | the perp short needs margin if the price rises |
| `funding_is_variable` | funding is an estimate and can change sign |
| `full_delta_hedge` | a perp short is tighter than the drawdown the user allowed |

## Talking it through with the user

1. Show all variants side by side: cost in $ and % per year, floor, break-even, maximum loss,
   what is given up.
2. Read out every warning. With `no_quotes` say plainly that the hedge may not be executable
   at the quoted price.
3. Do not pick for the user. If asked, explain the trade-off, not a recommendation.
4. Placing any variant is a new order: preview, explicit yes, then the order through the `okx`
   CLI with the Builder Code. Option orders are placed with `okx-cex-trade` commands
   (`okx option place ... --aiBuilderCode <code>`); a perp hedge can go through
   `execute.py` only if it has a stop, otherwise through `okx-cex-trade` with the user's
   explicit decision to run it without one.
