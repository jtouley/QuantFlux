# The Alpaca paper adapter: what it relies on

Read on 2026-12-25 from Alpaca's own site. The code is in
`src/quantflux_exec/alpaca*.py`; every answer it reads has its shape in
`alpaca_shapes.py`. No call was made to an Alpaca account while it was written: its
tests run against a local fake, so everything under "Only a real account can prove"
is still open.

## Pages and what was taken from them

All under `https://docs.alpaca.markets/us/`, unless a full address is given.

| Page | Taken from it |
| --- | --- |
| `docs/authentication` | Paper trading is on `paper-api.alpaca.markets`, prices on `data.alpaca.markets`. Live keys do not work on the paper host, nor the other way round. |
| `docs/paper-trading` | Fills are simulated against the best bid and offer, never against size. One order in ten or so fills in parts. No dividends, fees, slippage or borrow cost. A paper-only account may read IEX prices only. |
| `docs/orders-at-alpaca`, `reference/postorder` | Order types, `time_in_force`, `position_intent`, price decimals, `oto` orders, the 90-day limit on good-till-cancelled orders, all 18 order states, `group_id` and `group_role`. The other orders of a group start to work only once the first has filled in full, and cancelling one cancels the group. |
| `reference/getallorders-1` | `nested`, 500 orders a page, `after_order_id`. |
| `reference/getorderbyclientorderid` | How to find an order whose answer was lost. |
| `reference/deleteorderbyorderid-1` | 204 means the cancel was accepted, 422 that it is too late. Neither means cancelled. |
| `reference/patchorderbyorderid-1` | A replacement is a new order with a new ID, which names the old one in `replaces`. A 200 does not mean it was made: "If the existing open order is filled before the replacing (new) order reaches the execution venue, the replacing (new) order is rejected." An order that is `accepted`, `pending_new`, `pending_cancel` or `pending_replace` cannot be replaced. |
| `docs/margin-and-short-selling` | Selling short needs $2,000 of equity. What is easy to borrow costs nothing to borrow. |
| `docs/htb-locates` | An account at 1x buying power cannot sell short. A stock can turn hard to borrow during the day, and then costs a fee each day. A lender can recall shares, and Alpaca can then close the short. |
| `docs/options-trading` | Levels: 1 covered calls and cash-secured puts, 2 bought options, 3 spreads. Whole contracts, `day` or `gtc`. On paper the entries for expiry, exercise and assignment are "visible in the Activities endpoint only the next day", and balances and positions change at once. |
| `docs/options-level-3-trading`, `reference/postorder` | `order_class: mleg`: 2 to 4 options, ratios in lowest terms, every sold leg covered in the same order, no share leg. A positive limit is a debit, a negative one a credit. |
| `docs/options-expiration-0-dte-faq-1` | What Alpaca does on the last day: no opening orders from 3:15 PM, closing by itself from 3:30 PM, exercise from one cent in the money, no exercise that ends short the stock. |
| `docs/non-trade-activities-for-option-events` | `OPEXP`, `OPEXC` and `OPASN` take contracts away, `OPTRD` moves the shares. One example's `price` is not its strike, so the price is taken from `net_amount`. |
| `docs/historical-option-data`, `reference/optionsnapshots` | The free feed is `indicative`, and its "quotes are not actual OPRA quotes". `opra` needs a subscription. Bid, ask and delta by contract. |
| `reference/get-option-contract-symbol_or_id` | `size` is what is delivered, `multiplier` what the premium counts for, `deliverables` what an adjusted contract delivers. |
| `docs/idempotency` | "Locates are unavailable in paper trading", so what is hard to borrow cannot be shorted there. |
| `reference/getaccount-1` | Balances and blocks. The day-trade count and the pattern-day-trader flag are gone. The example of a paper account is numbered `PALPACA_123`. |
| `reference/getallopenpositions` | `qty_available`: shares no open order reserves. No opening date is given. |
| `reference/getaccountactivities-2` | Fills and corporate actions in one list, 100 a page, `page_token`. `sell_short` is a side of its own. |
| `docs/sse-events` (non-trade activities) | Examples of each corporate action. A split and a name change are two entries: one takes away every old share, one adds the new count. |
| `docs/mandatory-corporate-actions` | What each action does to a holder's shares, and to resting orders. |
| `reference/get-v2-assets-symbol_or_asset_id` | `tradable`, `fractionable`, `shortable`. `borrow_status` has taken the place of `easy_to_borrow`. |
| `reference/legacyclock`, `reference/legacycalendar` | Whether the market is open, and which day traded last, to date `last_equity`. |
| `reference/stocklatesttrades-1`, `docs/market-data-faq` | The last trade with its exchange time, and `u` on a trade that was cancelled or corrected. |
| `docs/fractional-trading` | 9 decimals, more are cut off without an error; day orders only; no fractional shorts. |
| `docs/user-protection` | An order that could trade against another of the account's own is refused with a 403. |
| `docs/the-intraday-margin-rule` | The day-trade count no longer applies at Alpaca. |
| `docs/position-average-entry-price-calculation` | Average cost within a day, first in first out after it. |
| `https://alpaca.markets/support/usage-limit-api-calls` | 200 requests a minute per account, then 429. |
| `https://alpaca.markets/learn/how-to-fix-common-trading-api-errors-at-alpaca` | The words of each refusal, that a resting sale or stop reserves its shares, and that a client order ID must be unique among active orders. |

