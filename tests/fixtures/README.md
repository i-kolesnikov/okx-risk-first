Recorded OKX demo responses used by the tests (no network, no credentials).

- File name = the `okx` command without option names, joined with `_`
  (`okx market ticker SOL-USDT-SWAP --json` -> `market_ticker_SOL-USDT-SWAP.json`).
- `public_position-tiers_*.json` is the raw public REST response; only the first
  12 tiers are kept.
- Account data is sanitized: uid and total equity are replaced. The demo account
  had no positions, history or algo orders, so those files are empty lists;
  tests that need positions build them in code following the OKX field names.
- `option_instruments_SOL-USD.json` keeps the whole 270129 expiry and six rows of the
  261225 weekly; `option_greeks_SOL-USD_270129.json` keeps six strikes. Values are as recorded.
- The demo option book was empty when recorded (no bid/ask), so the option tickers have empty
  quotes and the liquidity tests overlay synthetic books in code.
