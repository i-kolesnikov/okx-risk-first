# okx-risk-first

**English** | [Русский](README.ru.md) | [中文](README.zh.md)

Risk-First Execution skill for the [OKX Agent Trade Kit](https://github.com/okx/agent-trade-kit).
It turns a trade idea into an order with hard risk rules: **risk first, then entry**.
You say how much you accept to lose; the skill derives the position size, checks liquidation and
account limits, shows a preview and sends the order with an attached stop-loss only after your yes.

Built for intraday and swing trading, not scalping. `1R` = distance from entry to stop = the money at risk.

> **Unofficial project.** Not affiliated with, endorsed by or sponsored by OKX. "OKX" is a
> trademark of its owner and is used here only to name the exchange the tool works with.

> Demo account by default; live trading is an explicit opt-in, see [Live mode](#live-mode). Not financial advice, see the [disclaimer](#disclaimer).

![Sizer output on recorded demo-account data](assets/demo-preview.png)

## What it does

| Script | Purpose |
|---|---|
| `scripts/size.py` | Position size from risk, targets in every format, R:R, fees |
| `scripts/targets.py` | Converts a take-profit or stop between formats |
| `scripts/liq_check.py` | Liquidation price by OKX position tiers against the stop |
| `scripts/guard.py` | Account limits before a new entry |
| `scripts/execute.py` | Preview, then entry with stop-loss and take-profits after `--confirm` |
| `scripts/close.py` | Closes a position at market with the Builder Code, after `--confirm` |
| `scripts/daily_check.py` | Daily risk report |
| `scripts/hedge_quote.py` | Put, collar and perp-short quotes for a spot holding |
| `scripts/okx_client.py` | The single wrapper around the `okx` CLI |

Every script takes CLI arguments and prints JSON. Exit codes: `0` ok, `2` blocked, `1` error.
The agent never calculates on its own: every number comes from a script.

## Requirements

- Python 3.10+ (standard library only; `pytest` for the tests)
- `okx` CLI 1.5.3+: `npm install -g @okx_ai/okx-trade-cli`
- An OKX demo account in Futures mode, with credentials set up by `okx config init`
- Your AI Builder Code from <https://www.okx.com/agent-tradekit/builder>
- An API key with **Read** and **Trade** permissions only. Never enable **Withdraw** for a key
  used by an agent, and bind the key to your IP address where you can.
- You meet the [eligibility](#eligibility) conditions.

## Install

```bash
git clone https://github.com/i-kolesnikov/okx-risk-first.git
cd okx-risk-first
cp config.example.toml config.toml      # git-ignored
okx --demo account balance --json       # check that the CLI is logged in
```

Put your Builder Code into `config.toml` (`builder_code = "..."`) or export
`OKX_AI_BUILDER_CODE`. It is sent with every order as `--aiBuilderCode`; without it the
executor refuses to send. To use it as an agent skill, place the folder in your agent's skills
directory (for Claude Code: `~/.claude/skills/okx-risk-first`).

API keys never enter this repository or `config.toml`. They live only in the `okx` CLI, and the
skill never reads that file.

## Quick start

```bash
# Preview a swing long with the default preset (stop = 1.5 x ATR(14) of 4H). Nothing is sent.
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long

# The same order after you approved the preview
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --confirm

# Explicit stop, targets and risk
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long \
  --stop=-2% --tp "50%@+5%, 50%@2R" --risk 1%

# Size only
python3 scripts/size.py --inst BTC-USDT-SWAP --side short --stop=-1.5% --tp 50%roe --leverage 10

# Reverse mode: which size and risk does a $200 profit need?
python3 scripts/size.py --inst SOL-USDT-SWAP --side long --stop=-2% --tp +5% --target-profit '$200'

# Is a new trade allowed right now?
python3 scripts/guard.py --inst SOL-USDT-SWAP --side long --risk-pct 1 --leverage 3

# Daily risk report
python3 scripts/daily_check.py

# Close a position at market (preview first, then --confirm)
python3 scripts/close.py --inst SOL-USDT-SWAP

# Hedge quote for 50 SOL on spot, tolerated drawdown 20%, 30 days
python3 scripts/hedge_quote.py --asset SOL --qty 50 --max-drawdown 20% --horizon 30
```

Values that start with a minus are written as `--stop=-2%`.

Talking to an agent, the same looks like: "Long SOL, risk 1%, stop under 58.6, take half at 2R",
"How much BTC can I short with a 1.5% stop?", "Am I allowed to trade today?", "Hedge my 50 SOL".

## Presets

| Preset | Risk | Take-profits | Stop to break-even | R:R warning |
|---|---|---|---|---|
| `intraday` | 0.75% | 30% @ 2R, 70% @ 4R | after TP1 | below 2 |
| `swing` (default) | 1% | 25% @ 2R, 25% @ 4R, 50% trailing 2.5 x ATR(14, 1D) | after 2R | below 3 |
| `runner` | 0.5% | 20% @ 3R, 80% trailing 3 x ATR(14, 1D) | after TP1 | below 3 |

Choose with `--preset`; override any value with `--risk`, `--tp`, `--be-after`, `--stop`.
Edit the defaults in `config.toml`.

## Stops and targets

- Stop: a price (`59.0`, optionally `--stop-buffer-atr 0.15` for a structural level), a price
  move (`-2%`), ROE (`-20%roe`) or ATR (`atr1.5`). Without `--stop` the script uses
  1.5 x ATR(14) of the entry timeframe.
- Take-profit: price `62.5`, price move `+5%`, share of deposit `+3%dep`, ROE `50%roe`,
  R-multiple `2R`, money `+$100`, trailing `trail2.5atr` or `trail3%`.
- Several targets: `"25%@2R, 25%@4R, 50%@trail2.5atr"`.

## Rules the scripts enforce

| Rule | Default | Result |
|---|---|---|
| Stop-loss | always | no order without it; attached to the entry |
| Risk per trade | preset, hard maximum 3% | block |
| R:R to the last take-profit | at least 1.5 | block (`--force-rr` lifts it) |
| Daily loss | 3% of equity, UTC day | block until the next day |
| Losing trades in a row | 5 | 4 hour pause |
| Open positions | no cap | warning above 5 |
| Total open risk | 5% | block |
| Leverage | above 10x / above 20x | warning / block |
| Adding to a losing position | off | block |
| Liquidation vs stop | closer than 1.5 stop distances | block |
| Confirmation | every order | nothing is sent without `--confirm` |
| Live account | off | needs `[live] enabled = true` and `--live`; risk cap 1% per trade |

Formulas and details: [references/sizing.md](references/sizing.md),
[references/guard-rules.md](references/guard-rules.md),
[references/hedge-playbook.md](references/hedge-playbook.md). Agent instructions: [SKILL.md](SKILL.md).

## Live mode

Off by default. Every command goes to the demo account unless **both** are true: `config.toml`
has `[live] enabled = true` and the command carries `--live`. `--live` without the setting is an
error; the setting without `--live` stays on demo.

```toml
[live]
enabled = true                    # you set this yourself
profile = ""                      # okx CLI profile with the live keys; empty = default
max_risk_per_trade_pct = 1.0
```

```bash
python3 scripts/daily_check.py --live
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live            # preview
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live --confirm  # send
```

- Every JSON output names its account (`"environment": "demo"` or `"live"`); live previews start
  with a `LIVE ACCOUNT. REAL MONEY.` banner.
- Every order still needs its own confirmation (`--confirm`), and all guard limits apply.
- Per-trade risk on the live account is capped by `live.max_risk_per_trade_pct` (default 1%).
- Live mode is covered by tests with a simulated exchange only. It has **not** been run against
  a real live account by the author. Run your setup on demo first and start small.

## Verified on the OKX demo account

Three trades went through the full cycle on 2026-12-20: preview, confirmation, entry, attached
stop, take-profits, read-back from the exchange. Every order carried a Builder Code in
`tag` and a client id with the `rf` prefix.

| # | Trade | Fill | Stop | Exits |
|---|---|---|---|---|
| 1 | Long 39.7 SOL-USDT-SWAP, risk 1%, 3x | 59.80 | 58.60 (mark) | 19.85 @ 62.79, 19.85 @ 62.20 |
| 2 | Short 6.69 BTC-USDT-SWAP, risk 1%, 10x | 46794.11 | 47497.43 | 6.69 @ 44455.73 (50% ROE) |
| 3 | Long 7.21 ETH-USDT-SWAP, `swing`, 3x | 1544.25 | 1476.45 | 1.8 @ 1680.3 (2R), 1.8 @ 1816.2 (4R), 3.61 trailing, callback 268.82 |

## Tests

```bash
python3 -m pip install pytest
python3 -m pytest -q
```

The tests never touch the network: they replay sanitized responses recorded from a demo
account (`tests/fixtures/`).

## Limitations

- Live mode has not been exercised on a real account, only in tests with a simulated exchange.
- The move to break-even is not automatic. The script prints the trigger price and the command;
  the stop is amended after you agree.
- `hedge_quote.py` only quotes, it does not place option orders. Option fees are not included.
  On the demo account the option book is often empty, so quotes fall back to the mark price and
  carry a warning.
- The cross-margin liquidation estimate assumes a single position.
- A stop-loss attached to the entry gets no client id of its own (a CLI limitation); the entry,
  the take-profits and the trailing order do.

## Eligibility

You use this tool with your own OKX account and your own API key; the project never holds
accounts, funds or keys for anyone. Use it only if all of this is true:

- you are at least 18 years old;
- you have your own verified OKX account and accepted the OKX Terms of Service;
- you are not a resident of the United States or of any other location that OKX lists as
  restricted, and OKX services are legal for you where you live;
- you are not on any sanctions list.

Derivatives are not available in every country. Checking that is your responsibility.

## Disclaimer

This is an independent open-source project, not an OKX product. It is a risk-management tool,
not financial advice. It does not predict the market and does
not guarantee profit. Stops can slip and exchanges can fail. You alone decide on and are
responsible for every trade.

## License

[MIT](LICENSE)
