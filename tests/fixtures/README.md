Recorded OKX demo responses used by the tests (no network, no credentials).

- File name = the `okx` command without option names, joined with `_`
  (`okx market ticker SOL-USDT-SWAP --json` -> `market_ticker_SOL-USDT-SWAP.json`).
- `public_position-tiers_*.json` is the raw public REST response; only the first
  12 tiers are kept.
- Account data is sanitized: uid and total equity are replaced. The demo account
  had no positions, history or algo orders, so those files are empty lists;
  tests that need positions build them in code following the OKX field names.
