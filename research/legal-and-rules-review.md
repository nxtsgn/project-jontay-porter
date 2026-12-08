# Legal, fee and rules review (2026-10-22)

Not legal advice. Sources were web searches and live API reads; many search hits were affiliate/review sites, so
anything marked **verify** must be confirmed on the platform's own pages (or by a lawyer) before real money.

## 1. Do you need accounts for price collection? No.
- Kalshi: market data endpoints (`/markets`, `/series`) answer without login. Tested.
- Polymarket: Gamma API (`/events`, `/markets`, `/sports`) and CLOB `/time` answer without login. Tested.
- Accounts matter only for trading. Budget is $0, so none are needed now.
- Collecting public prices doesn't touch either platform's trading terms, but **verify** each API's terms of use / rate limits
  (collector sleeps 0.2s between calls, ~25 calls per run).

## 2. Legal status (fast-moving, state by state)
- **Kalshi** is a CFTC-regulated exchange, but states contest sports contracts. Reported: geofenced in Nevada, Michigan,
  Washington; Massachusetts injunction on appeal; Utah AG sued (Oct 2026) and a federal court allowed Utah to enforce its
  gambling ban; Connecticut denied Kalshi an injunction; New Jersey and the Third Circuit sided with Kalshi, with a possible
  Supreme Court question on federal preemption. NBA player props are exactly what Utah calls "indistinguishable from sportsbook bets".
- **Polymarket** has two faces. The international exchange (what `gamma-api` shows) is **close-only / geoblocked for US users**
  (one source, read 10/10/2026). **Polymarket US** (QCX, a CFTC-designated contract market, approved Nov 2025) is a separate
  exchange with separate account, KYC and brokers. Nevada obtained a TRO; Massachusetts, Connecticut, Arizona, Illinois are in litigation.
- **Implication:** which state you live in decides whether the strategy is even available. Tell me your state and I'll check it.
  **Verify** on kalshi.com and polymarket.us eligibility pages and your state regulator before opening anything.
- Taxes: gains are likely taxable; treatment of event contracts is unsettled. Ask a tax professional before real money.

### Arizona update (user is in Arizona)
- AG Kris Mayes filed 20 misdemeanor counts against Kalshi (Mar 2026). A federal district judge blocked enforcement in May, but the
  Ninth Circuit (which covers Arizona) ruled 2026-08-28 in the Nevada case that sports contracts are not federal "swaps" and states may
  regulate them. Kalshi is seeking further review; Arizona's next step was undecided as of early Sept. Polymarket has not been charged
  (reportedly only a warning letter). Both sources are secondary; check the dockets and AG announcements. **Arizona is a high-risk state for Kalshi.**

