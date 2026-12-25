# Prior art: what established open-source projects already do well

Reviewed 2026-12-11 from each project's GitHub page and its own docs. Star
counts are as shown that day. Each finding says what we take, what we already
do, and what we leave. "Adopted" means it is in the code now; "Planned" items
are ordered by value to us.

| Project | Stars | Overlap with QuantFlux |
| --- | --- | --- |
| freqtrade/freqtrade | 57.8k | Look-ahead and recursive analysis, protections, dry run |
| microsoft/qlib | 51.0k | Point-in-time storage of revised data |
| nautechsystems/nautilus_trader | 32.2k | Risk engine on the order path, trading states |
| polakowo/vectorbt | 10.1k | Vectorized parameter grids (fair-code licence) |
| ranaroussi/quantstats | 8.0k | Return-series metrics and tear sheets |
| SQLMesh/sqlmesh | 3.4k | Plans, change categories, virtual environments |
| dgunning/edgartools | 2.9k | SEC Forms 4 and 13F, identity, rate limits, MCP |
| skfolio/skfolio | 2.7k | Walk-forward with purging and embargo |
| sodadata/soda-core | 2.5k | YAML data-quality contracts |
| dbt-labs/metricflow | 1.9k | Semantic layer, semi-additive measures |
| duckdb/dbt-duckdb | 1.4k | The plugin our raw loader uses |
| alpacahq/alpaca-mcp-server | 1.2k | MCP over a broker |
| datacontract/datacontract-cli | 1.1k | ODCS lint, test, breaking-change check |
| stefan-jansen/alphalens-reloaded | 710 | Factor evaluation before strategy backtests |

OpenBB (76.3k) was looked at for its provider "fetcher" pattern, but its
architecture page returned 404, so nothing is taken from it here.

## Adopted

**Look-ahead check on every backtest (freqtrade `lookahead-analysis`).**
Freqtrade reruns each signal with less data and flags any column whose values
differ from the full run. `backtest.check_lookahead` does the same for our
features: before a run, it recomputes the feature on up to 20 decision days
with every later bar cut off (`Bars.until`) and refuses the run if any value
changes. Warehouse features are already point-in-time by `available_at` in
SQL; this guards the bar-based ones and any feature written later.

**Kill switch as a reducing state (NautilusTrader `TradingState`).** Nautilus
has `ACTIVE`, `REDUCING` (only orders that shrink a position) and `HALTED`
(cancels only). Our kill switch already behaves like `REDUCING`:
`check_kill_switch` refuses entries, and `check_closes_position` proves an exit
only shrinks a held position. Nothing to change; the comparison confirms the
design.

**Factor evaluation before strategy backtests (alphalens).** Alphalens judges a
factor by forward returns per quantile, information coefficient and turnover
before any portfolio is built. `evaluate.py` does so with block-bootstrap
intervals and a Bonferroni adjustment for every test recorded on the same days.

**Embargo in walk-forward (skfolio, after López de Prado).** skfolio's
`WalkForward` drops `purged_size` observations at the end of each training
window. A strategy's `split.embargo_days` leaves the same gap before each
validation year and before the sealed window.

**Protections against re-entry (freqtrade).** `CooldownPeriod` and
`StoplossGuard` are pure checks in `gate.py`, `cooldown` and `stoploss_guard`,
with the owner's limits in `config/risk.yaml`. The drawdown and daily-loss checks
already covered `MaxDrawdown`.

**Semi-additive measures (MetricFlow, by way of health-data-registry).** A balance
such as shares held is summed across managers within one quarter, never across
quarters. A measure that adds rows up declares `non_additive`, and a metric that
would sum it across that column does not load.

**Breaking-change check (datacontract-cli, by way of health-data-registry).**
Every change to a contract is classified by the ODCS paths it touches, and its
version must rise by what the class requires (`make contract-versions`).

**Show what changed before LATEST moves (SQLMesh, by way of
coffee-data-tracker).** Each build stores a diff against the one it replaces, a
mart that shrinks holds LATEST, and a serving log records every move and rollback.

**Read every value, and say which could not be read (health-data-registry).**
Staging uses `TRY_CAST`, and one generated test per raw contract lists what it
left empty. Contract SQL is parsed before it is used and may only read the
contract's own table.

**Exact sessions (exchange_calendars).** `calendars/nyse.yaml` declares the NYSE's
closures and early closes from 2016 to 2028: the coming years read from NYSE's own page, the 3,016 sessions
to 2027 compared with exchange_calendars. The price rules, the fetcher and `quantflux-status` read it.

**Save first, check after (health-data-registry).** `quantflux-ingest` keeps every
response before it is read, checkpoints each one, and gives a manifest only to a
load that passes. Two differences are deliberate: a failed error rule never
reaches LATEST here, where the registry serves it with a notice, and httpx stays
the transport because vendor keys arrive through the session's proxy.

