# Venka Steady Week — cash-ballasted quality basket

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/sichyo03/makefun-predicted-stocks-week01-20261223/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/sichyo03/makefun-predicted-stocks-week01-20261223/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Entry for the make.fun Predicted Stocks Week 01 competition: $100,000
paper capital, stock fills only, five NYSE sessions (23, 24, 28, 29 and
30 Dec 2026), scored by MPPM with gamma=10.

## Why this shape

A gamma=10 MPPM score punishes variance steeply: a steady, modest gain
beats a wild swing with the same average, and liquidation scores -100.
But only the top 25 of 600+ entries are paid, and the final cut usually
lands far above the provisional one, so playing too timidly guarantees
missing the money. The balance struck here: high-but-ballasted
exposure, a momentum tilt toward the week's strongest names, and tight
stop-loss / take-profit / circuit-breaker rules underneath. It does not
bet the week on one hot name; it holds a diversified basket of quality
names and lets cash plus hard risk rules do the variance control.

## Strategy

- **Basket:** SPY (15%), QQQ (13%), AAPL (9%), MSFT (9%), NVDA (9%),
  AMZN (9%), GOOGL (8%) and META (8%) of equity at base weights. The
  two broad-market ETFs anchor the book; no single name may exceed 15%
  of equity.
- **Cash ballast:** total target exposure is ~80% of equity. The other
  ~20% stays in cash, cutting portfolio variance roughly in proportion
  while keeping strong upside participation — enough exposure to reach
  a top-25 cut, enough ballast for a steep variance penalty.
- **Momentum tilt:** weights lean toward the names with the strongest
  5-day momentum. A name with negative 5-day momentum is cut to half
  weight; one down 2% or more over five days is dropped entirely. The
  freed weight goes to the strongest positive-momentum names (15% cap
  still applies); if nothing has positive momentum, it stays in cash
  rather than being forced into weak names.
- **Lazy rebalancing:** a name is traded only when its value drifts more
  than 2% of equity from target, so the bot ignores noise instead of
  churning.
- **Order slicing:** every order is capped at $8,000 notional. Large
  single orders were rejected by the volume cap in a previous race;
  slicing also spreads fills. Orders are tagged `mf1.<commit8>.<n>`
  with a persisted counter, and the runner refuses to trade untagged.

## Risk management

- **Stop-loss:** a position trading 3% or more below its average cost
  is sold in full. One bad name cannot drag the whole week.
- **Take-profit:** at +4% from average cost, half the position is sold
  to bank the gain; the remainder trails and is sold if price falls 2%
  from its post-take-profit peak.
- **Daily circuit breaker:** if equity falls more than 1.5% from the
  day's start, exposure is halved; more than 2.5% down flattens the
  book for the rest of that day. A breaker tick never re-buys what it
  just sold.
- **Session discipline:** trades only inside NYSE hours (09:30–16:00
  ET; 24 Dec closes early at 13:00 ET). On the final session, 30 Dec,
  the book is flattened ahead of the close so no overnight gap can hit
  the final score.
- **Execution safety:** GET requests retry with backoff, POSTs never
  blind-retry — a dropped connection is resolved by checking the
  orders list for the order's tag first. Fills are verified by polling
  after placement, and a heartbeat file is written every tick for an
  external watchdog.

## How it runs

`strategy.py` is pure logic with no network or I/O:
`target_weights(momentum)`,
`rebalance_orders(positions, prices, equity, momentum)` and
`risk_actions(...)` decide everything, and `test_strategy.py` covers
them offline.

`live_bot.py` is the live runner. It reads the account and positions
from the predicted.gg API, takes reference prices from the free public
Stooq CSV feed, and places the sliced, tagged orders the strategy asks
for, ticking every 5 minutes during session hours:

```bash
PREDICTED_API_KEY=... PREDICTED_COMMIT8=<commit8> python3 live_bot.py
PREDICTED_API_KEY=... PREDICTED_COMMIT8=<commit8> python3 live_bot.py --flatten
python3 live_bot.py --once --dry-run   # one tick, print orders only
```

The API key is read only from the `PREDICTED_API_KEY` environment
variable and is never hardcoded or written to disk. The order counter,
day-start equity, take-profit flags and trailing peaks persist in
`live_state.json`; `heartbeat.txt` is rewritten every loop.

`main.py` is the sandbox entrypoint: it copies `PREDICTED.json` from the
bot directory (`/bot`, or `MAKEFUN_BOT_DIR`) to the output directory
(`/output`, or `MAKEFUN_OUTPUT_DIR`), with no network and no secrets.

## Tests

```bash
python3 -m unittest test_strategy -v
```
