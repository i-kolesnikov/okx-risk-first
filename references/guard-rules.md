# Guard rules

`scripts/guard.py` runs before every entry (and inside `execute.py`). Its state is computed
from the exchange on every call; there is no local database.

| Data | Command |
|---|---|
| Open positions | `okx account positions` |
| Closed positions | `okx account positions-history --instType SWAP` / `FUTURES` |
| Stops of open positions | `okx swap algo orders`, `okx futures algo orders` |
| Equity | `okx account balance` |

## Limits

All defaults live in `config.toml` under `[risk]`.

| Rule | Default | How it is measured | Result |
|---|---|---|---|
| Risk per trade | preset (0.5 to 1%) | risk of the new trade including fees | block above `max_risk_per_trade_pct` |
| Hard cap per trade | 3% | cannot be raised in the config | block |
| Daily loss | 3% of equity | realized PnL of positions closed today (UTC) plus unrealized PnL of open ones | block new entries until 00:00 UTC |
| Loss streak | 5 losing trades in a row | most recent closed positions, newest first | pause for 4 hours after the last loss |
| Open positions | no cap, note above 5 (`open_positions_warn`) | distinct instrument and side | warning `many_open_positions` when the new trade makes more than 5; never a block |
| Total open risk | 5% | sum of risk to stop of every open position plus the new trade | block |
| Leverage | 10x / 20x | planned leverage of the new trade | warning / block |
| Averaging down | off | new trade adds to a position with negative unrealized PnL | block unless `--allow-averaging` |
| R:R to the last take-profit | 1.5 | checked by the sizer | block unless `--force-rr` |

## Risk of an open position

- With a stop: `notional x |stop / avgPx - 1|`. A stop in profit counts as zero risk.
- Without a stop: the position margin is counted as its risk, the position is flagged
  (`position_without_stop`) and the skill offers to place a stop.

## What a block means

A blocked result has `"blocked": true`, exit code 2 and a `block_reasons` list with a code and a
plain message. The agent does not send the order and does not look for a way around the rule.
Limits are there for the bad days: the daily limit and the loss-streak pause exist precisely
for the moments when the user wants to override them.

Overrides exist for two rules only, and only when the user asks in their own words after the
block was explained: `--force-rr` and `--allow-averaging`. The daily loss limit, the pause, the
hard cap, the position count, the total risk and the leverage block have no override flag;
they change only through `config.toml`.

## Codes

Blocks: `daily_loss_limit`, `loss_streak_pause`, `total_open_risk`,
`risk_per_trade_above_max`, `risk_above_hard_max`, `leverage_above_block`, `averaging_down`,
`rr_below_minimum`, `below_min_size`, `reverse_risk_above_limit`, `liquidation_before_stop`,
`liquidation_too_close`, `leverage_above_tier_limit`, `builder_code_missing`.

Warnings: `position_without_stop`, `high_leverage`, `averaging_down_allowed`, `rr_below_preset`,
`rr_below_minimum` (with `--force-rr`), `target_hard_to_reach`, `target_beyond_level`,
`stop_inside_noise`, `stop_too_tight_for_fees`, `tiers_fallback`, `account_spot_mode`,
`margin_above_equity`, `above_max_market_size`, `limit_crosses_book`, `runner_without_target`,
`tranche_below_min_size`, `tranche_rounds_to_zero`.
