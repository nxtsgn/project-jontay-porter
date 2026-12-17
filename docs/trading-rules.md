# Trading rules (DRAFT, not approved)

This is the plain-English version of [`config/trading_rules.json`](../config/trading_rules.json). The bot will not place a real
order until you change `"approved"` to `true`, add your name and date, and set `"mode"` to `"live"`. Every number below is a
proposal. Change any of them.

## Money
- **$50 on Kalshi, $50 on Polymarket US.** Only **$1 is held back, on Kalshi**, for fees (a Kalshi fee on a resting-order
  fill is at most ~11¢ at today's sizes, and Kalshi refuses an order it can't cover). Nothing is held back on Polymarket US:
  it only pays for hedges, and every waiting Kalshi order is already sized so its hedge fits in Polymarket US's free cash.
  So **$49 on Kalshi and $50 on Polymarket US can trade.** (Until Nov 17, $10 per venue was held back.)
- **Bets grow with the balance.** Every dollar amount in these rules (bankroll, reserve, per-leg caps, unhedged cap, loss
  limits) and the 50-contract cap is multiplied by *equity ÷ $100*, rounded down to the nearest 10%. So at $110 every limit
  is 1.1× what's written here, at $150 it's 1.5×, and at $90 it shrinks to 0.9×. Two safeguards:
  - Equity only counts **settled** results of trades the bot itself chose, minus any unhedged position still open (counted as
    lost). Unsettled or lucky paper gains never make the bets bigger.
  - Growth is capped at **3×** (`max_scale`) and shrinking stops at **0.5×**. Raise the cap once the results justify it.
  - Profit percentages, the number of open positions and the time limits don't change.

## Reverse direction (practice test only, not covered by these rules yet)
- Since Dec 9 the bot also tests the mirror image: an order **waits on Polymarket US** (no fee for resting orders there) and
  the hedge is **bought on Kalshi** (7% taker fee) when it fills. It runs at full size on the Oracle server, separate from the
  practice trader, and isn't in `allowed.strategies`, so it could never trade even after approval. If it proves itself, it
  gets its own limits here first.
- Polymarket US fills can be as small as 0.01 contract. Fills under 1 contract are collected and hedged together once a whole
  contract is waiting (or when the order ends), because Kalshi's fee rounds up to at least 1¢ per order.

## Each trade
- **Max $10 per leg** (one side of a hedge on one venue), and at most 50 contracts (25 until Dec 8).
- **At least 3 contracts**, or the fees and effort aren't worth it.
- **Minimum profit after fees:**
  - Taker-taker hedges (both sides bought immediately): **1¢ per contract**.
  - Resting-order hedges (Kalshi order waits, Polymarket US hedge bought when it fills): **2¢ per contract**, because the hedge
    price can move while we wait.
- **Too good to be real = skipped.** A "profit" over **15¢ per contract** is almost always a bad or stale quote or a glitched
  market, and exchanges usually cancel trades at obviously wrong prices. The bot skips these, never counts them as profit,
  and the daily health check fails if one ever gets through. (Nov 12: Polymarket US briefly showed Virginia at 3¢ while
  Kalshi had them near 69¢. The practice trader took it and was credited +$16.05, which has been removed.)
- **The hedge can't cost more than 3¢ worse than planned.** If it would, the bot holds the unhedged leg, alerts you, and stops
  adding new trades.
- **Pull the order if the hedge moves.** While a Kalshi order waits, the bot watches the Polymarket US price it would hedge
  at. As soon as that price makes the trade lose money after fees, the Kalshi order is cancelled, so it can't fill into a
  one-sided bet. The next run places a fresh order at the new prices if there's still a profit.
- **Only order two-thirds of what's there to hedge.** An order is only as big as two-thirds of the contracts Polymarket US has at a
  profitable price (1.5× depth; was half, 2×, until Dec 8), so a fill can still be hedged if other traders take some of the book first.
  (Both added Nov 16 after one-sided fills like Rashee Rice receptions, 87 contracts, and Kansas–West Virginia.)

