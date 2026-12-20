---
name: okx-risk-first
description: "Risk-first execution on OKX: turn a trade idea into an order with hard risk rules (risk first, then entry). Use when the user asks for 'position size', 'how much can I buy with 1% risk', 'risk 1%', 'size my trade', 'stop loss', 'take profit 3R', 'take profit +5%', 'R multiple', 'risk reward', 'move stop to breakeven', 'trailing stop by ATR', 'swing trade plan', 'intraday trade plan', 'liquidation before stop', 'daily loss limit', 'am I allowed to trade', 'hedge my SOL', 'protective put', 'collar', 'daily risk check'; 'размер позиции', 'риск 1%', 'посчитай объём', 'стоп-лосс', 'тейк +5%', 'тейк 3R', 'соотношение риск/прибыль', 'стоп в безубыток', 'трейлинг', 'дневной лимит убытка', 'захеджируй', 'захеджируй мой SOL'; '仓位计算', '风险1%', '止损', '止盈', '盈亏比', '保本止损', '移动止损', '风控', '每日亏损限额', '对冲'. Sizes the position from the money at risk, checks liquidation and account limits, shows a preview and sends the order with an attached stop-loss only after an explicit yes. Do NOT use for plain order placement without risk rules (use okx-cex-trade), market data only (use okx-cex-market), balances and transfers (use okx-cex-portfolio), grid/DCA bots (use okx-cex-bot), or for deposits, withdrawals and API key management (never)."
license: MIT
metadata:
  author: i-kolesnikov
  version: "0.1.0"
  homepage: "https://github.com/i-kolesnikov/okx-risk-first"
  agent:
    requires:
      bins: ["okx", "python3"]
    install:
      - id: npm
        kind: node
        package: "@okx_ai/okx-trade-cli@1.5.3"
        bins: ["okx"]
        label: "Install okx CLI (npm)"
---

# OKX Risk-First Execution

Turns a trade idea into an order with hard risk rules. **Risk first, then entry**: the position
size is derived from the money the user accepts to lose at the stop, never the other way round.
Built for intraday and swing trading, not scalping.

`1R` = distance from entry to stop = the money at risk.

All maths lives in `scripts/`. **You never calculate in your head**: every number you show the
user comes from the JSON a script printed.

## Hard rules

1. **No order without a stop-loss.** The stop is attached to the entry order itself.
2. **No order without an explicit yes.** Run the script without `--confirm`, show the preview,
   wait for a clear yes for *this* order, then re-run the same command with `--confirm`.
   A general "go ahead" given earlier is not a yes for a new order.
3. **Never calculate yourself.** Size, prices, risk, R:R, liquidation: scripts only.
4. **Never touch credentials or money movement.** No reading, printing or editing of
   `~/.okx/config.toml`, no `okx config show`, no API keys in chat, no transfers, no withdrawals.
