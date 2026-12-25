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
| `reference/patchorderbyorderid-1` | A replacement is a new order with a new ID. The adapter never replaces one; it reports one made by hand. |
| `reference/getaccount-1` | Balances and blocks. The day-trade count and the pattern-day-trader flag are gone. The example of a paper account is numbered `PALPACA_123`. |
| `reference/getallopenpositions` | `qty_available`: shares no open order reserves. No opening date is given. |
| `reference/getaccountactivitiesbyactivitytype-1` | Fills, 100 a page, `page_token`. `sell_short` is a side of its own. |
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
- **Not known is not no.** An order whose answer was lost is looked for and never sent
  again. All but a flatten waits until it is found, or until a reconciliation at least
  two minutes later shows that Alpaca does not hold it.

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
- Whether a paper fill is anything like a real one. It is not evidence of slippage.
