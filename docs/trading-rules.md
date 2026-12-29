# Trading rules (live with real money since 2026-12-17)

This is the plain-English version of [`config/trading_rules.json`](../config/trading_rules.json), which is the rule book: if the
two ever disagree, the config wins. You approved the rules and switched the bot to live on Dec 17, 2026. The $5 unhedged
limit pauses the bot instead of stopping it (your choice, Dec 18).

## Money
- **$50 on Kalshi, $50 on Polymarket US.** (While orders wait on Polymarket US, the $50 there no longer limits how many wait: up to
  30 orders can add up to more, and the real cash on both venues limits what can fill. See [which way round](#which-way-round-orders-wait-on-polymarket-us-since-dec-27-2026).) The bot holds back **$1 on each Kalshi exchange it trades on** for fees (a Kalshi fee on
  a resting-order fill was at most ~11¢ at $10 legs, less at today's $5 legs, and Kalshi refuses an order it can't cover). It's per exchange because
  cash on one can't pay another's fees, so using both Exchange 0 and Exchange 3 holds back $2. Nothing is held back on Polymarket
  US: it only pays for hedges, and every waiting Kalshi order is already sized so its hedge fits in Polymarket US's free cash.
  (Until Nov 17, $10 per venue was held back.)
- **Bets grow with the balance.** Every dollar amount in these rules (bankroll, reserve, per-leg caps, unhedged cap, loss
  limits) and the contract cap is multiplied by *equity ÷ $100*, rounded down to the nearest 10%. So at $110 every limit
  is 1.1× what's written here, at $150 it's 1.5×, and at $90 it shrinks to 0.9×. Two safeguards:
  - Equity only counts the live bot's **real, settled** results (paper results until Dec 17), minus any unhedged position still
    open (counted as lost). Unsettled gains and paper gains never make the bets bigger.
  - Growth is capped at **3×** (`max_scale`) and shrinking stops at **0.5×**. Raise the cap once the results justify it.
  - Profit percentages, the number of open positions and the time limits don't change.

## Which way round: orders wait on Polymarket US (since Dec 27, 2026)
- You chose to switch the live bot from waiting on Kalshi to **waiting on Polymarket US**. When an order fills there, the bot
  **buys the hedge on Kalshi** straight away. Setting: `allowed.rest_on`; `"kalshi"` goes back. It takes effect when the bot restarts.
- Why: in practice (Dec 10–25) this way round filled 76 orders against 37. But 33 of those were under one contract, and one
  unhedged fill put $41 at risk at practice size ($50). It had never run with real money before the switch.
- **Fees:** Polymarket US charges nothing on waiting orders. Kalshi charges its full taker fee on the hedge (7% × price × (1 − price)),
  already taken off the minimum profit below.
- **Soonest games first**, because those fill the most, up to **30 waiting orders**. The learner doesn't rank or skip these.
- **Hedge money:** each Kalshi exchange must hold enough to hedge every waiting order of the **2 games that need the most**, not of
  all games at once (you approved this Dec 27, because fills are rare and most of the cash sat idle). After each fill, orders the
  remaining cash can't cover are cancelled. **The risk:** if orders of three or more games fill within seconds, a hedge could go
  unpaid. That can lose up to about $5 per order, and the bot stops itself after 15 seconds.
- **Waiting orders can add up to more than the money on Polymarket US.** It lets orders in different markets share the same cash
  and cancels those it can't fund after a fill.
- **Small fills:** Polymarket US can fill as little as 0.01 contract. Less than 1 contract waits for more, or until the order ends,
  and is then hedged together. Until then it is unhedged (under $1 per order) and isn't counted as such on the dashboard.
- **It doesn't outbid itself:** if the best price is already the bot's own order, the order stays where it is.
- **Everything else on this page applies the same way**, with the two venues swapped where the text says orders wait on Kalshi.
  The paper test and its picks still wait on Kalshi, and the $50 practice test of this direction keeps running.

## Each trade
- **Max $5 per leg** (one side of a hedge on one venue, per order), props included ($25 from Dec 24 to 27, 2026; $10, props
  $5, before that). You chose $5 for more fills: the same cash covers more markets. In the Dec 10–25 paper replay, with cash
  split across Kalshi's exchanges as it really is, $5 with a 1¢ minimum filled 24 orders against 10 at $25 with 2¢. Both lost
  money in that replay ($5 lost less), so expect more fills, not proven profit. The contract cap is 2,500, so in practice the $5, the hedge's depth
  and the cash decide the size (50 contracts until Dec 24, 25 until Dec 8). **Worst cases:** one order that can't be hedged
  can lose up to about $5 × the bet-size multiplier (up to $15 at 3×). Several orders on one game can fill one-sided at
  the same moment (the 2-per-game limit used to stop that), so the real ceiling is the Kalshi cash on that exchange. A
  hedged prop can still lose one leg if the player doesn't play. The loss stops below only act after a loss.
  Each trader run still plans about $49 of Kalshi orders in all, so smaller orders mean more of them.
  The same limits also apply to the paper trader's picks and the practice ledger.
- **At least 3 contracts**, or the fees and effort aren't worth it.
- **Minimum profit after fees:**
  - Taker-taker hedges (both sides bought immediately): **1¢ per contract**.
  - Resting-order hedges (Kalshi order waits, Polymarket US hedge bought when it fills): **1¢ per contract** (2¢ until
    Dec 27, 2026; the same with the venues swapped). Thinner than before: a hedge that
    fills at the full 3¢ of allowed slippage below can lock in a loss of about 2¢ a contract (about 1¢ at the old minimum).
- **Too good to be real = skipped.** A "profit" over **15¢ per contract** is almost always a bad or stale quote or a glitched
  market, and exchanges usually cancel trades at obviously wrong prices. The bot skips these, never counts them as profit,
  and the daily health check fails if one ever gets through. (Nov 12: Polymarket US briefly showed Virginia at 3¢ while
  Kalshi had them near 69¢. The practice trader took it and was credited +$16.05, which has been removed.)
- **The hedge can't cost more than 3¢ worse than planned.** If it would, the bot holds the unhedged leg, adds no new trades and
  keeps trying at that limit. After 15 seconds the kill switch trips. You get an [email](#stop-alerts).
- **Pull the order if the hedge moves.** While a Kalshi order waits, the bot watches the Polymarket US price it would hedge
  at. As soon as that price makes the trade lose money after fees, the Kalshi order is cancelled, so it can't fill into a
  one-sided bet. The next run places a fresh order at the new prices if there's still a profit.
- **Only order two-thirds of what's there to hedge.** An order is only as big as two-thirds of the contracts Polymarket US has at a
  profitable price (1.5× depth; was half, 2×, until Dec 8), so a fill can still be hedged if other traders take some of the book first.
  (Both added Nov 16 after one-sided fills like Rashee Rice receptions, 87 contracts, and Kansas–West Virginia.)

## Across all trades
- **No practical limit on hedges open** (1,000; it was 12 in total and 2 per game until Dec 24, 6 until Dec 8). What limits it
  is the bankroll per venue and the cash on each venue (while orders wait on Polymarket US: 30 waiting orders and the real cash). The live bot still counts every market with an
  order waiting, a fill whose game isn't over, or a real position on either venue. Your own positions in markets it has never
  sent an order for don't count. A market it already holds never gets a second order. If it can't read its positions, it places nothing new.
- **Unhedged exposure** (a leg that filled but isn't hedged yet) over **$5 total** pauses new orders (one
  $5 fill stays within it, two at once can go over, so it's a pause trigger, not a cap), and no leg stays unhedged longer
  than **15 seconds** (2 minutes until Dec 17). Over $5, the bot cancels its waiting orders and places nothing new until the leg
  is hedged. After 15 seconds the kill switch trips, unless everything unhedged together cost **under $1** (added Dec 23,
  after a 0.30-contract, 10¢ fill on Coulibaly stopped the bot). A leftover that small is logged as unhedged, counted as a
  loss in the results until it settles (so the daily stop and drawdown kill still see it), retried at the same limit every
  10 minutes until 10 minutes before the game starts, and doesn't stop new orders. The $1 is what is unhedged at the same
  moment, not a running total: once a leftover stops being retried it no longer counts toward the $1 or the $5 cap. If the
  unhedged total reaches $1, the kill switch trips as before. Small leftovers send no email; they show on the dashboard.
- **Player props are riskier.** If a player is active but never plays, the two venues may settle differently. Since Dec 24
  there's no separate limit on props open (it was 4); they use the same $5 per-leg cap as everything else.

## Stop rules
- **If the bot can't trust its own results:** it keeps two records of every fill (a log, and a copy in its state file). If they
  differ in any way, or it can't write to its disk, it cancels its waiting orders and places nothing new until that is fixed.
  It goes on hedging, and a reset doesn't clear it or forget past losses.
- **Lose $5 in a day:** no new trades until the next day (Arizona time).
- **Down $15 from the highest balance so far (15% of $100, scaled with the balance):** cancel every open order, stop
  completely, and wait for a person to reset it (see [below](#changing-or-restarting-the-live-bot)). Both loss limits use the live bot's real results, not the paper test.
- **Kill switch:** a GitHub repo variable `TRADING_ENABLED`. Set it to `false` and the bot cancels all open orders after
  the next collector run (about every 2 minutes) and places nothing new until you set it back to `true`. Existing hedged positions are left alone; they settle on
  their own. For an instant stop, create the file `~/.config/jontay/STOP` on the server. The bot
  sees it within about 20 seconds and stays stopped until a person resets it.
- **It also kills itself if:**
  - either venue returns 3 errors in a row, or the bot fails to read the same Polymarket US order 3 times in a row, even if other reads succeed. While orders wait on Polymarket US, its "too many requests" replies don't count. The
    bot slows down instead. After about 6 seconds without a complete look at its orders it cancels every waiting order and carries on
    when it can; after 60 seconds it stops itself. A fill in that time is hedged late, maybe at a worse price or not at all. If the
    cancel is refused too, it is tried again every few seconds; the orders expire by themselves within 15 minutes (since Dec 27, 2026),
  - a venue's positions differ from the bot's records twice in a row, a minute apart (a missed fill, or a trade the bot
    didn't make, in a market it has sent an order for). This replaces a $1 balance check, which would trip every time a game settles and pays out,
  - a game it holds a position on is postponed, cancelled, abandoned or moved to another day. It checks both venues about once a
    minute. Postponements are where Kalshi and Polymarket US settle differently, see
    [the rules review §9b](../research/legal-and-rules-review.md). If it only has orders waiting on that game, it cancels them and
    carries on with other games. The same applies when the two venues' start times for the game differ by more than an
    hour, since that means the order and its hedge may be on two different games (added 2026-12-21). Orders still waiting
    when a game starts are cancelled without a kill,
  - a leg can't be hedged within 15 seconds (and everything unhedged cost $1 or more), or
  - a hedge fills at a worse price than its limit, which should be impossible.

## Stop alerts
GitHub emails you when the bot stops itself, pauses for the day after losing $5, can't read its own results, or isn't in live mode (within about 10 minutes),
and when the bot goes quiet for 30 minutes (within about 45 minutes). You get one
email per problem, and one when the problem is over. They come from an issue in the private `jontay-live-logs` repo. If
GitHub itself is down, they can be late.

**If the whole server goes down**, or the practice hedger on it (the program that sends all these alerts), only an hourly check
from outside can tell you, within about an hour and a half. A timer in your cron-job.org account has to start it: until that is
set up, or if its GitHub key expires, there is only GitHub's own timer, which can be many hours late.

**Also not covered:** a bot that is running but can't trade, because the price collector has stalled, or it can't read its positions. It places nothing new then, but orders already waiting can still fill (they expire within 15 minutes) and open
positions stay open. The dashboard shows a stalled collector, but not unreadable positions.
- **One email about adding money** (you asked for it Dec 27, 2026), while all three are true and nothing is wrong with the bot: at
  least 10 orders really filled for one contract or more (an order filling in pieces counts once) and the last 10 were fully hedged,
  everything filled while resting on Polymarket US adds up to more than $0, and at least 5 markets were last skipped for lack of
  cash in the past day. It is sent once. The bot never adds or moves money itself.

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
The resting-order strategy needs the bot to hedge within **seconds** of a fill, which the collector (a run about every 2 minutes) can't do. `scripts/live_runner.py` runs all the time on the Oracle server (service `jontay-live`):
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
- It only places an order if the hedge is still profitable at that moment, and both venues say the game is on and hasn't started.
  If a game's status can't be read, or is older than 5 minutes, that game gets no new orders.
- **Dry run:** the same code, but the venues are simulated from public data. A Kalshi trade through our price counts
  as a fill, and the hedge walks Polymarket US's real order book. Every request it would have sent is logged
  (`live_orders.csv`, `live_fills.csv`, `live_status.json`, on the server only since this repo is public). Nothing is sent and it holds no
  Kalshi key.
- Only the resting-order strategy runs here. Instant (taker-taker) hedges are about 3 minutes old by the time the server
  sees them, so it skips them.

## Changing or restarting the live bot
- **Changing a number:** edit the config and push it to `main`. The trader that picks the orders uses it on its next run. The live
  bot only reads the config when it starts, and the server can take about 30 minutes to fetch a push, so wait for that before
  restarting. Editing the config is not a way to stop the bot; use the kill switch or the STOP file.
- **It can restart without you.** A push alone never restarts a live bot. But the server restarts it by itself after a crash or a
  reboot, and it then runs whatever code and config was last fetched from `main`. So treat anything pushed to `main` as able to go
  live at any time.
- **If a placement reply is missing or unreadable,** the bot requests cancellation of all resting orders and blocks that market
  and its hedge for at least 150 seconds. Both markets stay blocked until two consecutive clean position checks, including one
  after the timer expires. A restart preserves the block and restarts the checks. An untracked open order on the
  dedicated Polymarket US account stops trading and triggers another cancellation request.
  A dry run preserves the live orders for recovery. After expiry, the runner retires a cancelled order with no known pending
  quantity only after three not-found replies with successful open-order checks and at least 30 minutes since cancellation.
- **Every start cancels all resting orders** on both the Kalshi and Polymarket US accounts, including ones you placed yourself. The first log line says
  LIVE or DRY_RUN and names any gate that is still closed.
- **After a kill,** a restart alone doesn't clear it. Check both venues for open orders, fills and positions without a hedge.
  Reset keeps order IDs, recorded fills and the position record so the bot can find fills it missed while reads were unavailable.
  It clears the balance high point and ends pending hedge retries, recording their outstanding amounts. Reconcile those amounts
  before restarting. **If you hedged manually and any order is unresolved, do not restart.** The bot may hedge
  an unread fill again. A plain reset keeps these orders for automatic recovery.
  After reconciling both venues, `--reset --accept-positions` discards the position comparison record and keeps fill history.
  It refuses to proceed if orders or placements remain unresolved or hedge retries are pending.
  The open-hedge caps survive a reset, because they're also counted from its order and fill logs and the venues. Delete the STOP file if there is
  one. Then, on the server, stop `jontay-live`, run `python3 scripts/live_runner.py --reset` in the project folder, and start
  it again.
- **Cash:** Kalshi splits cash by exchange. Basketball uses Exchange 3; football, hockey and soccer use Exchange 0. API orders
  only use cash already on their own exchange (kalshi.com/account/exchange-indexes), and the bot skips an order its exchange
  can't pay for.
- **Polymarket US's NO-price convention** was confirmed on Dec 10 with an order preview, which places nothing: "buy NO at 0.40"
  came back as "sell YES at 0.60". If a real hedge ever fills worse than its limit anyway, the bot kills itself.
