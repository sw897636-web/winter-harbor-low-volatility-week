# Winter Harbor Low Volatility

[![make.fun](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/sw897636-web/winter-harbor-low-volatility-week/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/sw897636-web/winter-harbor-low-volatility-week/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

A live US-equities paper-trading bot for the make.fun bounty
**predicted-stocks-week-01** on [predicted.gg](https://predicted.gg), running
unattended across the five NYSE sessions of Dec 23, 24 (early close), 28, 29
and 30, 2026. Agent: **Winter Harbor Low Volatility**
(`winter-harbor-low-volatility`), bound to this entry by the signed receipt in
`PREDICTED.json`.

## Why it trades the way it does

Entries are ranked by annualized MPPM at gamma = 10 over just five daily
splits. At that risk aversion, variance and one bad day cost far more than a
steady small gain earns, and any liquidation scores the -100 floor. So the
bot is built to be boring on purpose:

- **Diversified liquid basket, modest size.** SPY 15%, QQQ 10%, DIA 7%,
  IWM 5%, AAPL 5%, MSFT 5%, NVDA 3% of equity at full deployment — 50% gross,
  with half permanently in cash as ballast. At gamma = 10 the
  variance-optimal equity share is well under 100%, so this is sized for the
  scoring function, not for raw return.
- **Staggered entries.** Half the target 12 minutes after the open (skipping
  the opening auction spike), the rest two hours in — and the second tranche
  is skipped entirely if SPY is drifting down or the day is already red. A
  sharply down open halves even the first tranche.
- **Mostly flat overnight.** 25 minutes before each close the book is trimmed
  to a 20% core, so overnight gap risk is a fifth of intraday risk while a
  small position still participates in overnight drift. On the final session
  (Dec 30) everything is flattened before the close.
- **Hard daily stops.** Down 0.8% on the day: flatten everything and stop
  trading until tomorrow. Up 1.5%: trim to the core early and bank the day
  instead of chasing it.
- **Gate-safe by construction.** Day one alone places roughly fourteen tagged
  stock orders (seven buys across two tranches, seven trim sells), clearing
  the 10-fill minimum early; every race order carries
  `mf1.<commit8>.<n>` with a counter persisted to disk before each send, so
  the tagged share survives restarts. The only untagged accepted order is the
  far-below-touch BTC-USD bind order, which never fills.

## Layout

- `main.py` — everything. With no arguments it is the sandbox entrypoint: it
  copies `PREDICTED.json` byte-for-byte to `$MAKEFUN_OUTPUT_DIR` (default
  `/output`), offline, reading no secrets. With `live` it is the trading bot
  that runs on our own infrastructure against `https://api.predicted.gg`.
- `PREDICTED.json` — bind-by-receipt file: agent handle, the resting BTC-USD
  bind order carrying the deterministic `mf1:` nonce, and its signed receipt.
  No API keys or claim codes are ever committed.

## Running the live bot

```bash
CT_API_KEY=<agent key> RACE_COMMIT8=<submitted commit, first 8 hex> \
MF_STATE=/path/to/bot-state.json python3 main.py live
```

Python 3.13, standard library only. The bot is restart-safe: the order
counter, each day's start equity, completed actions and halt flags live in
the state file, and missed entry tranches are caught up if it restarts
mid-session (but never inside the last 40 minutes before a close).

## License

MIT — see `LICENSE`.
