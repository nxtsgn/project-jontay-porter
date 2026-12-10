# Strategy review, 2026-12-10 (31 days of practice data)

This review answers [issue #8](https://github.com/nxtsgn/project-jontay-porter/issues/8). All results are paper results,
counted conservatively: an unhedged leftover counts as a total loss until its game settles. "Locked" means profit fixed
by a completed hedge. "Leftover luck" means unhedged contracts that happened to win or lose when the game settled.

## Bottom line
- **Within the rules, +$17.95 on $100 in 30 days. Only about $7 of that was locked by hedges.** About $11 is leftover
  luck, mostly one day: Nov 26, +$9.
- **The edge has nearly disappeared in December.** Locked profit within the rules by week:

| Week of | Orders the trader chose | Fills per 1,000 orders | Locked (within rules) | Leftover luck | Locked (every plan, full size) |
|---|---|---|---|---|---|
| Nov 11 | 11,108 | 2.3 | +$2.27 | −$3.77 | +$27.93 |
| Nov 16 | 19,096 | 0.7 | +$2.50 | $0.00 | +$14.31 |
| Nov 23 | 22,822 | 0.9 | +$1.31 | +$13.97 | +$18.34 |
| Nov 30 | 21,126 | 0.8 | +$1.05 | +$0.57 | +$5.13 |
| Dec 7 (4 days) | 9,452 | 0.0 | $0.00 | $0.00 | +$0.09 |

- **30-day estimate within the rules:** the whole period's pace is about +$18, with an 80% range of +$3 to +$34, but
  that is inflated by luck. **Since Dec 2 the pace is +$1.32 a month (80% range +$0.78 to +$1.91).** Plan on the
  December number.
- Quoted edges and spreads haven't changed (median edge 4–5¢, spread 16–18¢). What changed is that our orders stopped
  getting filled, even across every planned order at full size. Likely causes: the Polymarket US fee rise on Nov 26,
  which moves our resting prices away from where trades happen, and other traders competing for the same spots.
  Not proven.

## The four planned questions
1. **Did the Nov 16 unhedged-fill fixes work? Yes.** The share of filled contracts left unhedged fell from 33% (before
   Nov 16) to 19% (Nov 16–Dec 1) and 9% (since Dec 2). The Oracle hedger hedges on-time fills in a median of 3 seconds
   (90% within 6 s): 119 of 123 fully hedged. 25 orders were pulled when their hedge moved. The live program uses the same
   logic.
2. **Lower the minimum edge from 2¢ to 1.5¢? No.** In the replay it adds 25 fills worth +$25.91 before Dec 2, but
   locked profit rises by only $1.11; the rest is leftover luck. Since Dec 2 it changes nothing. The worst single fill gets
   worse (−$4.98 vs −$3.04). 1¢ is worse still since Dec 2 (−$0.58).
3. **Bet sizing that grows with the balance: working as designed but flattered.** The multiplier has sat at 1.1× since
   Nov 27, earned mostly from leftover luck. Recommendation: if real trading starts, start the multiplier at 1.0×
   from the real balance, not from paper equity.
4. **Rank resting orders by edge per dollar tied up? No.** In the replay it's $1.29 worse before Dec 2 and the same since.

## New finding: capital goes to orders that never fill
In December the trader put 32–40% of its orders into NBA totals and about 15% into NBA spreads, because their quoted edge
ranks highest. Across those two weeks these orders filled close to never; NBA totals filled 0 times. NBA player props, which
do fill, were crowded out. Ranking by edge × the past fill rate of that kind of order (using only data more than a day old)
helps a little: +$0.66 locked and +5 fills over three weeks. It's worth adding to the learner's ranking, but it won't bring
back the November returns on its own.

## The learner's suggestions
Most say instant taker hedges in the EFL Championship and in totals are "confidently profitable". The practice trader has
settled only one instant hedge in 30 days (+$0.06), because those gaps almost never last until the next run. Of 6,821
gaps the Oracle server saw, 7 were catchable, worth $0.27 in total. "Resting wcbb spreads" rests on a few large leftover
wins. **No rule changes recommended from these.**

## Recommendations
1. **Stay in dry run.** The live program is built and the Kalshi key is in place. Today the strategy earns about $1 a
   month on $100, and one unhedged fill can cost $3–5. Kalshi also limits API trading until it can verify your location,
   and it currently places you near a prohibited area.
2. **Keep the 2¢ minimum, edge ranking and sizing rules as they are.** Add the fill-rate tilt to the ranking (small,
   low risk, can only re-order).
3. **Give the December additions 2 weeks:** NHL, soccer, the lower fee on Polymarket US hedges and the reverse direction. Then
   re-run this review.
4. **Suggested trigger to reconsider going live:** within-rules locked profit of at least $2 a week for 2 weeks in a
   row, with unhedged contracts under 15%. That's roughly 8% a month on $100 before luck.

Scripts: replays used `scripts/postmortem.py` helpers on price-data and hedger-data as of 2026-12-10 16:00 UTC ($49
Kalshi room, $10 legs, the trader's sizing). The replays ignore open-position caps, so they're approximate.