## Across all trades
- At most **12 hedges open** at once (6 until Dec 8), and at most **2 on the same game**.
- **Unhedged exposure** (a leg that filled but isn't hedged yet) is capped at **$5 total**, and no leg stays unhedged longer
  than **2 minutes**.
- **Player props are riskier.** If a player is active but never plays, the two venues may settle differently. So: at most
  **4 prop hedges open** (2 until Dec 8), **$5 per leg**.

## Stop rules
- **Lose $5 in a day:** no new trades until the next day.
- **Down $15 from the highest balance so far (15% of $100, scaled with the balance):** cancel every open order, stop
  completely, and wait for you to restart it. Both loss limits count resting-order results as well as instant hedges.
- **Kill switch:** a GitHub repo variable `TRADING_ENABLED`. Set it to `false` and the bot cancels all open orders within
  about 3 minutes (the next collector run) and places nothing new. Existing hedged positions are left alone; they settle on
  their own. For an instant stop, create the file `~/.config/jontay/STOP` on the server.
- **It also kills itself if:**
  - either venue returns 3 errors in a row,
  - a venue's positions differ from the bot's records twice in a row, a minute apart (a missed fill, or a trade the bot
    didn't make). This replaces a $1 balance check, which would trip every time a game settles and pays out,
  - unhedged positions are worth more than the $5 limit,
  - a leg can't be hedged in time, or
  - a game we hold is postponed or cancelled. Postponements are where Kalshi and Polymarket US settle differently, see
    [the rules review §9b](../research/legal-and-rules-review.md).

## What's allowed
- **Strategies:** taker-taker arbitrage, and resting Kalshi orders hedged on Polymarket US.
- **Sports:** NBA, NFL, NHL (added Dec 8), soccer spreads and totals only (added Dec 8: Premier League, Champions League, Europa League, Conference League, La Liga, Bundesliga, Serie A, EFL Championship; 90 minutes plus stoppage time on both venues; 3-way moneylines not traded), college football (P4 + Notre Dame), men's and women's college basketball (your conference list).
- **Markets:** moneylines, spreads, totals, player props (with the prop caps above).
- **Timing:** only games starting within the next 48 hours. No new trades in the last 10 minutes before tip-off/kickoff, and
  **no in-game trading.**

## Learning (on by default, can only tighten)
After every run the bot re-learns from every opportunity, including the ones it didn't take:
- **Resting orders:** would it have filled, could it be hedged, what was locked in.
- **Instant hedges:** was it real at actual depth, and was it still there 5 minutes later.

It groups results by strategy, market type, sport, price range and time to start. It assumes a new group slightly loses money,
and only trusts it as results build up. It may only:
- **re-order** which trades get the limited capital first (best proven first). Since Dec 10, resting orders are also
  weighted by how often that kind of order (sport, market type, price range) has actually filled. Only results over a
  day old count, so a big edge on orders that never fill no longer goes first, and
- **skip** a kind of trade once it has 30+ results and is confidently losing.

It can't raise a limit, loosen a rule, or turn anything on. The paper test keeps checking skipped kinds of trades, so
if they start working, the learner notices. `python scripts/learn.py` shows what it has learned and its suggested rule
changes, which are for you to approve. Every change it makes is logged in `data/paper/learning/changes.csv`.

## Counting results conservatively
- A resting order only counts as filled within 15 minutes of being placed.
- The hedge is priced at the worse of the live book and the price at the minute of the fill.
- Unhedged leftovers count as a **total loss** until they settle.
- If a fill can't be checked (rate limits), it's left out rather than guessed.
- Instant hedges only count if they were profitable at real depth and still there one run later.

## The live program (built 2026-12-10, live since 2026-12-17)
The resting-order strategy needs the bot to hedge within **seconds** of a fill, which the 5-minute collector can't do. `scripts/live_runner.py` runs all the time on the Oracle server (service `jontay-live`):
- Every 20 seconds it reads the orders the trader picked. It places new ones on Kalshi (post-only, so they never pay the
  taker fee), cancels any the trader dropped, and lets every order expire on its own after 15 minutes in case the
  program dies.
- Kalshi tells it about a fill the moment it happens (a live feed, since Dec 17; a check every 1.5 seconds is the backup).
  It drops what it's doing and buys the hedge on Polymarket US, never more than 3 cents above the planned price. Whatever
  doesn't fill is retried twice a second, and no new orders go out meanwhile. After **15 seconds** (was 2 minutes) the kill
  switch trips, but it keeps trying at the same limit.
- **Real results set the limits (since Dec 17).** The daily loss stop, the total loss stop and the bet size use the live bot's
  own wins and losses, not the paper test. A loss counts at once, a locked profit once its game is over, and an unhedged
  contract counts as lost until its market settles. The paper test still decides which kinds of orders go first or are skipped.
- It cancels an order once its hedge would lose money, 10 minutes before the game starts, or when Polymarket US no longer
  has the cash to hedge every resting order at once.
- It only places an order if the hedge is still profitable at that moment.
- **Dry run:** the same code, but the venues are simulated from public data. A Kalshi trade through our price counts
  as a fill, and the hedge walks Polymarket US's real order book. Every request it would have sent is logged
  (`live_orders.csv`, `live_fills.csv`, `live_status.json`, on the server only since this repo is public). Nothing is sent and it holds no
  Kalshi key.
- Only the resting-order strategy runs here. Instant (taker-taker) hedges are about 3 minutes old by the time the server
  sees them, so it skips them.

## Before the first real trade (checklist)
1. **You:** approve these rules (`approved: true`) and set `mode` to `"live"`.
2. **You:** fund each account. $20 per venue is enough to start; see the Dec 10 backtest in the project notes.
   Kalshi splits cash by exchange: basketball is on Exchange 3, football, hockey and soccer on Exchange 0. API orders only
   use cash already on their own exchange (kalshi.com/account/exchange-indexes), so split it there. The runner skips an
   order its exchange can't pay for.
3. **You:** create a Kalshi API key and save it on the server with `scripts/store_kalshi_key.sh`. The Polymarket US key is
   already there.
4. **You:** set `TRADING_ENABLED=true` on the server (`~/.config/jontay/live.env`) and in the GitHub repo variable.
5. ~~Confirm Polymarket US's NO-price convention~~ Done Dec 10 with an order preview, which places nothing: "buy NO at
   0.40" came back as "sell YES at 0.60". If a real hedge ever fills worse than its limit anyway, the runner kills itself.
6. **Optional, recommended:** a fake-money test on Kalshi's demo exchange (a free demo.kalshi.co account and a demo key,
   `store_kalshi_key.sh --demo`, then `live_runner.py --kalshi-demo-smoke`).
7. **Me:** restart `jontay-live`. Its first log line says LIVE or DRY_RUN and names any gate that is still closed. A live
   runner never restarts itself on new code. A person restarts it.

## To approve
Edit the numbers you want to change, then tell me "approved" (or set the fields yourself). I'll record the date.
