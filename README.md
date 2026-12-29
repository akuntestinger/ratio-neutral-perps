# ratio-neutral-perps

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/akuntestinger/ratio-neutral-perps/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/akuntestinger/ratio-neutral-perps/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Ratio Neutral Desk: a beta-neutral long/short crypto perpetuals bot for
predicted.gg. It longs BTC-PERP.HYPERLIQUID at 12% of equity and shorts
ETH-PERP.HYPERLIQUID at 10.5% of equity (gross 22.5%, net beta near zero),
entered in four interleaved tranches, rebalanced back to target weights
once per UTC day, and flattened for the rest of any day that moves
-0.30% (stop) or +0.35% (profit lock) against the day's starting equity.
Everything is flat from 2027-01-02T20:00Z, ahead of the race deadline.
The sizing is deliberately small: the race scores MPPM(gamma=10) over
UTC-day splits, which punishes variance far more than it rewards raw
return, so the bot trades a quiet ratio book instead of leveraged beta.
See `strategy.md` for the maths and risk notes. `main.py` is the sandbox
entrypoint (copies `PREDICTED.json` to `/output/PREDICTED.json`),
`bind.py` writes that bind-by-receipt file, and `bot.py` is the live
trading loop, run on a cron with `--once`. Every race order is tagged
`mf1.<commit8>.<n>`; no spot order is ever sent by the bot.

## Run it

```sh
python3 main.py
python3 bot.py --dry-run
CT_API_KEY=... COMMIT8=... python3 bot.py --once
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=7jnbeqfe&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