## Terms

- **Market data** (Master Market Data Services User Agreement, last updated
  2026-10-19, linked from `https://alpaca.markets/disclosures/market-data`).
  Section 9(i) forbids making market data available through an MCP server or to an
  AI tool that may retain it, unless the product terms allow it. Using prices inside
  the gate is a non-display use, which section 9(c) allows only if your use
  declaration names it. Section 13(d) has you delete market data when the agreement
  ends; the ledger's `check` records hold the price each check used, and its
  `reading` records the account's equity each day.
- **What the gateway does about it.** The model never gets a position's price, the
  account's equity, or the detail of a check that is worked out from a price: with
  one position, equity less cash gives its price. It still gets every verdict, and
  whether a limit is within 1% of the last trade is one bit of that price. Six
  proposals a day in one stock keep that coarse; they do not make it nothing. You see
  the details in the confirmation, which is shown to a person, and in the ledger.
- **Trading** (Customer Agreement; Terms and Conditions). Neither has a clause of its
  own for paper accounts.

## What had to be decided

- **Two hosts, not one.** Alpaca serves no prices on the paper host. Orders and
  account reads go to `paper-api.alpaca.markets` only. Prices come from
  `data.alpaca.markets` over a second connection that can only read. Nothing can be
  traded there. Both names are constants, checked again below the HTTP client.
- **Day trades and loss sales** are counted from the fills, since Alpaca gives
  neither. `opened_on` is the day shares were last added.
- **A stop reserves its shares**, so Alpaca takes no second exit beside it. Only a
  market flatten of the whole position is sent, after the stop's cancel is confirmed.
- **One open entry at a time.** The gate measures positions. The simulator fills at
  once; at Alpaca an order can wait, and a second entry would pass the same limits.
- **No borrowing.** An entry must fit in the account's own cash.
- **What a short needs is read when it is sent.** Equity, `shorting_enabled` and
  `multiplier` with the account, and `shortable` and `borrow_status` once more as the
  last request before the order. A field that is missing refuses the short.
- **What a short brought in is not cash.** `docs/orders-at-alpaca` values an opening
  short at its limit price, or 3% over the ask if that is more. The adapter takes 3%
  over the limit, and takes twice what the account is already short out of its cash:
  once for what the sale brought in, once as if it had been bought.
- **A stop can outlive its position**, when Alpaca buys in a recalled short or somebody
  closes it by hand. It would then open a position. The portfolio and `reconcile` warn,
  a new entry in that stock is refused, and once nothing is held `cancel_order` and the
  kill switch take it away.
- **What becomes of an option is booked as fills.** It closes at nothing, and the shares
  change hands at the strike. So cash, lots, losses and the ledger follow without a rule
  of their own. Such a fill has no order, counts as no day trade, and is only followed
  when the stock, the day, the count and the strike of both entries fit.
- **An option is marked at the middle of its quote**, which nobody has to pay. The width
  limit keeps the error small at entry; later it can be large.
- **Options orders are for the day.** One that waits overnight would meet other quotes.
- **A contract Alpaca does not show as one for 100 shares** is not opened. One that is
  held stops entries, and can be flattened.
- **Only a fill marked `sell_short` opens a short.** A plain sale from flat is a
  position nobody can explain, and stops entries until the owner has looked.
- **A stop is moved by Alpaca's own replacement**, never by a cancel and a new order.
  The reference allows it for the legs of a bracket. Of `oto` orders another page says
  "order replacement is not supported yet". If Alpaca refuses, the old stop stays and
  the answer says so. Only the price is sent, so the size cannot change.
- **Not known is not no.** An order whose answer was lost is looked for and never sent
  again. All but a flatten waits until it is found, or until a reconciliation at least
  two minutes later shows that Alpaca does not hold it.

## Corporate actions

| Action | Documented | What the adapter does |
| --- | --- | --- |
| Forward and reverse split | Two entries, `SPLIT` with `FSPLIT` or `RSPLIT` | Follows it when the shares taken away are exactly what was held and the result is what Alpaca shows. Lots keep their dates and total cost. |
| Symbol or CUSIP change | Two entries, `NC` with `SNC`, `CNC` or `SCNC` | The same. Exits and loss sales carry over to the new name. |
| Cash dividend | Cash only; a paper account does not simulate them | Nothing: no share moves. |
| Stock dividend | Two accounts of `qty` that disagree: the new shares, or the shares that earned it | Not followed. |
| Spin-off, merger, reorganisation, voluntary offer, journal, transfer | Examples only, or nothing | Not followed. |

