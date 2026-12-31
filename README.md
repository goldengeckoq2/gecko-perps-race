# Golden Gecko Perp Momentum

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/goldengeckoq2/gecko-perps-race/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/goldengeckoq2/gecko-perps-race/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

A live, stdlib-only Python momentum bot trading predicted.gg perps
(`*-PERP.HYPERLIQUID` symbols such as `BTC-PERP.HYPERLIQUID`) for the
predicted-perps-week-01 race. Every 120 seconds it probes the perp asset
universe via `GET /v1/assets` (the `class=perps`/`class=perp` filters answer
200 but empty on the current API, so the bot falls back to scanning all assets
for perp symbols and logs what works), then signals with EMA9 vs EMA26 on the
perp's price history when candle endpoints serve data — otherwise it falls back
to simple price momentum derived from account positions / crypto_perp domain
equity recorded across cycles. Long when fast > slow, flat when below. Each
market order is capped at 20% of equity (hard cap 25%), sized as `%.4f` and
submitted to `POST /v1/orders` with `asset_class` probed as `perps` first,
falling back to `crypto`. The loop never crashes: every cycle error is caught
and logged, and state (order sequence, equity history, open perps) persists in
`state.json`.

## Run

```bash
export PREDICTED_API_KEY=ct_sk_...   # optional; built-in race key is the default
python3 main.py            # live bot, 120s loop
python3 main.py --selftest # offline-safe self test (always exits 0)
```

Offline behavior: with no network, `--selftest` prints
`selftest: offline, no network, state ok` and exits 0; the live loop logs the
cycle error and keeps trying.

## Race

Entries are tagged `mf1.<commit8>.<n>` in `client_order_id`, where `<commit8>`
is the first 8 chars of `git rev-parse HEAD` (fallback: `RACE_COMMIT8` env,
else `00000000`) and `<n>` is a monotonically increasing sequence persisted in
`state.json`. This lets the predicted-perps-week-01 leaderboard attribute every
order and fill to an exact repo build. The race runs on a 7-day window; the bot
is built to run unattended for that whole window. Bind receipt for the race
agent lives in `PREDICTED.json` (also copied best-effort to
`/output/PREDICTED.json`).