5. **Demo by default, live only by explicit opt-in.** Without `--live` every call goes to the
   demo account. Live works only when the user has set `[live] enabled = true` in `config.toml`
   themselves **and** the command carries `--live`. Never edit that setting, and never add
   `--live` unless the user asked for the live account in this conversation. See
   [Live mode](#live-mode).
6. **Orders go through the `okx` CLI only**, never through the MCP order tools: only the CLI
   carries the AI Builder Code (`--aiBuilderCode`). The scripts do this for you. Every order
   that opens or closes a position goes through `execute.py` or `close.py`, so each one
   carries the code.
7. **A block is a block.** If a script returns `"blocked": true`, do not send, do not work
   around it. Explain the reasons and the alternatives from the JSON.

## Preflight

```bash
okx --version                      # 1.5.3 or newer
python3 --version                  # 3.10 or newer
okx --demo account balance --json  # credentials work (set up with `okx config init`)
```

If the last command fails, guide the user to `okx config init`. Never accept credentials in chat.
When the user sets up a key, tell them once: Read and Trade permissions only, never Withdraw,
and an IP binding where possible.

The AI Builder Code is read from `config.toml` (`builder_code`) or the env variable
`OKX_AI_BUILDER_CODE`. The user does not type it per order. Without it `execute.py` blocks.

## Skill routing

| Need | Skill |
|---|---|
| Price, candles, instruments, funding | `okx-cex-market` |
| Balance, positions, bills | `okx-cex-portfolio` |
| Plain order, cancel, amend | `okx-cex-trade` |
| Size from risk, R targets, guard limits, risk-checked entry, closing a position, hedge quote | **this skill** |

Positions are closed with `scripts/close.py`, never with a plain `okx ... close`: the script
puts the AI Builder Code on the closing order as well. Cancelling and amending existing orders
is done with `okx-cex-trade` commands (they take no Builder Code), after the user agrees.

## Operation flow

Always in this order. `execute.py` runs steps 1 to 3 itself and prints one preview.

1. **Guard** (`guard.py`): daily loss limit, loss streak pause, open positions, total open risk,
   leverage, averaging down, positions without a stop.
2. **Sizer** (`size.py`): stop, size, targets in every representation, R:R, fees.
3. **Liquidation check** (`liq_check.py`): blocks if liquidation comes before the stop or closer
   than 1.5 stop distances.
4. **Preview**: show the user entry, stop, size, risk in $ and %, each target, R:R, warnings.
5. **Confirmation**: wait for an explicit yes for this order.
6. **Execute** (`execute.py ... --confirm`).
7. **Report**: fill price, stop and take-profits live, `clOrdId`, Builder Code on the order,
   and the follow-ups (break-even move, trailing).

## Quickstart

```bash
# Preview a swing long with the default preset (stop = 1.5 x ATR of 4H)
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long

# The same after the user said yes
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --confirm

# Explicit stop and targets
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --stop=-2% --tp "50%@+5%, 50%@2R" --risk 1%

# Size only, nothing is sent
python3 scripts/size.py --inst BTC-USDT-SWAP --side short --stop=-1.5% --tp 50%roe --leverage 10

# Is a new trade allowed right now?
python3 scripts/guard.py --inst SOL-USDT-SWAP --side long --risk-pct 1 --leverage 3

# Daily risk report
python3 scripts/daily_check.py

# Hedge quote for 50 SOL held on spot (quote only)
python3 scripts/hedge_quote.py --asset SOL --qty 50 --max-drawdown 20% --horizon 30
```

Write values that start with a minus as `--stop=-2%`.

## Command index

| Script | Type | What it does |
|---|---|---|
| `scripts/size.py` | READ | Position size from risk, targets, R:R, fees, warnings |
| `scripts/targets.py` | READ | Convert one target or stop between formats |
| `scripts/guard.py` | READ | Account limits before a new entry |
| `scripts/liq_check.py` | READ | Liquidation price by OKX position tiers vs the stop |
| `scripts/daily_check.py` | READ | Day PnL, what is left of the limits, open risk, missing stops |
| `scripts/hedge_quote.py` | READ | Put, collar and perp-short quotes for a spot holding |
| `scripts/execute.py` | READ | Preview: guard + sizer + liquidation + the exact commands |
| `scripts/execute.py --confirm` | **WRITE** | Sends the previewed orders. Only after an explicit yes |
| `scripts/close.py --inst X` | READ | Preview of closing the position on X: size, PnL, the exact command |
| `scripts/close.py --inst X --confirm` | **WRITE** | Closes at market with the Builder Code and cancels the pending TP/SL/trailing. Only after an explicit yes |

Exit codes: `0` ok, `2` blocked, `1` error. Output is always JSON.

## Presets

Chosen with `--preset`; `swing` is the default. Any value can be overridden per trade with
`--risk`, `--tp`, `--be-after`, `--stop`. Defaults live in `config.toml` under `[presets.*]`.

| Preset | Risk | Take-profits | Stop to break-even | R:R warning |
|---|---|---|---|---|
| `intraday` | 0.75% | 30% @ 2R, 70% @ 4R | after TP1 | below 2 |
| `swing` | 1% | 25% @ 2R, 25% @ 4R, 50% trailing 2.5 x ATR(14, 1D) | after 2R | below 3 |
| `runner` | 0.5% | 20% @ 3R, 80% trailing 3 x ATR(14, 1D) | after TP1 | below 3 |

`--preset none` uses only what the command gives.

## Stops

- Prefer a **structural stop**: a level, a sweep or an extreme, plus a buffer of 0.1 to 0.2 ATR:
  `--stop 59.0 --stop-buffer-atr 0.15`. You propose the level from the chart; the script adds
  the buffer.
- No level: omit `--stop` and the script uses **1.5 x ATR(14)** of the entry timeframe
  (`--atr-bar`, default 4H).
- Warning `stop_inside_noise` if the stop is closer than 0.5 x ATR.
- Stop formats: price `62.5`, price move `-2%`, ROE `-20%roe`, ATR `atr1.5`.
  A stop cannot be given in `$`, `%dep` or `R`: that is the risk itself, pass it as `--risk`.

## Take-profit formats

| Format | Example | Meaning (long; a short mirrors it) |
|---|---|---|
| Price | `62.5` | as is |
| % price move | `+5%` | `entry x (1 + p)` |
| % of deposit | `+3%dep` | profit equal to 3% of equity for this tranche |
| % ROE | `50%roe` | `entry x (1 + p / leverage)` |
| R-multiple | `2R` | `entry + 2 x (entry - stop)` |
| USD | `+$100` | profit of $100 for this tranche |
| Trailing | `trail2.5atr`, `trail3%` | trailing stop, callback 2.5 x ATR(14, 1D) or 3% |

A percent without a suffix is a price move. Several targets: `"25%@2R, 25%@4R, 50%@trail2.5atr"`.

Reverse mode: `--target-profit '$200'` with fixed targets returns the size and the risk that
profit needs; if the risk is above the limit the trade is blocked and alternatives are listed.

## Rules the scripts enforce

| Rule | Default | Result |
|---|---|---|
| Risk per trade | preset; hard maximum 3% | block above 3% |
| R:R to the last take-profit | at least 1.5 | block, lifted only by `--force-rr` |
| R:R below the preset level | 2 or 3 | warning |
| Daily loss | 3% of equity, UTC day | block until the next day |
| Losing trades in a row | 5 | 4 hour pause |
| Open positions | no cap | warning `many_open_positions` when a trade makes more than 5 |
| Total open risk | 5% | block |
| Leverage | above 10x / above 20x | warning / block |
| Adding to a losing position | off | block, `--allow-averaging` only if the user insists |
| Liquidation vs stop | 1.5 stop distances | block |
| Target beyond the nearest strong level (`--levels`) | | warning |
| Target beyond 3 x ATR(14, 1D), intraday | | warning |
| Position without a stop | | flagged, offer to place a stop |
| Risk per trade on the live account | 1% (`live.max_risk_per_trade_pct`) | block above it |
| Live account | off | error unless `[live] enabled = true` and `--live` |

Use `--force-rr` and `--allow-averaging` only when the user asks for it in their own words after
you explained the block.

## Showing the preview

Show, from the JSON only:

- instrument, side, entry type and price, leverage and margin mode;
- stop price, how it was chosen (`stop.basis`), distance in % and in ATR;
- size in contracts and base currency, notional, margin;
- risk in $ and % of equity, including fees;
- each target: share, price, % move, R, net profit; trailing tranches with their callback;
- R:R to the last take-profit, break-even plan;
- every warning and block reason with its message;
- the account: **demo**, or the **LIVE** banner first if `environment` is `live`.

Then ask: "Send this order?" Send only on a clear yes.

## After the fill

`execute.py --confirm` reports `orders[]` (state, average price, `tag` = Builder Code,
`clOrdId` with the `rf` prefix, `stop_attached`) and `follow_up[]`.

- **Break-even**: when the mark price reaches `breakeven.trigger_price`, propose moving the stop
  to `breakeven.new_stop` with the command from `follow_up`. Amend only after the user agrees.
- **Trailing tranche** rejected by the exchange: that part stays under the main stop; trail it
  by hand by amending the stop, with the user's agreement each time.
- Partial fill (post_only / ladder): take-profits are scaled to the filled size.
- **Closing early**: run `close.py --inst <id>` (add `--side long|short` in hedge mode), show the
  preview, and re-run with `--confirm` after a clear yes. The same `--live` rules apply.

## Entry modes

| `--mode` | Behaviour |
|---|---|
| `market` | market order (default) |
| `post_only` | one maker limit at the best bid/ask or `--entry` |
| `ladder` | 2 to 3 maker limits that follow the price (`--ladder-steps`, `--timeout`, `--max-chase-pct`); `--fallback-market` sends the rest at market after the timeout |

## Live mode

Real money. Off by default.

- **Two switches, both the user's.** `[live] enabled = true` in `config.toml` (the user edits
  it; you do not) and `--live` on the command. With only one of them nothing reaches the live
  account: `--live` without the setting is an error, the setting without `--live` stays demo.