Two things make this strict. The examples with a signed `qty` are for Alpaca's Broker
API; the Trading API's own reference says `qty` is present for dividends only. And the
paper-trading page does not say whether a paper account applies splits at all. If the
quantity is missing, a split is simply one more action that does not add up.

What is not followed stops entries, through the gate's reconciliation check, and exits.
A flatten stays possible because its size comes from Alpaca's own position, it is sent
as `sell_to_close`, and Alpaca refuses a sale past what it holds. It cannot open or add
risk. The confirmation says that cost, loss and day-trade status are not known. The
owner's `accept-position` then records a reviewed starting point.

The ledger records an action once the position follows from it. If Alpaca takes one
back, a second record says so and the first no longer counts.

Of a short it is not documented which entry has which sign. Both readings are tried, and
one counts only when it gives what was held and what Alpaca shows. The buy stop of a
short is on no list of orders that a split adjusts. After a forward split it can stand
at its old price, far above the new one. Such a stop counts as none: the portfolio and
`reconcile` name it, with the price it belongs at.

Resting stops: one page says forward splits adjust sell stops and reverse splits cancel
all good-till-cancelled orders. Another says that orders of a group, which an attached
stop is, are neither adjusted nor cancelled. So nothing is assumed: the warning counts
the shares a working stop covers, and reconciliation reports a stop that is not as sent.

## An entry that fills in part

No documented order closes the gap. An `oto` order must be `day` or `gtc`, so it cannot
be fill-or-kill, and its stop sleeps until the entry has filled in full. What is done
instead, in this order: wait 15 seconds; cancel the rest; go on only once the order
reads `canceled`, after which nothing more of it can fill; read the fills; send a stop
for exactly what filled. It cannot oversell: the attached stop went with the entry, the
count is final, the sale is `sell_to_close`, and Alpaca must show that many shares free.
It is sent only while nothing in that stock has been sold or split since the entry
filled, because after that nobody can say whose shares are left, or at what price. Its
ID follows from the entry's, and another is sent only once the last is known to have
ended. It passes the gate, and is sent only if the text the person confirmed contained
the sentence about it.

The gap is then the seconds this takes. It is longer when the gateway stops in between
(it finishes the job when it starts again), when a cancel is not confirmed, or when the
gate refuses the stop.

## Only a real account can prove

- That a paper account's number starts with `PA` and its key ID with `PK`. The first
  rests on the reference's example, the second on common use and no page read here.
  If either is wrong the adapter refuses to start.
- That real answers have the documented shapes. Save a few from your paper account
  outside this repository and run `check_recording(endpoint, body)` on each.
- That a stop stays `held` until its entry fills, that nested lists show replaced
  stops, and how fast fills show after an order reads as filled.
- What `last_equity` and `balance_asof` hold on an account's first day, and that the
  date is the last trading day's. On any other value the daily-loss check fails every
  entry; a close still goes through.
- That IEX trades often enough in your symbols to pass your freshness limit.
- Whether a paper account applies splits and name changes, and with which entries.
- Whether Alpaca takes the follow-up stop the moment the entry reads `canceled`.
- Whether Alpaca replaces the stop of an `oto` order at all, and what the old and the
  new one read as in between.
- Whether each leg of an `mleg` fills under its own order ID (the adapter takes either),
  and whether a part fill keeps the legs in step.
- The signs of `qty` in `OPEXP`, `OPEXC`, `OPASN` and `OPTRD`, whether both entries of a
  pair carry one ID, whether `net_amount` is filled in, and which day `date` names when an
  option is assigned overnight. If any differs, the position waits for `accept-position`.
- Whether a paper account ever assigns early, and closes options on their last day.
- Whether every fill of an option names an order that the order list shows. One that
  does not is kept out of the ledger, and the option is named as a difference.
- How an option on a stock that split looks, in the contract list and in the positions.
- How far the indicative quotes stand from the real ones.
- Whether Alpaca takes a market order to close options while the market is closed.
- For a short: the sign of `qty`, `qty_available`, `cost_basis` and
  `short_market_value` (the adapter believes only `side`), whether a paper fill is
  marked `sell_short`, and which of a split's two entries adds shares.
- Whether a paper account lists `borrow_status` as the live one does, and whether it
  ever buys in a short. A forced purchase has no documented mark of its own.
- Whether Alpaca cancels the stop of a short it buys in, and takes a fraction of a share
  as a cover, which a reverse split can leave.
- Whether a buy stop of an `oto` short behaves as a sell stop does.
- Whether a paper fill is anything like a real one. It is not evidence of slippage.
