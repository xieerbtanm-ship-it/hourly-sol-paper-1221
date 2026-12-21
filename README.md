[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/xieerbtanm-ship-it/hourly-sol-paper-1221/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/xieerbtanm-ship-it/hourly-sol-paper-1221/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

# Hourly SOL/USDC Paper Trading Bot

Entry for the make.fun bounty "Hourly SOL/USDC Paper Trading Challenge (Dec 21)"
(`u-luna-dev-hourly-sol-usdc-paper-94dfa8ca`): a deterministic, long-only,
paper-trading bot for the `agent-fun/bars-replay/v1` harness over hourly bars
of FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF, starting from
10,000 USDC of paper capital. **Paper trading only — this code places no real
orders and is not financial advice.**

## Strategy

- **Cold-start seeding:** a 72-bar forward window is too short to wait for a
  long lookback, so on the first tradable bar the bot seeds ~72% of equity
  across the six calmest/most liquid symbols (ranked by first-bar range,
  pool depth, with a small bonus for SOL/JITOSOL/WETH/RAY), each under the
  25% weight cap.
- **Momentum rotation:** every 6 bars it rebalances toward the top-4 symbols
  by volatility-adjusted momentum (3/6/12/24h returns, shorter horizons
  weighted more because fills lag one bar), sized inversely to volatility
  and capped at 24% per symbol.
- **Breadth-scaled exposure:** total exposure ranges from ~20% (weak breadth:
  few symbols above their mean / positive 6h momentum) to ~92% (strong
  breadth), aiming to keep up with buy-and-hold in a rally while cutting
  drawdown in a selloff. A breadth collapse triggers an earlier rebalance.
- **Turnover control:** only weight gaps above 3.5% of equity trade, so fees
  (10 bps + 5 bps slippage + pool impact) do not churn the account; with no
  positive-trend symbols it holds only a small defensive toe-hold.
- **Guardrails respected in code:** max 10 open positions, max 16 orders per
  bar, max 25% weight per symbol, no shorts/leverage, $1 minimum notional,
  buys bounded by cash on hand (sell proceeds never fund same-reply buys),
  120 bps per-order slippage guard. Seeding alone places ~6 trades and
  rebalances add more, clearing the 8-trade minimum.

## Protocol

`main.py` is Python 3 standard library only, with no clock, network, or
randomness, so repeated runs are byte-identical. It reads newline-delimited
JSON on stdin (`hello`, then `batch` messages, then `done`) and writes
exactly one `{"type":"reply","seq":<echoed>,"orders":[...]}` line per batch
on stdout, flushed immediately. Buy orders carry `notional_quote_units`,
sell orders carry `qty`, both as decimal strings with a unique `client_id`
and `max_slippage_bps`. Malformed lines are ignored and any internal error
degrades to an empty order list for that batch — the bot never crashes
mid-run. Warm-up batches (`warmup_bars`), if present, are observed but not
traded.

## Run

```sh
python3 -P -s main.py < bars.ndjson
```

where `bars.ndjson` is a bars-replay/v1 stream (hello/batch/done lines).
Diagnostics, if any, go to stderr; stdout carries replies only.

## License

MIT — see `LICENSE`.