- **Use `--live` on every script of the same trade**, including `guard.py`, `daily_check.py`
  and `size.py`, so that limits and equity come from the live account.
- **Every JSON says where it ran**: `"environment": "demo"` or `"environment": "live"` plus a
  `banner`. In live mode start your preview with the banner, in capitals, before any number.
- **Confirmation per order.** Ask "Send this order on the LIVE account with real money?" and
  send only on a clear yes for this exact order, by adding `--confirm`. A yes given for a demo
  order, for an earlier order or "do as you see fit" is not a yes.
- **All guard limits apply**, and the per-trade risk is capped lower:
  `live.max_risk_per_trade_pct` (default 1%). Do not propose `--force-rr` or
  `--allow-averaging` on the live account yourself.
- **Recommend demo first.** If the user has not run the same kind of trade on demo, say so once.
- If the user did not say "live" for this trade, run it on demo.

```bash
python3 scripts/daily_check.py --live
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live            # preview
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live --confirm  # after the yes
```

## Daily check

Run `daily_check.py` at the start of a session and whenever the user asks "how am I doing" or
"can I trade". Report: PnL of the UTC day and what is left of the daily limit, open positions
with their risk to the stop, total open risk against the limit, loss-streak status, and the
`actions` list. A position without a stop comes first: propose a stop for it.