## 3. Data caveat that matters for the whole project
Prices from `gamma-api.polymarket.com` are the **international** book. If you could only ever trade **Polymarket US**,
its prices, liquidity and market list may differ. Before trusting any "edge", confirm Polymarket US has a read API and
compare its prices to the international ones. (I couldn't find Polymarket US developer docs in search; **open item**.)

## 4. Fees (verify against official schedules)
- Kalshi taker fee = roundup(0.07 x contracts x P x (1-P)), P in dollars; peaks at ~1.75c per contract at 50c, ~0.34c per
  contract at 5c/95c. Maker fee 0.0175 factor only on listed series. Some series carry a multiplier. No settlement fee reported.
  Official PDF: kalshi.com/docs/kalshi-fee-schedule.pdf.
- Polymarket: market data shows `feeType: zero_fees` on NBA markets today (read from the API); secondary sources say no taker fee.
  Fees can change by category; re-check at execution time. Also budget for deposit/withdrawal (USDC/fiat) costs. **Verify.**
- Rule of thumb: a 1-2c screen edge near 50c is usually eaten by Kalshi's fee alone. The paper tracker must net fees, not use raw spreads.

## 5. Resolution-rule mismatches found in live NBA markets (the real arbitrage risk)
| Issue | Kalshi | Polymarket | Consequence |
|---|---|---|---|
| Player inactive / never plays | Settles to "fair price" (refund-like) | Resolves **No** | Kalshi Yes + Polymarket No: on a DNP Kalshi refunds and Polymarket No pays $1, so you win. Kalshi No + Polymarket Yes: on a DNP Kalshi refunds and Polymarket Yes loses, so you lose that leg's cost. Only the first pairing is a true arb; model both |
| Threshold wording | "20+" (strike 19.5) | "Over 19.5" | Same for integers; confirm half-point mapping per pair |
| Postponement | Open if begins within 48h, else fair price | Stays open until played; cancelled = 50-50 | Different lockup and payout on edge cases |
| Overtime | Includes OT per rules (verify per series) | Includes OT | Likely aligned; check each |
| Stat source | Official box score per rules (verify) | NBA.com box score | Stat corrections could diverge |
| Oracle | Exchange determines | UMA-style disputes possible on international venue | Settlement delay / dispute risk |
Rule: a pair is only "arbitrage" if every edge case above leaves you >= 0. Otherwise it is a bet with a hedge.

## 6. Other risks
- Execution: two legs, two venues; one leg may fill and the other not (legging risk). Pre-funded balances needed on both.
- Capital lockup until game settlement; thin liquidity on props (Polymarket NBA props show wide spreads, e.g. bid 0.03 / ask 0.52).
- Counterparty/regulatory: a venue can geofence you or freeze access mid-position.
- NBA's own prop restrictions (first-basket, low-minute unders, same-player under parlays) bind sportsbook partners, not these venues.
- Bots: official APIs exist and automation is normal, but both ban manipulation, wash trading, spoofing. **Verify** terms before trading.
- Integrity: this project name nods to a banned NBA player; never trade on non-public information, and note both venues bar
  trading by players, coaches and staff of the league.

## 7. Open items for you
1. Which US state are you in? (decides Kalshi and Polymarket US availability)
2. OK to keep Polymarket US access/eligibility as a "check later" item until paper results justify accounts?

## 8. Update 2026-11-10: Polymarket US (the venue actually usable from Arizona)
- Public market data: `https://gateway.polymarket.us` (no key). Trading: `https://api.polymarket.us` (API key from polymarket.us/developer after KYC).
- Fees (docs.polymarket.us/fees): taker coef 0.095/0.085/0.075/0.0695 by 30-day volume tier (since Nov 6, 2026), banker's rounding to the cent; makers free, rebates at higher tiers.
- Availability: secondary sources say every state except Nevada; confirm Arizona in the app before funding.
- Prop DNP rule: settles to the last fair market price (comparable to Kalshi's fair-price rule).
- ~~Open question: how NO orders work.~~ Resolved 2026-11-11, see section 9.

## 9. Update 2026-11-11: how "No" works on Polymarket US, and settlement rules for the new sports

### 9a. Buying No on Polymarket US (docs.polymarket.us/concepts/orders, /market-structure/collateral-and-margin)
- Each market is **one instrument** (the YES side). Buying No = **selling YES short**. The app shows it as "buy No"; the API
  intent is `ORDER_INTENT_BUY_SHORT` (or `outcomeSide`+`action`).
- Cost is the same as buying a No share: selling YES at p brings in p but locks $1.00 margin, so buying power drops by **1 − p**;
  max loss 1 − p, max gain p. Fully collateralized, no margin calls. Our code already prices "buy No" as 1 − (YES bid) and walks
  the YES **bids** for depth, which matches.
- Fees use p·(1−p), so they are the same whichever side you take.
- Live check (11 Nov): the listing's No quote equals 1 − best YES bid (e.g. bid 0.41 → No 0.59), and No sides on game markets
  show `tradable: true`. The earlier `tradable: false` was on other market types.
- **Verify before going live:** whether a BUY_SHORT limit price is given as the YES price or the No price. The docs say "the
  price always refers to the YES side". Use `POST /v1/orders/preview` with a tiny order first.
- Useful extras found:
  - `participateDontInitiate: true` makes an order post-only (it never takes liquidity by accident).
  - During an account's **first 7 days** the taker fee coefficient is 0.0695, the cheapest tier, whatever the volume.
  - Open orders are only checked against buying power **per instrument**, and orders that are no longer funded are
    **auto-cancelled** after fills elsewhere. The bot must handle cancels it didn't send.
  - Public price history (`gateway.polymarket.us`, get-price-history) exists. The live trade stream needs an API key.

### 9b. Settlement rules: NFL and college (Kalshi rule text read from the API on 11 Nov; Polymarket US Sports FAQ)
| Case | Kalshi | Polymarket US | Risk to a hedge |
|---|---|---|---|
| Overtime | Counted (official final) | Counted | None |
| NFL tie (moneyline) | $0.50 each side | $0.50 each side | **None.** Every margin ladder pair still pays ≥ $1 at a 0 margin (checked). |
| Spreads/totals | Half-point lines | Half-point lines | None |
| **Postponed game** | Stays open if it **starts within 48 h**, else fair price | Stays open until expiry (**~2 weeks**), then result; else fair price | **Real.** A game played 2–14 days late settles at fair price on Kalshi but on the result at Polymarket US. One leg turns into a plain bet. Rare. |
| Cancelled | Fair price | Last fair market price at announcement | Small (the two fair prices can differ) |
| NFL prop, player inactive / no snap | "Fair market price before game start" | Player doesn't play → last fair market price (general rule) | **Medium.** Fair prices are taken at different moments. A player who is active but never plays a snap is not clearly covered by Polymarket US's rules. |
| NFL prop, player plays one snap | Settles on stats | Settles on stats | None |
| Stat source | League / NCAA via ESPN | Governing body, then wire services | Small (stat corrections) |

**Rules for the bot that follow from this:**
- Only enter hedges on games starting **within 48 h**; the collector's horizon already does this.
- If a game is postponed after we're in, flag it and stop adding. Don't unwind automatically; a person decides.
- Cap **player-prop** hedges lower than game-line hedges (DNP / no-snap risk).
- Source of truth: Kalshi contract PDFs (FOOTBALLGAMEWIN, FOOTBALLSPREAD, FOOTBALLTOTALS, FOOTBALLENTITYSTAT,
  BASKETBALLGAMEWIN, BASKETBALLTOTALS at assets.kalshi.com/regulatory/product-certifications/) and each Polymarket US market's
  own description. Re-read them if a market's wording changes.

## 10. Arizona refresh (2026-11-11). Secondary sources; not legal advice. Check the dockets before funding.
- **Kalshi criminal case (Maricopa County, 20 misdemeanors, filed 17 Mar 2026):**
  - A federal judge paused it 10 Apr.
  - On 5 May Judge Liburdi granted the CFTC an injunction stopping Arizona from enforcing its gambling laws against Kalshi.
- **Ninth Circuit:**
  - 28 Aug: sports event contracts are not "swaps", so states may regulate them (the Nevada case, *KalshiEX v. Assad*).
  - Kalshi asked for rehearing en banc.
  - 14 Sep: Arizona asked the Ninth Circuit (No. 26-4281) to vacate the May injunction for sports contracts. The CFTC asked
    it to wait for the en banc decision. No ruling reported yet.
- **Supreme Court:**
  - Three cert petitions are pending on the Third Circuit vs Ninth Circuit split: 26-299 (New Jersey), 26-338 and 26-344.
  - Responses are due 7 Dec 2026. None has been granted yet.
- **AG Mayes** was re-elected in Nov 2026 and is described as aggressive toward prediction markets.
- **Polymarket US:** no Arizona action on record as of 4 Nov 2026 (one dated secondary source). Older guides conflicting on
  whether sports contracts are restricted in Arizona. **Confirm in the app before funding.**
- **What it means for this project:** the main risk is that the Ninth Circuit lifts the Arizona injunction. Kalshi could then
  geofence or restrict Arizona users, possibly mid-position (likely close-only, as in other states), which would strand one leg
  of a hedge.
  Mitigations already in the draft rules: small balances ($50/venue), 48-hour entry window, kill switch. Add one more:
  re-check this section before funding, and again whenever the Ninth Circuit or Supreme Court acts (a watch item, not
  automated).
- Sources: azmirror.com (17 Mar 2026), coindesk.com (17 Mar 2026), covers.com (Ninth Circuit rehearing, Sep 2026),
  natlawreview.com, supremecourt.gov docket 26-299, predictionmarketspicks.com (Polymarket US in Arizona, Nov 2026).

## 11. Arizona legal re-check (2026-12-08). Secondary sources plus the Supreme Court dockets; not legal advice.
- **Ninth Circuit:** denied Kalshi rehearing en banc in the Nevada case on 4 Nov 2026 (no judge asked for a vote). The
  28 Aug ruling (sports contracts are not swaps; states may regulate) is now settled Ninth Circuit law, which binds Arizona.
- **Arizona (Kalshi):** Judge Liburdi's 5 May injunction still blocks Arizona's criminal case. AG Mayes's motion to vacate it
  (Ninth Circuit, Sept 2026) is pending; no ruling found. With rehearing denied, the injunction's basis is undercut:
  **likely to be lifted; timing unknown.**
- **Supreme Court:** briefs in opposition filed 7 Dec in 26-299 (NJ v. Kalshi). Kalshi asks the Court to wait, citing the
  new CFTC rule. 26-338 (Robinhood v. Nevada) and 26-344 (Crypto.com v. Nevada): Nevada's briefs plus 34-state amicus filed 7 Dec.
  Earliest conference about January 2027; nothing granted yet.
- **CFTC final rule (approved 4 Dec 2026):** amends Reg. 40.11; case-by-case review of sports contracts. Game outcomes and
  player stats favored; injuries, officiating and youth sports disfavored. Effective 60 days after Federal Register
  publication (not yet published). It rescinds a rule the Ninth Circuit relied on; Kalshi says this could reopen its losses.
  It does not decide whether sports contracts are swaps, and courts have not weighed it yet.
- **Polymarket US:** still no Arizona action found. Elsewhere it is being pushed out of sports state by state (Michigan
  agreement, Ohio and Tennessee orders, Nevada injunction, suits in Rhode Island, New York and Louisiana).
- **Meaning for this project:** nothing yet stops an Arizona resident from using both venues. The biggest risk is that the
  Ninth Circuit lifts the Arizona injunction and Kalshi restricts Arizona, possibly mid-position, which would strand one leg.
  A second risk is that Arizona turns to Polymarket US next. Re-check when the Ninth Circuit rules on Arizona's motion, when
  the Supreme Court acts (January), and when the CFTC rule is published.
- Sources: defirate.com, yogonet.com, cdcgaming.com (Ninth Circuit rehearing denial, Nov 2026); azmirror.com (25 Sep 2026);
  cnbc.com (7 Dec 2026); supremecourt.gov dockets 26-299, 26-338, 26-344; covers.com, defirate.com (CFTC rule, Dec 2026);
  yahoo.com, bettingnews.com (Polymarket Michigan).

## 12. Polymarket US fees, re-read 2026-12-08 (docs.polymarket.us/fees)
- App/web taker coefficient is tiered by 30-day volume: 0.11 below $10k (what market listings report since Nov 26), then 0.10, 0.09, 0.0695.
- **API taker trades: flat 0.0695 at any volume.** The bot trades through the API, so the simulation now uses 0.0695 for
  Polymarket US hedges (it was using 0.11, overstating costs by up to ~1c per contract at 50c).
- Through Dec 31, 2026 there is also a 70% rebate on API taker fees. It is temporary, so it is NOT counted.
- Resting (maker) fills on straights earn a tiered rebate of up to ~15% of the standard fee (relevant if we ever rest on Polymarket US).
