# Options on the Alpaca paper account: the plan

Nothing here is built yet. Alpaca's pages were read on 2026-12-25, all under
`https://docs.alpaca.markets/us/`. No account was used.

## What Alpaca documents

| Topic | Page | What it says |
| --- | --- | --- |
| Levels | `docs/options-trading` | 1: covered calls, cash-secured puts. 2: bought calls and puts. 3: spreads. Paper has options on by default. `options_trading_level` on the account is the one in force. |
| Orders | `docs/options-trading` | Whole contracts, `day` or `gtc`, no extended hours. `stop` and `stop_limit` for one leg only. |
| Several legs | `docs/options-level-3-trading` | `order_class: mleg`, up to 4 legs, ratios in lowest terms, no share leg. Legs "fill together or not at all". Accepted "only if all its legs are covered within the same MLeg order". |
| Prices | `docs/historical-option-data` | The free feed is "Indicative": "the quotes are not actual OPRA quotes, they're just indicative derivatives", and trades are 15 minutes late. OPRA "is only available to subscribed users". |
| Expiry day | `docs/options-expiration-0-dte-faq-1` | Opening orders stop at 3:15 PM New York (3:30 for broad ETFs). From 3:30 (3:45) Alpaca may close positions the account cannot support, and may cancel a working close to do it. With only the short leg within 0.5% of its strike it closes the short alone. |
| Exercise | same | A long option $0.01 or more in the money is exercised if the account can support it. |
| Short stock | same | "Alpaca does not allow exercise or assignment that would result in a short stock position", and may close the option instead. |
| Records | `docs/non-trade-activities-for-option-events` | `OPEXC`, `OPASN`, `OPEXP` take the contracts away, `OPTRD` moves the shares at the strike. In the examples both entries of a pair carry the same ID. |
| Records on paper | `docs/options-trading` | "While your balance and positions are updated instantly, NTAs on PAPER will be visible in the Activities endpoint only the next day". |
| Contracts | `reference/get-options-contracts` | `multiplier` is for the premium, `size` for the shares, and `size` "should not be used as a multiplier". `deliverables` lists what an adjusted contract delivers. |

## Decisions, and why

1. **Structures.** Bought calls and puts; debit and credit spreads as one `mleg` order;
   covered calls; cash-secured puts. All legs of an order share one expiry. The gate
   already refuses the rest. The adapter also checks `options_trading_level`.
2. **Entries are limit orders for the day.** An option carries no attached stop: Alpaca
   takes none. The most it can lose is known at entry, and the confirmation shows it.
3. **A spread is closed as a whole, as one `mleg` order.** The gate refuses to sell the
   long leg first. A covered call goes in two steps, the call and then the shares.
4. **A quote has a bid and an ask.** Missing, crossed, zero or wider than an owner limit
   is a refusal for an entry. The limit is new in `risk.yaml`, and its template value
   refuses everything.
5. **Only standard contracts:** `size` 100, `multiplier` 100, one deliverable, which is
   100 shares of the stock. Anything else is refused as an entry. One that becomes so
   while held is named, and only a flatten goes on.
6. **Nothing is opened on its expiry day**, whatever the strategy says, and a held
   option near expiry is named in the portfolio and `reconcile` from a day before. The
   text says what Alpaca may do by itself.
7. **Expiry, exercise and assignment are recorded, never guessed.** A contract that is
   gone with no entry yet stops entries, as any unexplained position does. On paper
   that is every such event until the next day. A contract that has expired is said to
   have expired. The rest of the account can still be flattened.
8. **Early assignment.** A covered call takes the shares away at the strike. A
   cash-secured put brings shares. A call spread leaves the account SHORT the stock
   beside its long call: that is the case to say loudest, with a cover as the way out.
9. **Dividends.** The holder of a sold call can take the shares the day before a stock
   goes ex. The gateway has no dividend calendar, so the confirmation of a covered call
   says so in general words.
10. **The simulator** does the same: expiry at the close, exercise at $0.01, and an
    assignment a test can ask for on any day.

## Decisions that are the owner's

- **Which prices.** Without a paid subscription the only option quotes are indicative
  ones, which Alpaca says are not the real quotes. Either options wait for OPRA, or the
  paper account runs on indicative quotes and every confirmation and result says so.
  Proposed: refuse without OPRA unless the owner sets a switch, off by default.
- **How wide a quote may be**, as a share of its middle.

## Order of work

1. Gate: closes made only of buys, the quote check, the search over every size.
2. Shapes and symbols: contracts, quotes, positions, the four kinds of entry.
3. Walk: contracts and shares together, across expiry, exercise, assignment, splits.
4. Orders: single leg, `mleg`, closing, flatten, kill switch, part fills.
5. Simulator, reconciliation, ledger, what the person sees.
6. Review by agents that have not seen the conclusions, then fixes, then a second one.

## Only a real account can show

- Which entries a paper account posts for expiry, exercise and assignment, their signs
  and their IDs, and whether the two entries of a pair really share one.
- Whether the legs of an `mleg` fill as separate entries, under which order ID, and
  whether a part fill keeps the legs in step.
- Whether paper assigns early at all.
- What a contract looks like after a split or a special dividend.
- How wide indicative quotes are beside real ones.
