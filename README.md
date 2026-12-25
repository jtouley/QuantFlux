# QuantFlux

QuantFlux is a personal stock research and order-checking tool you use through an
AI assistant, over MCP (the Model Context Protocol). It answers questions from
SEC filings, market prices and interest rates with the source of every number, and
no live order may leave it without passing a risk gate and your own confirmation.

**Status:** orders go to a simulator only. No live or paper broker is connected,
and live mode is refused. This is personal research, not advice, and nothing here
is sold, shared or republished.

It runs two MCP servers:

- `quantflux-research` answers research questions, read-only, from a local store
  of primary sources (the "lake").
- `quantflux-exec` is the gateway every order passes through.

**On this page:**
[Run the research server](#run-the-research-server) ·
[Sources](#sources-and-keys) ·
[Settings](#settings) ·
[Get a source into the lake](#get-a-source-into-the-lake) ·
[Back up and refresh](#back-the-lake-up-and-refresh-it-on-weekdays) ·
[Fundamentals](#query-point-in-time-fundamentals) ·
[Regime](#load-fred-and-read-the-regime) ·
[Insiders and 13F](#insider-activity-and-13f-crowding-contracts-dbt-and-metrics) ·
[Prices](#daily-prices-massive-and-alpaca-once-keyed) ·
[Judge a signal](#judge-a-signal-before-backtesting-it) ·
[Backtest](#backtest-a-strategy) ·
[Orders](#run-the-exec-gateway-simulated-broker) ·
[Develop](#develop)

## Run the research server

You need Linux or macOS and [uv](https://docs.astral.sh/uv/), which brings
Python 3.13. From the repository root:

```sh
uv sync --locked
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_SEC_USER_AGENT="Your Name your-email@example.com"
uv run --locked quantflux-ingest sec-companyfacts 320193    # Apple, by its SEC number (CIK)
uv run --locked quantflux-ingest sec-submissions 320193
uv run --locked quantflux-status
uv run --locked quantflux-research
```

For a stdio MCP client, set the command to `uv` and the arguments to
`["--directory", "/absolute/path/to/quantflux", "run", "--locked", "quantflux-research"]`.

The server exposes `list_sources`, `describe_dataset`, `list_caveats`,
`get_provenance`, `get_fundamentals`, `get_regime`, `get_insider_activity`,
`get_insider_event_returns`, `get_crowding`, `get_prices`, `screen_stocks`,
`evaluate_signal` and `backtest`.
Catalog entries report `loaded: false` and null provenance until a local snapshot
is available. MCP calls require no network access or credentials.

## Sources and keys

| Source | What it holds | Needs | Weekly or daily job | Backed up |
| --- | --- | --- | --- | --- |
| `sec-companyfacts`, `sec-submissions` | One company's reported figures and filing times | `QUANTFLUX_SEC_USER_AGENT` | no | no |
| `sec-insider-transactions` | Insider trades (Forms 3, 4 and 5) | `QUANTFLUX_SEC_USER_AGENT` | Sundays | yes |
| `sec-form13f` | Institutional holdings | `QUANTFLUX_SEC_USER_AGENT` | Sundays | yes |
| `massive-stocks-daily`, `massive-splits`, `massive-dividends` | Daily US stock prices, splits and dividends | `QUANTFLUX_MASSIVE_API_KEY` | weekday evenings | yes |
| `fred-vixcls`, `fred-baa10y`, `fred-nfci` | Volatility, credit spread and financial conditions | `QUANTFLUX_FRED_API_KEY` | no | no |
| `alpaca-stocks-daily` | Daily prices per symbol, stored but not used yet | `QUANTFLUX_ALPACA_KEY_ID`, `QUANTFLUX_ALPACA_SECRET_KEY` | no | no |

Each source's terms, caveats and URL are in its file under `catalog/`. "No" in the
job column means you load it yourself: the regime refuses a FRED copy over 48 hours
old, and order entries with it.

## Settings

| Variable | Used by | What it is |
| --- | --- | --- |
| `QUANTFLUX_LAKE` | every command | Full path of the lake. Give both servers the same one |
| `QUANTFLUX_RISK_CONFIG` | `quantflux-exec` | Your limits (default `config/risk.yaml`) |
| `QUANTFLUX_STRATEGIES` | `quantflux-exec` | Your strategy files (default `strategies`) |
| `QUANTFLUX_SIM_STATE` | `quantflux-exec` | The simulator's starting cash and quotes. Required |
| `QUANTFLUX_EXEC_PAPER_AUTOCONFIRM` | `quantflux-exec` | `1` skips the confirmation prompt, for paper trading only |
| `HF_TOKEN` | `quantflux-backup` | A Hugging Face token that can write your private datasets |

## Get a source into the lake

`quantflux-ingest <source>` loads any catalogued source. covenant does the work:
save first, check after.

- Every response is saved as sent under `raw/<sha256>` and listed in
  `landing/<source>/<load>.json` before anything reads it.
- Only then is the load checked. One that passes gets a manifest under
  `manifests/<source>/`, which is all that builds and tools ever read. One that
  fails keeps its bytes, names its `problem` in the landing file and gets no
  manifest, so no build can pin it.
- An interrupted load goes on from `crawl_state/` on the next run and asks for
  nothing twice. A checkpoint older than an hour is dropped, because a paged
  list may have changed since (`ingest:` in `covenant.yaml`).
- `quantflux-ingest --reparse <source> <load>` checks a landed load again from
  disk, for when the check was wrong and the data was not.
- A load with under half the rows of the accepted copy of its period is refused,
  as is a daily file fetched before 8 pm New York time that day, one with fewer
  rows than it says it has, and an SEC table with a header and no rows. When a
  drop is right, take it with `--reparse <source> <load> --accept-drop WHY`.
- `quantflux-ingest <source> --reject <version> --reason WHY` sets an accepted
  file aside: the file of its period before it takes its place, and the decision
  stays in `rejected/<source>.jsonl`. `--restore` takes it back.
- A publisher that asks for a pause gets it, up to five minutes; past that the
  load ends and goes on at the next run. A file that is not there (404) does not
  stop the loads after it.

The lake is `QUANTFLUX_LAKE`, as a full path, or `lake/` when a command runs from
the root of a checkout. Anywhere else the research commands refuse to start, so
private vendor files never land in a folder Git might take. `quantflux-exec` and
`quantflux-exec-admin` do not refuse yet: they use `lake/` under whatever folder
they run in, so always set `QUANTFLUX_LAKE` for them.

A source is a catalog entry plus an adapter type; the type's own settings live in
the entry's `source:` block. Requests are paced per site across every process
that shares the lake. Other machines and tools that call the SEC share its
10 requests a second separately.

`quantflux-status` says what needs you, and exits 1 when something does: a source
overdue for its catalog `refresh` (`weekdays` sources by the NYSE calendar, with
each missing session of the daily files counted), a load that was refused or never
finished, a quarter no SEC file covers, a warehouse that lacks newer files or was
built under other contracts, a build that failed since the last good one, or a held
build. A source never
loaded is not in use, so it is never overdue. `list_sources` and
`describe_dataset` carry the same two facts for a source with an accepted load.

## Back the lake up, and refresh it on weekdays

`quantflux-backup push` copies the sources marked "backed up" above, and the record
of tests spent, to private Hugging Face datasets in the token owner's account.
`quantflux-backup pull` fills a new machine from them. Everything else stays on this
machine, results and the order ledger included. `remote:` in `covenant.yaml` says
which source goes to which dataset. Install it
with `uv sync --locked --extra backup` and set `HF_TOKEN`.

- Each run first asks Hugging Face whether the dataset is private. A public one
  is refused and a missing one is created private.
- Raw bytes go before the manifests that name them. Pull overwrites nothing, and a
  build checks each raw file's hash wherever it came from.
- `quantflux-lake-records` keeps what cannot be fetched again: trials, looks,
  sealed scores and the serving log. The order ledger is never sent.

`.github/workflows/refresh.yml` keeps the datasets up to date. GitHub runs a
schedule only from `main`, and turns it off after 60 days without activity
in the repository.

- **Prices, every weekday evening:** pull, fetch what is due, push, build with every
  rule, report the status. Needs the secrets `HF_TOKEN` and
  `QUANTFLUX_MASSIVE_API_KEY`.
- **SEC data sets, every Sunday:** fetch any file the lake does not hold
  (`quantflux-ingest <source> --new`) and push. Needs `HF_TOKEN` and
  `QUANTFLUX_SEC_USER_AGENT`, the contact the SEC asks for.

A job without its secrets says so and still ends green, so look at its log once after
setting it up. This repository is public, so the
jobs print counts and rule names only and keep no artifacts. They serve nothing:
run `quantflux-backup pull` and `quantflux-build` where the research server runs.

## Load SEC company facts

```sh
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_SEC_USER_AGENT="Your Name your-email@example.com"
uv run --locked quantflux-ingest sec-companyfacts 320193
uv run --locked quantflux-ingest sec-submissions 320193
```

The manifest holds the CIK, endpoint, retrieval time, hash and dataset version. The
MCP server reports the latest manifest across CIKs from the same `QUANTFLUX_LAKE`
directory. Its `loaded` flag says whether any load has been accepted.

## Query point-in-time fundamentals

Load both datasets for the same CIK. Call `get_fundamentals` with a taxonomy,
concept, unit, inclusive fiscal end-date range, and timezone-aware cutoff.

```json
{
  "cik": "320193",
  "taxonomy": "us-gaap",
  "concept": "Assets",
  "unit": "USD",
  "period_start": "2024-01-01",
  "period_end": "2024-12-31",
  "as_of": "2025-01-31T21:00:00Z",
  "revision": "first_filed"
}
```

The tool joins by SEC accession number and includes filings accepted at or before
the cutoff. Use `latest_as_of` to include revisions available by that time.
Each result identifies both snapshots. Values are exact decimal strings.
By default the tool reads the most recent snapshots for the requested CIK. To
replay a query, pass the `companyfacts_version` and `submissions_version` values
from its result manifests. Use `get_provenance` with a source ID and dataset
version to inspect any retained manifest. Submissions loads fetch the
issuer's listed historical archives and record each archive's URL, retrieval time,
and SHA-256 in the parent manifest. The result counts facts excluded for missing acceptance timestamps.
Each `get_fundamentals` result is recorded in the lake under `results/` and
returns a `result_id`. Order proposals cite these IDs as evidence.

## Load FRED and read the regime

`get_regime` says whether the market is calm or stressed. It ranks the latest
VIX close, the Baa corporate spread over 10-year Treasuries, and the Chicago
Fed's NFCI against their own past 10 years. The regime is stressed when at least
two of the three reach the 80th percentile. Those thresholds live in
`semantic/regime.yaml` and are an untested starting point, so validate them
before relying on them. Realized volatility from price bars is not included yet.

All three series are copyrighted and need citation, so they are catalogued as
private. Get a free key from FRED, then:

```sh
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_FRED_API_KEY=...   # never stored: manifests omit it
for series in fred-vixcls fred-baa10y fred-nfci; do
  uv run --locked quantflux-ingest "$series"
done
```

A regime read fails, rather than guessing, when a snapshot is more than 48 hours
old, a series' latest observation is stale, or a series has under 250
observations. Each result is recorded under `result_id` for an order proposal
to cite.

## Insider activity and 13F crowding: contracts, dbt and metrics

Form 3/4/5 and Form 13F come from the SEC's quarterly bulk data sets. Nothing
between the raw zip and an answer is hand-written SQL:

- `contracts/*.odcs.yaml` (ODCS v3.2.0) describe each publisher table: every
  column's type, the publisher field it reads, date formats, flag values, keys
  and foreign keys. `contracts/models/*.odcs.yaml` describe the intermediate
  models and marts: each column is passed through, taken from a linked model
  (`from`, joined over a declared foreign key) or derived (`expression`), with
  an optional `grain` and `filter`.
- `quantflux-contracts` generates `transform/models/` from them: staging SQL,
  model SQL, and dbt schemas with enforced contracts, not-null, unique-key and
  relationship tests. `quantflux-contracts --check` (and the test suite) fails
  when the committed files drift from the contracts.
- `quantflux-build` pins the newest file of each period, runs `dbt build`
  against those files only (the dbt-duckdb plugin checks each zip's SHA-256
  before reading it), and moves `lake/builds/LATEST` only when every model and
  test passes.
- A build is named by the hash of everything it read (raw files, contracts, dbt
  project, code and engine versions), so the same inputs give the same id and are
  reused. `--rebuild` builds them again and proves the tables come out the same.
- Every move of LATEST is a line in `lake/builds/serving_log.jsonl`. Rows
  are matched by their contract's key, so new days never hide old rows: LATEST
  stays where it is when more than 1% of the rows a mart had are gone, or hold
  other values with no contract change to explain them, until you accept it with
  `--accept-shrink --reason`. A build that was rolled back is not served again by
  the next run, and two builds of one lake never run together. `--rollback <id> --reason` serves an earlier
  build that passed, and `--diff [a] [b]` shows the contracts, inputs, row counts
  and columns that changed. A failed build leaves `failure.json`.
- `semantic/metrics/*.yaml` define the tools' questions. `query.py` compiles
  them to parameterized SQL, checking every column against the mart's
  contract. A measure that adds rows up names the column it must not be added
  across (`non_additive`), such as the quarter a 13F position is held at, and a
  metric that would do so does not load. Answers come back as CSV with the SQL that ran, a method line,
  caveats, and the build's provenance down to each raw file's hash.
- An answer also says what its data does not reach (`data_from`, `data_through`,
  `not_covered`): no insider trades in a window the files do not cover yet is
  missing data, not no trades. A total says how many lines had no value, a change
  is blank when the quarter before it is missing, and a warehouse built under
  other contracts answers nothing until it is rebuilt.

```sh
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_SEC_USER_AGENT="Your Name you@example.com"
uv run --locked quantflux-ingest sec-insider-transactions --list
uv run --locked quantflux-ingest sec-insider-transactions 2026q3_form345.zip
uv run --locked quantflux-ingest sec-form13f 01jun2026-31aug2026_form13f.zip
uv run --locked quantflux-build
```

With every 13F data set since 2013 a build takes about 20 minutes, 35 GB of free disk
(14 GB of it only while it runs) and 8 GB of memory.

Managers file 13F values in dollars or in thousands whatever the form asks, and
some swap columns or repeat a report. The `int_13f_*` models settle that in
steps, each one contract:

1. A filing is in the unit that puts its lines within a factor of 2 of what other
   managers reported for the same securities: half its lines for the unit the form
   asks for, 70% for the other. Where neither fits, it is not used.
2. A filing whose total and typical line are both over 30 times the manager's own
   neighbouring reports has share counts 1,000 times too big, and is not used. One
   position that jumps, such as a company that lists, is not an error.
3. With every filing in dollars, a line over 10 times off the other managers' price
   is not used.
4. A position the manager already reported for the quarter is dropped, and so is a
   filing that repeats at least half of an earlier one. A restatement replaces the
   report instead: the old rows get a `replaced_at`, so a question about a day
   before it still sees what was public then.

`value_status` says which it was (`confirmed`, `corrected`, `unchecked`, or
`disputed`, which leaves `shares` and `value_usd` empty).

Rows become usable at midnight New York time after their filing date, since
the data sets carry no acceptance time. A 13F quarter keeps filling in after
its 45-day deadline, so `get_crowding` counts only filings available by
`as_of`. To change a table, edit its contract, raise its version and run
`uv run quantflux-contracts` from the checkout. `make contract-versions` (part of
`make check`) refuses a change whose version bump is smaller than its class in covenant's
`change_classes.yaml` allows, and any deleted or renamed contract.

## Daily prices: Massive, and Alpaca once keyed

Backtests read `marts.fct_daily_bars`, built from Massive's (formerly
Polygon.io) whole-market daily files plus its split and dividend lists. Each
day's file holds every US stock that traded, delisted names included, so a
universe built from the files has no survivorship bias over the period loaded.

```sh
export QUANTFLUX_LAKE="$PWD/lake"
uv run --locked quantflux-ingest massive-stocks-daily --start 2026-01-02 --end 2026-12-10
uv run --locked quantflux-ingest massive-splits
uv run --locked quantflux-ingest massive-dividends
uv run --locked quantflux-build
```

- Raw pages are stored unadjusted, as sent. The build computes each day's total
  return as (close x split ratio + dividend) / previous close - 1, using only
  corporate actions on or before that day, and compounds them into an index:
  `close` in the mart is that index, `raw_close` the traded price.
- `half_spread_bps` is the Abdi-Ranaldo close-high-low estimate over the last
  21 bars, floored at zero. It is noisy and often zero for liquid names, so
  the backtester's 5 bps minimum slippage still applies on top.
- A stock often has no trade on the day it splits or goes ex-dividend. The split
  or dividend then counts in its next bar.
- A bar is available from 4 pm New York time on its day.
- The free Massive plan serves two years of history at 5 requests a minute, so
  a year of daily files takes about 50 minutes. Dividends come one ex-date
  month per file (about five pages each); `--since` limits how far back they go. The key goes in
  `QUANTFLUX_MASSIVE_API_KEY`, sent as a header, never in a URL or manifest.
- Licences: Massive allows personal storage and use but no sharing and no AI
  training, so its entries allow tools to return its prices to your own model
  session (`raw_to_model: true`). Alpaca's market data agreement forbids
  serving its data through an MCP server or to an AI tool, so it is marked
  `raw_to_model: false`: no metric may read a model built on it
  (`query.check_licence`), and the server returns only results derived from it,
  such as backtest scores.
- `get_prices` returns one symbol's unadjusted close and total-return index as
  known at `as_of`; take returns from the index, whose level means nothing.
  `screen_stocks` filters or ranks tickers on declared insider and price measures
  and counts the ones left out for a missing value. Both check the licence on
  every call. When the licence ends, delete its prices wherever they are: `raw/`,
  the builds, the recorded answers under `lake/results/` and the Hugging Face dataset.
- Alpaca (`quantflux-ingest alpaca-stocks-daily SPY AAPL --start 2016-01-01`)
  fetches per-symbol SIP bars, raw and adjusted, from 2016. It needs both
  `QUANTFLUX_ALPACA_KEY_ID` and `QUANTFLUX_ALPACA_SECRET_KEY`; it is stored but
  not yet built into a model.

## Derived marts: what followed insider trades

Vendor prices may not reach the model as rows (Alpaca's agreement; see Daily
prices), but aggregates that hold no prices and cannot recreate them may. A
mart contract can declare `derivedOutput` with the owner's reason, a review
date and `minimumRows`. The contract check then requires a grain, makes every
value column an aggregate (no pass-through or joined column, no grouping by a
number), and the generated SQL drops any row pooling fewer rows than the
minimum. `query.check_licence` does not look past such a mart.

`fct_insider_event_returns` is the first. Each Form 4/5 open-market buy or
sell is entered at the close after the first trading day after its filing
(an ASOF join, the backtester's fill rule), scored over 5, 21 and 63 trading
days against the median stock, and pooled by direction, role, size, 10b5-1
plan and filing year in cells of at least 30 events, as sums and sums of
squares. `get_insider_event_returns` pools those cells into means and
standard errors, counting a cell only once its last outcome was known by
`as_of`. Results are gross of costs, and clustered events make the errors too
small.

## Data quality and anomaly checks

A contract carries its own quality rules in the ODCS `quality` block, on the
table or on a column: `library` rules use the standard metrics (`nullValues`,
`missingValues`, `invalidValues` with `validValues` or `pattern`,
`duplicateValues`, `rowCount`), and `sql` rules give a query over `{object}`
that returns one number. Each takes one operator (`mustBe`,
`mustBeLessThan`, `mustBeBetween`, ...), a `dimension` and a `severity`.
`quantflux-contracts` generates every rule into an `odcs_check` dbt test.

- `severity: error` fails the build, so bad data never becomes LATEST. These
  catch corrupt bars (high below low, a price of zero), a partial daily file
  (under half the median bars per file), an NYSE session with no bars or a bar
  on a day the exchange was closed (`calendars/nyse.yaml`), a market-wide jump
  that is really a bad file or a missed split (a day's median return of 15% or
  more), returns of over 50% on more than 1% of rows, a truncated SEC quarter,
  and malformed tickers, currencies and accession numbers.
- Every raw contract is also checked, without a rule of its own, that its files
  gave rows, that none leaves a column empty that the others fill, that staging
  kept each row, and that staging could read every value.
  A value it cannot read is left empty and listed with its column, its text and
  its file, and the build fails. A column whose publisher really sends such
  values declares `tolerateUnreadable` with the reason, and then it is a warning.
- A column with an `enum` warns when a value is not on the list. Where a mart
  selects or signs rows by the column, the rule is an error.
- A rule that could not run, or that had no value to judge, fails the build
  whatever its severity.
- No rule is taken on trust: `tests/test_rules_seen_failing.py` breaks good rows in
  a named way for each one and sees it fail. A new rule without such a case fails
  the tests.
- `severity: warning` passes but is recorded: more rows than usual with
  implausible prices, dropped splits, filings dated before their trade, and
  stale data (timeliness).

Thresholds come from the real data (the calibration is in each rule's
description), with room above what was seen. Every build measures every rule
again and writes `builds/<id>/quality.json` (rule, dimension, severity,
measured value, dbt status), also for a build that fails, whose error names
each broken rule with its value. A passing build's manifest keeps them, and
every tool result's provenance lists `quality_warnings`: the rules on its
mart or any contract upstream of it that did not pass in that build.

Contracts and data products are checked against the official Bitol JSON
schemas covenant ships (ODCS v3.2.0, ODPS v1.0.0, Apache 2.0) before
QuantFlux's own checks. `products/*.odps.yaml` group contracts into data
products (insider activity, institutional holdings, daily prices, insider
event returns). Each port's version must match its contract's, every mart is
the output of exactly one product, and each output may read only the
product's inputs.

## Judge a signal before backtesting it

`quantflux-evaluate` (and the `evaluate_signal` tool) asks whether a feature's
ranking says anything about what happened next, before a portfolio, costs or
taxes come into it. It follows alphalens. On each rebalance close it ranks a
point-in-time universe by the feature and reports, per horizon in trading days
(default 5, 21 and 63): the mean Spearman rank IC against forward returns, each
quantile's mean return less the universe's, the top-minus-bottom spread, how
much of the top and bottom quantile is new at each rebalance, and the feature's
rank autocorrelation.

```sh
uv run --locked quantflux-evaluate --feature momentum \
  --params '{"lookback_days": 126, "skip_days": 21}' \
  --start 2025-01-01 --end 2025-12-31 --top 1000 --min-price 5 --rebalance weekly
uv run --locked quantflux-evaluate --strategy example-swing   # needs strategies/example-swing.yaml
```

A strategy is a file in `strategies/`; copy one from
`examples/strategy.example.yaml` to start.

- Timing is the backtester's: decide at a close, enter at the next close. A
  forward window that would run past `--end` is not used, so nothing after the
  window is read. A name that stops trading is kept at its last close and
  counted.
- `--top N` is the N symbols with the highest median traded price x volume over
  their last 63 bars, at `--min-price` or more, recomputed every rebalance day
  from bars available at that close. Delisted names are in the bars. `--symbols`
  takes a fixed list instead; one chosen today is biased towards survivors.
- With `--strategy`, the feature, params, grid and rebalance come from the
  strategy's `research` section and the window defaults to its train window. No
  run may reach the sealed period of a strategy that uses the same feature.
- Intervals are 95% circular block-bootstrap intervals. Overlapping forward
  windows are serially correlated, so a block covers the horizon.
- Every distinct test (feature, params, universe, rebalance, horizon, window) is
  recorded append-only under `lake/eval/evaluations/`. The p-value for a mean IC
  of zero is multiplied by the number of recorded tests whose window overlaps
  this one (Bonferroni). A horizon `passes` under 0.05, `fails` otherwise, and is
  `insufficient_data` with fewer than six blocks. Looks taken outside this tool
  are not counted.
- Results are gross of costs and hold statistics only, never prices; fewer than
  five scored days give counts only. A signal that passes has earned a backtest,
  nothing more.

Price features: `momentum`, `reversal` (the negative of the last `days` return),
`volatility` (the negative of realised volatility, so quiet names rank high) and
`distance_from_high` (close over the highest close of the last `days` bars).

## Backtest a strategy

`quantflux-backtest train|validation|sealed|freeze <strategy>` reads the
`research` section of `strategies/<id>.yaml` (see
`examples/strategy.example.yaml`). Decisions use point-in-time features at a
day's close and fill at the next close, paying the half-spread plus at least
5 bps per side. Realized gains are taxed yearly by holding period, and both the
strategy and the buy-and-hold benchmark are liquidated and taxed at the end.

- `train` runs every variant in the grid; `validation` walks forward a year at
  a time with the variant that was best before each year. `split.embargo_days`
  drops that many trading days from the end of the history each choice is made
  on, so returns still correlated with the scored window do not pick the
  variant. The default, 0, drops none.
- Scores carry 95% paired block-bootstrap intervals, and the Sharpe ratio is
  deflated for every variant ever run for the strategy, and for every other
  strategy's variants run on overlapping dates (recorded in
  `lake/eval/trials/`). A trial recorded before trials named their dates counts
  for every window, and the report's notes say so.
- `sealed` refuses until `freeze` has written the strategy file's hash to
  `lake/eval/sealed/SHA256SUMS`, and it scores once: a failed strategy is
  retired, not tuned.
- A sealed score spends its data, not a name. `lake/eval/sealed/scores/` records
  the dates and universe scored, and a sealed window that overlaps one any
  strategy has scored, on a universe sharing a symbol with it, is refused: wait
  for new data, or seal a window that does not overlap. A score recorded without
  its universe covers every symbol.
- Shorts, options, margin and crypto are refused until their costs are
  modelled. Bars come from `marts.fct_daily_bars` (see Daily prices).

The research server's `backtest` tool runs `train` and `validation` only.

## Run the exec gateway (simulated broker)

Copy the templates, then set your own limits: the example's are zero, so it refuses
every entry until you do. All three files are gitignored.

```sh
cp config/risk.example.yaml config/risk.yaml
mkdir -p strategies && cp examples/strategy.example.yaml strategies/example-swing.yaml
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_SIM_STATE="$PWD/sim.json"
uv run --locked quantflux-exec
```

`sim.json` seeds the simulator:
`{"cash": "100000", "quotes": {"SPY": {"price": "500", "as_of": "2026-01-05T15:00:00Z"}}}`.
Quotes keep the timestamps you give them, so the freshness check refuses old ones.

| Tool | Does |
| --- | --- |
| `get_portfolio` | Positions, cash and margin use, keyed by account alias |
| `propose_order` | Records a thesis, cited research result IDs, the order and an exit plan. Places nothing. |
| `check_order` | Runs the gate and returns each check, the max loss and the broker it routes to |
| `place_order` | Re-checks, asks the person to confirm every field, re-checks again, then routes |
| `cancel_order` | Cancels an open order this gateway placed |
| `kill_switch` | Cancels open orders and blocks new risk |

The gate runs 21 checks: kill switch, reconciliation, account, closing orders,
instrument, option cover, option premium, shorts, margin, crypto, order type,
position size, daily loss, drawdown, cooldown, stoploss guard, order budget, day
trades, data freshness, wash sales and regime. A missing quote, delta, strategy or regime reading fails the check. An
entry needs a cited `get_regime` result no older than the regime freshness limit.

The option check runs on the book as it would be after the fill, for exits as
well as entries, so closing the long leg of a spread or the shares under a
covered call is refused while the short leg is open. The total premium cap counts
a held spread at the larger of what its long legs cost and its worst loss at
expiry.

An exit must fit in what resting exits leave of the position, so two full-size
exits cannot both rest; the refusal names the orders to cancel first. An entry's
attached stop does not count, so it can sit beside a target. A flatten cancels the
resting orders that would close the same position, hand-placed ones included,
records each cancel and passes the gate again before it is sent. If a cancel is
not confirmed, the flatten is refused. A single-leg order has ratio 1; its
quantity sets its size.

Two protections hold back entries, after freqtrade. `cooldown` refuses an
underlying for `minutes_after_exit` after any exit in it. `stoploss_guard` refuses
entries for `lock_minutes` after the last of `stop_outs` losing stop-outs within
`lookback_minutes`, across the account or, with `only_per_symbol`, per underlying.
Exits are never held back.

Orders proposed over MCP always use the LLM order budget. The cited research
results are re-hashed on every check; an edited result file breaks its proposal.

The simulator fills resting limit and stop orders when their price is reached.
An entry's attached stop rests as a protective order once the entry fills, and
shrinks with the position. The kill switch and `cancel_order` leave protective
stops in place; closing the position retires them. The simulator cancels any other
closing order that no longer fits its position. The daily-loss check measures from
the equity at midnight in New York.

The simulator keeps no positions across restarts, so each run writes to its own
ledger under `lake/ledger/sim-<run id>/`, issues order IDs no other run uses and
keeps the broker's own order history in `lake/sim-broker/sim-<run id>.json`. The
kill switch belongs to the account, so it stays on after a restart. It also turns
itself on, and cancels open orders, when a drawdown check fails.

Every proposal, check, confirmation, order and fill is one immutable JSON file
under the ledger. Each check records the SHA-256 of the limits file it used.
Only the owner clears the kill switch, for every run, from a shell:

```sh
uv run --locked quantflux-exec-admin clear-kill-switch --reason "reviewed"
```

Run `reconcile` daily, when no order is being placed. It records fills the ledger
missed, then compares the ledger with the broker's own history: orders only one
side knows, quantity or price differences, and an attached stop that is not the
size the recorded exits leave it. Entries are refused while a finding waits for
you, or once the last run is older than `reconciliation.max_age_hours`. A later
clean run does not clear a finding; you do:

```sh
uv run --locked quantflux-exec-admin reconcile   # --run <run id> for an earlier run
uv run --locked quantflux-exec-admin acknowledge-reconciliation --id <id> --reason "reviewed"
```

A client that cannot show an elicitation prompt is refused. For paper trading
only, `QUANTFLUX_EXEC_PAPER_AUTOCONFIRM=1` in the server's environment skips the
prompt and records that in the ledger.

For a stdio MCP client, set the command to `uv`, the arguments to
`["--directory", "/absolute/path/to/quantflux", "run", "--locked", "quantflux-exec"]`,
and `QUANTFLUX_LAKE` and `QUANTFLUX_SIM_STATE` in its environment. The research
server needs the same `QUANTFLUX_LAKE`, because an order cites results stored there.

## Develop

```sh
uv run --locked pre-commit install   # once per clone
make check                           # every gate on every file, then the tests
```

`make check` also needs Git, Node 18 or later (the copy-paste check) and a fetched
`origin/main`, which changes are compared with. `make lint` and `make test` run each
half. Lint fixes what it can, so look at `git diff` after it.

[covenant](https://github.com/jtouley/covenant) is the library this repository
shares with the owner's other data projects. It fetches, stores and checks loads,
writes the dbt project from the contracts, builds, tests and serves the warehouse,
keeps the lake's copies, and runs the code gates. `covenant.yaml` says how it does
that here. What lives in this repository is only QuantFlux's own: the catalog,
contracts, products and metrics, the adapters for its publishers, its tools and the
order gateway.

- `uv.lock` pins covenant to one commit. `uv lock --upgrade-package odcs-covenant`
  takes the newest; change the commit in `.github/workflows/` to the same one.
- Something covenant should do and does not is an
  [issue there](https://github.com/jtouley/covenant/issues), not code here.
  `covenant lint` refuses the usual ways round: its private parts, patches, a second
  dbt run, contract reader or generic test.

[CLAUDE.md](CLAUDE.md) has the rules every change is held to,
[docs/prior-art.md](docs/prior-art.md) what was taken from other projects and what
was left out, and [SECURITY.md](SECURITY.md) how to report a vulnerability.

## Licence

[Apache-2.0](LICENSE), for the code. The data keeps each publisher's own terms.