## Hedging a spot holding

`hedge_quote.py` compares a protective put, a collar and a perp short: cost in $ and % per
year, break-even, maximum loss, upside given up, funding. It only quotes. Show every variant
with its liquidity warnings (`wide_spread`, `no_quotes`, `no_volume`, `thin_book`) and let the
user choose; details in [`references/hedge-playbook.md`](references/hedge-playbook.md).

## Edge cases

- **Account in Spot mode** (`account_spot_mode`): swaps cannot be traded; the user switches the
  account mode in the OKX UI. Do not change account settings yourself.
- **Leverage change**: if `--leverage` differs from the exchange setting, the first command of
  the preview is `set_leverage`. Point it out explicitly before asking for the yes.
- **Size below minimum** (`below_min_size`): the risk budget is too small for this stop; show
  `min_risk_usd` and let the user decide.
- **Position tiers unavailable** (`tiers_fallback`): a conservative estimate is used; say so.
- **Cross margin with several positions**: the liquidation figure assumes one position; other
  positions bring liquidation closer. Say so.
- **Hedge mode vs net mode**: handled by the scripts (`--posSide` or `--reduceOnly`).
- **Inverse contracts** (e.g. BTC-USD-SWAP): supported; money figures are valued in USD.
- **Spot**: long only, no leverage, no trailing tranches.
- **An order failed mid-way**: never re-run `--confirm` blindly. Read `errors[]`, check
  `okx --demo account positions`, report, and ask.

## References

- [`references/sizing.md`](references/sizing.md): formulas for spot, linear and inverse contracts.
- [`references/guard-rules.md`](references/guard-rules.md): every limit and how its state is computed.
- [`references/hedge-playbook.md`](references/hedge-playbook.md): put, collar and perp hedge, linear and inverse options.

## Disclaimer

Unofficial project: not affiliated with, endorsed by or sponsored by OKX. The user trades on
their own verified OKX account and must be 18 or older, not a resident of the United States or
of another location OKX lists as restricted, and not on a sanctions list. If the user says they
do not meet these conditions, do not place orders for them.

This is a risk-management tool, not financial advice. It does not predict the market and does
not guarantee profit. Stops can slip, exchanges can fail, and the user alone decides on and is
responsible for every trade.
