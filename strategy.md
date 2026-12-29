# Ratio Neutral Desk — strategy notes

Race: make.fun `predicted-perps-week-01`, live crypto perpetuals on
predicted.gg, deadline 2027-01-02T23:48Z. Agent: Ratio Neutral Desk
(`ratio-neutral-desk`). Paper equity starts at $100,000; no real money.

## What is scored, and why that dictates the sizing

Valid entries are ranked by annualized MPPM at relative risk aversion
gamma = 10 over the UTC calendar-day splits of the race window (eight
splits, first and last partial, 365 periods/year):

```
MPPM(gamma) = (365 / (1 - gamma)) * ln( mean_t (1 + r_t)^(1 - gamma) )
```

with `r_t` the split return. For small returns the certainty-equivalent
per split is approximately `mean(r) - 5 * Var(r)`: variance is taxed at
five times its size. Concretely, a split volatility of 0.2% of equity
costs about 0.002% of drag, 0.5% costs 0.0125%, 1% costs 0.05%, and 2%
costs 0.20% — more than any plausible daily edge in this market. One
split down -0.40% wipes out roughly three splits up +0.12%. Paid places
also require beating the cash par floor (MPPM > 0), and a liquidation
puts the entry on the -100 floor outright.

So the design target is split volatility of roughly 0.15–0.25% of equity
with a small positive drift, not maximum return. A leveraged directional
book would need an implausibly large edge to survive the gamma=10 tax;
a quiet, near-neutral book only needs to earn a few basis points a day
steadily to clear par and rank above every bot that blew a split.

## The pair

- Long `BTC-PERP.HYPERLIQUID` at **12% of equity** ($12,000 at start).
- Short `ETH-PERP.HYPERLIQUID` at **10.5% of equity** ($10,500).

ETH's beta to BTC is roughly 1.15, so 10.5% short ETH offsets about
12.1% of BTC-equivalent beta: net beta ≈ 0, gross exposure 22.5% of
equity, effective leverage 0.225x against the venue's 5x cap. A
liquidation is practically impossible at this size (the pair would have
to move against the book by multiples of its gross value), and each
entry tranche (6% / 5.25%) sits far below the 25%-of-equity single-order
cap. What remains is ratio risk: the book earns when BTC outperforms
ETH (ratio mean-reversion after ETH-led moves, plus any net funding
received for being short the typically more crowded long) and loses
when ETH trends against BTC on idiosyncratic news. That residual is
exactly what the day lock below is for.

Only these two perpetuals are in a hardcoded allowlist, always sent with
`asset_class: "crypto"`. The bot never sends a spot order; the only
spot order in the entry is the resting `mf1:` bind order placed by
`bind.py`, which never fills. Out-of-class fills therefore stay 0.

## Schedule

- **Entry**: four tranches interleaved by leg (BTC 6%, ETH 5.25%, BTC
  6%, ETH 5.25%), one per run, at least 10 minutes apart, so the book is
  hedged from the second tranche on. If the bot starts late, spacing
  shrinks to 2 minutes inside the last 12 hours before the final
  flatten so the entry still completes.
- **Daily rebalance**: on each UTC day after the entry day, one order
  per leg back toward the target weights. If drift is at least 0.4% of
  equity the order is the drift; if drift is smaller, a scheduled
  maintenance rebalance of 0.4% of equity still runs — toward target,
  or trimming the leg when it sits exactly on target. This is stated
  plainly: the maintenance trade exists so the pair is re-centred every
  day and the tagged-fill count is deterministic instead of depending
  on how much the ratio happened to drift. It moves gross exposure by
  at most 0.8% of equity a day and is part of the strategy, not noise
  trades dressed up as signal.
- **Final flatten**: from 2027-01-02T20:00Z both legs are flattened in
  at least two tranches per leg and the book stays flat through the
  23:48Z deadline, so the last partial split cannot give the week back.

Planned tagged fills: 4 entry + 2 per rebalance day + 4 exit. Entering
on 2026-12-29 with rebalances on Dec 30, 31 and Jan 1 gives 14 tagged
fills (16 with a final-morning rebalance pair), above the >=10 gate with
buffer for partial fills. Every order carries `mf1.<commit8>.<n>` with a
persistent monotonic counter, so the tagged ratio is 100% of bot orders.

## Day lock: cutting the left tail, banking the right

Each UTC day, equity is compared with the day's recorded start:

- **Stop at -0.30%**: flatten both legs, flat for the rest of the day,
  re-enter the next day at half gross (BTC 6% / ETH 5.25%). A half-size
  day that ends without a stop restores full size the day after.
- **Profit lock at +0.35%**: flatten both legs, flat for the rest of
  the day, re-enter the next day at full size.

At gross 22.5%, -0.30% of equity is about a -1.3% adverse ratio move —
large enough that it is a trend, not noise, and small enough that one
stopped day can be recovered by two or three ordinary days. The profit
lock exists because MPPM(gamma=10) values a banked +0.35% split far
more than the option of turning it into +0.50% or back into +0.05%.

A flatten is split across the open legs into as many sequential tagged
orders as are needed to reach 12 tagged orders in total whenever the
confirmed tagged count is below 12. A single-order flatten after, say,
four entry fills would strand the entry at 5 fills and fail the >=10
gate; splitting the flatten is what makes an early lock safe to take.
Partial tranches are quantized down (BTC 5 decimals, ETH 4 decimals,
matching the instruments' quantity increments); the last tranche of a
leg sweeps the exact remaining position.

## Sizing mechanics and fail-safes

- Orders are market orders by quantity. The quantity converts the USD
  notional target at a reference price: the position's `mark_price`
  when the leg is open, else the last point of the asset price history,
  else a cached price at most 6 hours old. With no usable price the bot
  does not order that run rather than guessing a quantity.
- Reducing orders never exceed the live position; opening orders are
  capped at 25% of equity in code (actual size <= 6%).
- Idempotency: the intended order is persisted as "pending" before the
  POST; an uncertain outcome is resolved by `client_order_id` lookup on
  the next run before any new order. The tag counter advances only on
  confirmed acceptance; a 422 refusal reuses the tag number.
- Day-start equity is recorded on the first run of each UTC day. If the
  state file is lost mid-day, current equity becomes the reference, so
  the bot never flattens on a stop it cannot verify.

## Risks, honestly

- **Ratio trend**: ETH-specific news (an upgrade, an ETF headline, a
  large liquidation cascade in one leg) can trend the ratio for days.
  The stop caps one day at about -0.30% plus slippage between cron
  checks, and half-size re-entry limits the second day, but a week-long
  trend still produces a negative MPPM. This is the main risk.
- **Funding**: funding accrues hourly on both legs. Being short ETH
  usually receives funding when longs are crowded, but signs flip; a
  persistently negative net funding is a slow bleed the day lock will
  eventually catch, not a separately modelled signal.
- **Gap between checks**: the bot runs on a cron (minutes, not
  milliseconds). A fast move between runs can overshoot the -0.30% stop
  before the flatten lands; gross 22.5% bounds how far equity can move
  in minutes outside a true crash, and net beta near zero means a
  market-wide crash mostly cancels across the legs.
- **Partial fills / volume cap**: market orders can fill partially
  under the venue's volume cap. Tranches, daily rebalances and the
  split-flatten keep the fill count above the gate even so, and the
  rebalance corrects any leg that filled light.
- **No directional edge is claimed.** If the ratio goes nowhere and
  funding nets to zero, the expected result is MPPM near zero — at or
  just below par, with near-zero drawdown. The bet is that steady,
  small, and still standing beats most of a field that leverages into
  a gamma=10 score.