**A line-by-line audit of both registries (24 December 2026).** Both codebases were read against ours, and what
could put bad data in or give a wrong answer was taken: refusing a load that lost half its rows, and setting an accepted
file aside (coffee-data-tracker's `importers.py`); a check for columns a file leaves empty, a test that sees every rule
fail, a build lock, private-only backup and a scheduled run (health-data-registry's `quality.py`, `naming.py` and
`fill-private.yml`); counting past rows that changed, not only totals (coffee-data-tracker's `release_changes`).

Left out on purpose, because one owner reads this and nothing is published: trend bands across builds, sealed question
sets that score model answers, registers of open questions and expected failures, contracts for FRED, company facts and
Alpaca, strict typing in CI, copy-paste checks, and everything for a public site or many contributors.

**Paper by default, toolsets narrow (alpaca-mcp-server).** Alpaca's server is
paper unless `ALPACA_PAPER_TRADE=false` and limits tools with
`ALPACA_TOOLSETS`, but has no per-order confirmation: its README asks people to
review what the model proposes. We go further on both counts (live refused
until a reviewed adapter; elicitation on every order), which is hard rule 2.

## Planned, in order

1. **Point-in-time fundamentals by revision (qlib PIT).** Qlib stores each
   revision as its own row keyed by publication date and period, so an as-of
   read takes the latest row published by then. `get_fundamentals` already
   reads by acceptance time from snapshots; moving companyfacts into a
   contract and a mart keyed by (concept, period, accession, accepted_at)
   would put it on the same contract-driven path as Forms 4 and 13F.
2. **Recursive analysis for long lookbacks (freqtrade `recursive-analysis`).**
   Freqtrade recomputes indicators with different warm-up lengths and reports
   variance on the last row. Our momentum feature returns None until it has
   its full lookback, so it cannot drift; add the check when a feature with an
   exponential or recursive warm-up arrives.

## Second round, 2026-12-24

| Project | Stars | Licence | What it has that we lack |
| --- | --- | --- | --- |
| QuantConnect/Lean | 23.2k | Apache-2.0 | A security identity that outlives a ticker change |
| pst-group/pysystemtrade | 3.7k | GPL-3.0 | No-trade buffers |
| unitedstates/congress-legislators | 2.5k | CC0 | Committee membership (current only) |
| stefan-jansen/zipline-reloaded | 2.1k | Apache-2.0 | Fills capped by volume, dated symbol map |
| bashtage/arch | 1.7k | NCSA | Tests of a whole grid of variants at once |
| bashtage/linearmodels | 1.1k | NCSA | Errors that allow for overlapping events |
| OpenSourceAP/CrossSection | 1.1k | GPL-2.0, data CC BY 4.0 | Returns of 212 published predictors |
| gerrymanoim/exchange_calendars | 702 | Apache-2.0 | Exact NYSE sessions and early closes |

Candidates from this round, in order of value:

1. **Dated security identity.** Today a renamed ticker looks like a delisting
   to the backtester, and a reused one joins two companies. The SEC's
   fails-to-deliver files give (date, CUSIP, symbol) twice a month from 2004;
   storing them as sent and deriving date ranges would also let 13F crowding
   be read by ticker. They list only securities with fails, so coverage has
   holes.
2. **Earnings events without text parsing.** The SEC's submissions JSON lists
   each 8-K's item numbers and acceptance time. Item 2.02 dates an earnings
   release, and the market-adjusted return around it measures the surprise
   without analyst estimates (OpenSourceAP's `AnnouncementReturn`).
3. **Compare a signal with published ones (OpenSourceAP).** Its long-short
   returns end in 2025 and our price history starts in 2024, so this waits for
   a longer price history.
4. **No-trade buffer (pysystemtrade).** Trade only when a holding is more than
   10% away from its target, which saves spread and short-term tax. Its code is
   GPL, so the idea would be written afresh.
5. **Joint test of all variants (arch).** Our deflated Sharpe uses the number
   of trials; `SPA` and `StepM` also use how the variants move together. This
   needs each variant's daily returns to be kept.
6. **Volume-capped fills (zipline).** Our backtest fills any size.

Not worth copying: TradingAgents and ai-hedge-fund (no order gate or measured
edge), RD-Agent (mines factors and mentions no correction for the number
tried), Great Expectations and Elementary (they overlap our contract rules),
mlfinlab (all rights reserved), backtrader (last release 2023).

## A source that waits for the owner: FINRA short interest

FINRA's website terms (9 November 2023) bar building a database, bulk copying
and use with AI or trade-predicting models, so its files are not fetched. The
API terms are different. Short interest and Reg SHO volume are in the
`otcMarket` group, for which the Specific Terms for Equity Data allow
non-commercial personal use (2.2) and derived data (2.4) and rank above the
general terms. But the API may be used only with a credential FINRA issues
(3.4), and only the account holder can accept those terms. Read 2026-12-24.
Next step: the owner opens a free individual account, then a connector goes
through the API only, never the files.

## What a trade costs: a proposal

Measured 2026-12-25: `half_spread_bps` has a median of 12 to 18 basis points in every size group, from stocks trading
over $1bn a day to those under $200,000. Its rank correlation across symbols is 0.93 with volatility and -0.01 with
dollar volume. A simulated price with no spread at all, moving 1% to 3% a day, gives a mean of 12 to 33 and zero on half
the days. Over 21 bars the estimate is noise around volatility, so no filter mends it.

**Source.** "A characterization of market quality for small capitalization US equities" (Collver, SEC Division of
Trading and Markets, September 2014), Tables 4 and 5: effective spreads and dollar volume of the same 30 groups of
stocks, by size and price, in 2013. The SEC allows its site's content to be copied and distributed. Half the relative
effective spread, in basis points, as the range over the five price groups:

| Market value | Median dollar volume a day | Median half-spread | Mean half-spread |
| --- | --- | --- | --- |
| under $100m | $8,000 to $25,000 | 50 to 62 | 62 to 88 |
| $100m to $250m | $178,000 to $307,000 | 18 to 32 | 24 to 46 |
| $250m to $500m | $573,000 to $1.1m | 8 to 19 | 12 to 26 |
| $500m to $1bn | $1.7m to $3.0m | 5 to 11 | 7 to 13 |
| $1bn to $2bn | $5.3m to $10.3m | 4 to 10 | 4 to 12 |
| $2bn to $5bn | $13.6m to $20.6m | 2 to 11 | 3 to 11 |

**Proposal.** A declared table of half-spread by trailing median dollar volume, read from these figures, never below half
a cent over the price (half the one-cent tick). Three columns, set before any result is seen: low (the median of the
least costly price group), middle (the mean of the middle one), high (twice the middle). It is an assumption, labelled so in every report, and a
strategy passes only if it passes under the high one.

Its limits: the figures are from 2013, for US companies of $2 a share or more and up to $5bn, so not for funds or the
largest stocks, where the tick floor would stand alone; they hold for small orders; and a dollar of volume then is not a
dollar now. A measured source exists in the monthly Rule 605 reports, which give effective spreads per stock, but each
market center publishes its own and each site's terms need a review first.

## Longer price history waits for the owner

Read 2026-12-25 on each vendor's own pages; prices are for one individual, in US dollars. The lake holds two years,
which can only show very large effects. Simulated with the evaluator's own test, four hypotheses counted and an IC that
varies by 0.10 to 0.20 between windows, a 21-day signal needs a mean rank IC of about 0.08 to 0.16 over two years to
pass four times in five, 0.05 to 0.09 over five years and 0.03 to 0.06 over eleven.

| Source | Price | From | Delisted names | On ending |
| --- | --- | --- | --- | --- |
| Sharadar Prices, direct | $39 a month, $299 a year | Dec 1997 | listed and delisted | delete in 30 days, or keep the copy after paying a full year |
| Norgate Platinum | $630 a year | 1990 | included | delete everything; derived data may be kept |
| Massive Developer | $79 a month | 10 years back | in the daily files | delete what the lower plan does not serve, in 30 days |
| Massive Advanced | $199 a month | Sep 2003 | in the daily files | the same |
| FirstRate Stocks Complete | $499.95 once | Jan 2000 | 7,000, "not the complete universe" | perpetual licence |
| Alpaca Basic | free | 2016 | not stated | delete in 5 business days |

- **Alpaca is refused**, not only waiting: `catalog/alpaca-stocks-daily.yaml` quotes the terms and carries
  `fetch_refused`. It needs a Use Declaration that names non-display use, or Alpaca's written consent to store bars.
- **Sharadar** lets a model on a machine the owner controls process the data, but a hosted AI service only "limited
  excerpts", never a security's full history, so its entry would be `raw_to_model: false`.
- **Norgate** bars public AI services used through a personal account with its content.
- Also read: EODHD ($19.99 a month, no dividends or splits for names delisted before 2018), Tiingo ($30 a month,
  delisted names only while their ticker is not reused), Databento and Intrinio (dearer), CRSP (no individual plan).

## Considered and left

- **edgartools for Forms 4 and 13F.** It parses individual filings into
  objects and enforces SEC's 10 requests a second, with caching. We read the
  SEC's own bulk data sets instead: tab-separated tables with published keys
  need no parsing of filing XML, which keeps hard rule 4 (no extraction into
  stored data) simple to prove. Its `set_identity` mirrors our required
  `QUANTFLUX_SEC_USER_AGENT`.
- **vectorbt's broadcast grids.** Fast, but its licence is Apache 2.0 with the
  Commons Clause, and our backtests are small enough that clarity of the cost
  and tax ledger matters more than speed.
- **quantstats tear sheets.** Useful presentation, but its metrics are point
  estimates. Our reports lead with intervals and a deflated Sharpe; a tear
  sheet could be added later as a view of the same series.
- **Soda checks.** Overlaps with the dbt tests our contracts already generate.
  Its freshness check syntax was not in the README, so nothing is taken yet.
- **dbt-duckdb `external_location`.** Our plugin must check each zip's hash
  before reading it, which a plain external location cannot do, so the custom
  plugin stays.
