# QuantFlux

[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/jtouley/QuantFlux/badge)](https://scorecard.dev/viewer/?uri=github.com/jtouley/QuantFlux)
[![CI](https://github.com/jtouley/QuantFlux/actions/workflows/ci.yml/badge.svg)](https://github.com/jtouley/QuantFlux/actions/workflows/ci.yml)

QuantFlux is a personal stock research and order-checking tool you use through an
AI assistant, over MCP (the Model Context Protocol). It answers questions from
SEC filings, market prices and interest rates with the source of every number, and
no live order may leave it without passing a risk gate and your own confirmation.

**Status:** orders go to a simulator, or to an Alpaca paper account if you set one up.
No live broker is connected, and live mode is refused. This is personal research, not
advice, and nothing here is sold, shared or republished.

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
[Regime](#load-the-stress-index-and-read-the-regime) ·
[Insiders and 13F](#insider-activity-and-13f-crowding-contracts-dbt-and-metrics) ·
[Prices](#daily-prices-massive) ·
[Judge a signal](#judge-a-signal-before-backtesting-it) ·
[Backtest](#backtest-a-strategy) ·
[Orders](#run-the-exec-gateway-simulated-broker) ·
[Paper account](#trade-an-alpaca-paper-account) ·
[Eight weeks](#eight-weeks-of-paper-trading-each-morning-and-the-verdict) ·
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
| `sec-fails-to-deliver` | Which ticker had which CUSIP on each day | `QUANTFLUX_SEC_USER_AGENT` | Sundays | yes |
| `ofr-fsi` | The Treasury's daily index of financial stress | nothing | every day | yes |
| `massive-stocks-daily`, `massive-splits`, `massive-dividends` | Daily US stock prices, splits and dividends | `QUANTFLUX_MASSIVE_API_KEY` | weekday evenings | yes |
| `fred-vixcls`, `fred-baa10y`, `fred-nfci`, `alpaca-stocks-daily` | Volatility, credit spread, financial conditions; daily prices | never fetched: their terms do not allow a stored copy | no | no |

Each source's terms, caveats and URL are in its file under `catalog/`. "No" in the
job column means you load it yourself. The regime refuses a stress index fetched over 48
hours ago, and order entries with it.

## Settings

| Variable | Used by | What it is |
| --- | --- | --- |
| `QUANTFLUX_LAKE` | every command | Full path of the lake. Give both servers the same one |
| `QUANTFLUX_RISK_CONFIG` | `quantflux-exec` | Your limits (default `config/risk.yaml`) |
| `QUANTFLUX_STRATEGIES` | `quantflux-exec` | Your strategy files (default `strategies`) |
| `QUANTFLUX_EXEC_BROKER` | `quantflux-exec` | `simulator` (the default) or `alpaca-paper` |
| `QUANTFLUX_SIM_STATE` | `quantflux-exec` | The simulator's starting cash and quotes. The simulator needs it |
| `QUANTFLUX_ALPACA_PAPER_KEY_ID`, `QUANTFLUX_ALPACA_PAPER_SECRET_KEY` | `quantflux-exec` | The paper account's own keys |
| `QUANTFLUX_EXEC_PAPER_AUTOCONFIRM` | `quantflux-exec` | `1` skips the confirmation prompt, in the simulator only |
| `HF_TOKEN` | `quantflux-backup` | A Hugging Face token that can write your private datasets (two scheduled jobs need none) |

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
of tests spent, to private Hugging Face datasets in the account `owner` names.
`quantflux-backup pull` fills a new machine from them. Everything else stays on this
machine, results and the order ledger included. `remote:` in `covenant.yaml` says
which source goes to which dataset, and `owner` there whose account they are in. Install
it with `uv sync --locked --extra backup` and set `HF_TOKEN`.

- Each run first asks Hugging Face whether the dataset is private. A public one
  is refused and a missing one is created private.
- Each raw file is hashed before it goes and after it comes, and goes before the
  manifest that names it. A file set aside on one machine is set aside on all.
- `quantflux-lake-records` keeps what cannot be fetched again: trials, looks,
  sealed scores and the serving log. The order ledger is never sent.

`.github/workflows/refresh.yml` keeps the datasets up to date. GitHub runs a
schedule only from `main`, and turns it off after 60 days without activity
in the repository.

- **Prices, every weekday evening:** pull, fetch what is due, push, build with every
  rule, report the status. Needs the secret
  `QUANTFLUX_MASSIVE_API_KEY`.
- **SEC data sets, every Sunday:** fetch any file the lake does not hold
  (`quantflux-ingest <source> --new`) and push. Needs
  `QUANTFLUX_SEC_USER_AGENT`, the contact the SEC asks for.
- **The stress index behind `get_regime`, every day:** fetch it, check it against its
  contract and push. Needs `HF_TOKEN`.
- **The daily loop, after the prices:** see "The daily loop". Needs `HF_TOKEN`.

The price and SEC jobs sign in to Hugging Face with no stored token. Set a trusted
publisher on each of `quantflux-lake-massive` and `quantflux-lake-sec`, which must exist
first: GitHub Actions, repository `jtouley/QuantFlux`, branch `main`, workflow
`refresh.yml`, not read-only. A failed sign-in shows only the error's kind in this public
log (`backup.py`), so check those settings on the dataset's page at huggingface.co.

Run `quantflux-backup push` once before the first of them. It makes the datasets, and a
pull of one that is not there is refused.

A job without one of its secrets fails, and GitHub mails you. This repository is public,
so the jobs print counts and rule names only and keep no artifacts. They serve nothing:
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

## Load the stress index and read the regime

`get_regime` says whether markets are calm or stressed. It takes the newest day of
the Office of Financial Research's Financial Stress Index and ranks it against the
index's own past 10 years; at the 80th percentile or above it is stressed. The OFR
is part of the US Treasury, claims no copyright and asks for credit.

```sh
export QUANTFLUX_LAKE="$PWD/lake"
uv run --locked quantflux-ingest ofr-fsi
```

No key and no build are needed: a load is accepted only once it passes every error
rule of its contract (`contracts/ofr_fsi.odcs.yaml`), and the tool reads it from there.

**A label is a limit on risk, not a tested signal.** `semantic/regime.yaml` holds the
rule and what it called in 2008, 2011, 2020 and 2022, and what those dates cannot
show: the OFR worked out the years before October 2017 afterwards, and corrects past
values now and then.

- The index runs two business days behind. Each reading gives its day and
  `sessions_behind`, the whole NYSE sessions it has missed. More than 3 is refused.
- A copy fetched over 48 hours ago is refused, so the refresh runs every day, weekends
  included. Where the server runs, `quantflux-backup pull quantflux-lake-regime` or
  the load above has to run each day too.
- An older `as_of` reads the copy fetched by then, never a later correction. Before the
  first copy there is no regime. The gate takes no answer about an `as_of` you give, so
  a calm yesterday cannot stand in for a stressed today.
- The gate's `regime_seconds` runs from when the regime was asked for, and adds to the
  48 hours. A reading made before a new file or a rejection counts until it runs out, so
  the example sets 6 hours. Asking again is free.

FRED's VIX, Baa spread and NFCI stay in the catalog, barred. Their terms were read on
2026-12-25 and none allows a stored copy: FRED bars using its API "in connection with
storing, caching, or archiving" any of its content, Cboe and Moody's bar storage
without their consent, and the Chicago Fed's permission leaves out "private and/or
commercial gain". `quantflux-ingest`, `quantflux-backup` and `get_regime` refuse a
source whose entry says `may_store: false`.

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
  reused. `--rebuild` builds them twice and proves the tables come out the same.
- Every move of LATEST is a line in `lake/builds/serving_log.jsonl`. Rows
  are matched by their contract's key, so new days never hide old rows: LATEST
  stays where it is when more than 1% of the rows a mart had are gone, or hold
  other values with no contract change to explain them, until you accept that build with
  `--accept-shrink <id> --reason`. A build that was rolled back is not served again by
  the next run, and two builds of one lake never run together. `--rollback <id> --reason` serves an earlier
  build that passed, and `--diff [a] [b]` shows the contracts, inputs, row counts
  and columns that changed. A failed build leaves `failure.json`.
- Going back to the code from before covenant takes one more step: delete `lake/builds/LATEST`, then run
  `quantflux-build`. That code reads the files this version saved, but not a build it made.
- Going back from covenant v0.6.0 to v0.1.0 takes one more step too: first serve a build that v0.1.0 made, with
  `covenant rollback <build id> --reason ...` run by the newer version, then switch the code. Without that step the older
  version stops and blames a full disk.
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

With every 13F data set since 2013 a build takes about 20 minutes, 21 GB of disk (4 GB
of it the raw files, 13 GB the finished warehouse) and 8 GB of memory. Each raw file is
unpacked only while it is read; unpacking all of them first took 14 GB more.

Managers file 13F values in dollars or in thousands whatever the form asks, and
some swap columns or repeat a report. The `int_13f_*` models settle that in
steps, each one contract:

1. A filing is in the unit that puts its lines within a factor of 2 of what other
   managers reported for the same securities: half its lines for the unit the form
   asks for, 70% for the other. Where neither fits, it is not used.
2. A filing whose total and typical line are both over 30 times the last eight reports
   the manager filed before it has share counts 1,000 times too big, and is not used. One
   position that jumps, such as a company that lists, is not an error.
3. With every filing in dollars, a line over 10 times off the other managers' price
   is not used.
4. A position the manager already reported for the quarter is dropped, and so is a
   filing that repeats at least half of an earlier one. A restatement replaces the
   report instead: the old rows get a `replaced_at`, so a question about a day
   before it still sees what was public then.

Every verdict uses only what was public 48 days after the quarter's end: the prices of
filings made by then, and reports the manager filed earlier. `verdict_at` says when it
was settled, and `get_crowding` says so when a question is asked as of a day before.
Against using later reports too, this changes 67 of 331,503 filings since June 2013,
0.006% of value. Earlier quarters are in the data only from late reports, so all 1,200 of
theirs are `unchecked`.

`value_status` says which it was (`confirmed`, `corrected`, `unchecked`, or
`disputed`, which leaves `shares` and `value_usd` empty).

### From a ticker to its CUSIPs, and across a change of CUSIP

13F files name a CUSIP and no ticker, and a company's CUSIP changes: Exxon Mobil went
from one to another in July 2026, so its old one lost nearly all its holders in a
quarter in which few sold. `get_crowding` therefore takes a `ticker` or a `cusip` and
answers for every CUSIP proven to be the same security. Its `security` field says which
it combined and why, and which others had the ticker and are left out.

```sh
uv run --locked quantflux-ingest sec-fails-to-deliver --new
```

The proof comes from two SEC sources. The fails-to-deliver files, one per half month,
list each security that had a failed delivery with its CUSIP, ticker, name and price;
`fct_security_tickers` holds them, usable from the day after each file was published.
`fct_cusip_changes` judges every ticker that passed from one CUSIP to another, using
those files and what 13F managers held before and after. Two CUSIPs are linked when at
most 40 days lie between them and one of these holds:

- `same_issuer`: the first six characters, the issuer's number, are the same;
- `pending_mark`: the file listed the new CUSIP under the ticker with `ZZZZ` added just
  before, and the price stayed within 10%;
- `positions_carried`: 5 or more managers held both, the middle of their new shares per
  old share times the change in price is within 10% of 1, and either the price stayed
  within 10% or 15% of them moved at exactly that ratio.

They are never linked when 20 or more managers kept under a third of their value (a
split-up that left the ticker with a small part), when the old CUSIP goes on under another ticker, the new one had
another ticker over 45 days before, or the names give two share classes. Everything else
is `not_proven` and stays apart: a buyer or a spin-off often takes a ticker the next day.
A change of CUSIP that came with a new ticker is not looked for at all.

Shares are compared across a change only when managers got one new share for an old one
and the price did not jump (`shares_comparable`); after a reverse split only holders and
value are. A ticker last
listed over 180 days before the newest file is refused, since another company may have it.

Rows become usable at midnight New York time after their filing date, since
the data sets carry no acceptance time. A 13F quarter keeps filling in after
its 45-day deadline, so `get_crowding` counts only filings available by
`as_of`. To change a table, edit its contract, raise its version and run
`uv run quantflux-contracts` from the checkout. `make contract-versions` (part of
`make check`) refuses a change whose version bump is smaller than its class in covenant's
`change_classes.yaml` allows, and any deleted or renamed contract.

## Daily prices: Massive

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
- `dollar_volume_63`, `volatility_63` and `distance_from_high_252` look back over
  the bars of the stock's own series and are null until it has them all. They
  equal the backtester's features of the same name, and `screen_stocks` reads them.
- No column says what trading costs, because daily bars do not show it. An
  Abdi-Ranaldo column once did and was removed: it followed volatility, not
  liquidity.
- A stock often has no trade on the day it splits or goes ex-dividend. The split
  or dividend then counts in its next bar.
- A return across more than 21 sessions without a bar is not known, because the
  ticker often comes back as another security. It is null, and the index starts
  again under a new `series_start`; so it does where a filing shows another
  security took the ticker at once. Features, screens, forward returns and the
  backtester never take a return between two series: a holder keeps the old
  one's last close.
- Splits, share exchanges, payments and spin-offs the vendor's lists lack are
  declared with their filing or the company's release in `int_daily_bar_events`. The rule `rise_without_trading` fails the
  build on a new one that looks like an unlisted reverse split; read the filing, never
  infer a ratio from the price. A missing spin-off looks like a crash, and no
  rule finds it.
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
- Alpaca has per-symbol SIP bars from 2016, but its catalog entry says
  `may_store: false`, so every request is refused before it is sent. Its terms
  allow a backtest only as a declared use, or a stored copy only with written
  consent (`catalog/alpaca-stocks-daily.yaml` quotes them). Only a new review of
  the terms changes that.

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
each broken rule with its value. On a table that a private source reaches, the
number that a rule's own SQL measures from that source's values is hidden
(`value_hidden`). Counts of broken rows still show, and a value that cannot be
read is still named by its column, the count and the first period. A passing
build's manifest keeps the rules' results, and
every tool result's provenance lists `quality_warnings`: the rules on its
mart or any contract upstream of it that did not pass in that build.

Contracts and data products are checked against the official Bitol JSON
schemas covenant ships (ODCS v3.2.0, ODPS v1.0.0, Apache 2.0) before
QuantFlux's own checks. `products/*.odps.yaml` group contracts into data
products (insider activity, institutional holdings, security identifiers, daily
prices, insider event returns). Each port's version must match its contract's, every mart is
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
  windows are serially correlated, so a block covers the horizon. Such blocks
  still miss part of the overlap (a 5% test passed 9% of worthless signals), so
  intervals and p-values are widened by `error_widening`, worked out from the
  horizon, the spacing, the block and the days scored. With few blocks the
  intervals use Student's t as the p-value does, so the two agree.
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
day's close and fill at the next close, paying a half-spread plus at least
5 bps per side. Realized gains are taxed yearly by holding period, and both the
strategy and the buy-and-hold benchmark are liquidated and taxed at the end.

- `train` runs every variant in the grid; `validation` walks forward a year at
  a time with the variant that was best before each year. `split.embargo_days`
  drops that many trading days from the end of the history each choice is made
  on, so returns still correlated with the scored window do not pick the
  variant. The default, 0, drops none.
- The half-spread is an assumption, never a measurement: a table by median dollar
  volume from an SEC staff paper on 2013 (`control_plane/trading_costs.yaml`),
  never under half a cent over the price. It has a low, a middle and a high level.
  Results are judged under the one `judge_under` names, high by default, which is
  the owner's policy, and every report gives all three. A stock with no trailing
  dollar volume has no known cost, so it is never picked or bought. The benchmark
  needs one too, so a window starts at least 63 bars into the price history.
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
- `rebalance` may be a number of trading days. Such a rule has that many start
  days: the report gives them all with the best, middle and worst, and is judged on
  the middle one.
- A strategy may sell one or both ends of its ranking `short`, each with its own
  count and share of the account, beside its long picks or with `long_share: 0`.
  It owes the dividends that go ex. Margin follows Alpaca's published table
  (`control_plane/shorting.yaml`) and is checked with every short at the day's high
  and every long at its low: an account under it buys all its shorts back at those
  highs, and one worth nothing or less has ended. A stock that stops trading while
  short is closed at the higher of its last close and its sale price, and counted.
- Nobody here knows what a stock cost to borrow, or whether it could be borrowed.
  The report shows a short strategy at 0%, 25%, 100% and 300% a year, says that
  the fee decides the answer, and is judged under 300% (`judge_fee`, the owner's
  to change). The paper scorecard does not compare shorts yet.
- `--against <strategy>` (the `backtest` tool's `against`) also compares the
  judged run with a second registered strategy on the same days, such as the
  owner's own rule, and says whether it beats both that and the benchmark. The
  second one has no grid, and its own sealed period is never read.
- `quantflux-looks` records tests run outside these tools, such as in a script:
  how many, on which features and dates. They count in every evaluation and
  backtest on overlapping dates, and a sealed window they read is refused to a
  strategy on the same feature.
- Options and crypto are refused until their costs are modelled. Bars come from `marts.fct_daily_bars` (see Daily prices).

The research server's `backtest` tool runs `train` and `validation` only.

## Run the exec gateway (simulated broker)

Copy the templates, then set your own limits: the example's are zero, so it refuses
every entry until you do. All three files are gitignored. The simulator is the default
broker; [the paper account](#trade-an-alpaca-paper-account) is below.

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
| `propose_stop_move` | Records a proposal to move a resting stop: up under a long, down over a short, for the same shares. Moves nothing. |
| `check_order` | Runs the gate and returns each check, the max loss and the broker it routes to |
| `place_order` | Re-checks, asks the person to confirm every field, re-checks again, then routes |
| `cancel_order` | Cancels an open order this gateway placed |
| `kill_switch` | Cancels open orders and blocks new risk |

The gate runs 24 checks: kill switch, reconciliation, account, closing orders,
instrument, leverage, option cover, option premium, option quotes, stop moves, shorts, margin, crypto, order type,
position size, daily loss, drawdown, cooldown, stoploss guard, order budget, day
trades, data freshness, wash sales and regime. A missing quote, delta, strategy or regime reading fails the check. An
entry needs a cited `get_regime` result no older than the regime freshness limit.

The option check runs on the book as it would be after the fill, for exits as
well as entries, so closing the long leg of a spread or the shares under a
covered call is refused while the short leg is open. A closing order is never refused
for what it costs, unless it raises what short puts need, as selling the long put of a
spread does. The total premium cap counts
a held spread at the larger of what its long legs cost and its worst loss at
expiry.

An exit must fit in what resting exits leave of the position, so two full-size
exits cannot both rest; the refusal names the orders to cancel first. An entry's
attached stop does not count, so it can sit beside a target. Shares that have a stop
take no second one: move the first with `propose_stop_move`. The old stop rests until
the new one has taken its place, so there is no moment without one. A move is refused
while the market is closed and once a part of the stop has filled. When Alpaca has not
confirmed a move yet, the answer says `NOT CONFIRMED`. A flatten cancels the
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

The person is asked under either generation of MCP: up to protocol 2025-11-25 the server
asks and waits, and since 2026-07-28 the client calls `place_order` again with the
answer. A client that cannot show an elicitation prompt is refused. On paper only, you
can let orders go without the question: `unattended_paper_orders: true` in
`config/risk.yaml`. No tool, prompt or environment variable can set it. Both gate
checks, the stops, the kill switch, reconciliation and the ledger stay. The ledger
records such an order as `unattended`, never as your yes, and the scorecard counts them.
The gateway does not start with it unless `mode` is `paper` and every account is the
simulator or proven to be a paper one, and it checks again at each order.

For a stdio MCP client, set the command to `uv`, the arguments to
`["--directory", "/absolute/path/to/quantflux", "run", "--locked", "quantflux-exec"]`,
and `QUANTFLUX_LAKE` and `QUANTFLUX_SIM_STATE` in its environment. The research
server needs the same `QUANTFLUX_LAKE`, because an order cites results stored there.

## Trade an Alpaca paper account

The same gate, confirmation and ledger, over an account that outlives a restart.
US stocks and ETFs, long, or short with a stop, and their options: bought calls and
puts, spreads, covered calls and cash-secured puts. Crypto, borrowed money and shorting
anything that is not easy to borrow are refused. `docs/alpaca-paper.md` says what the adapter relies on, and what only a
real paper account can prove.

1. Sign up at Alpaca. A paper-only account needs just an email address. Open a **new**
   paper account for QuantFlux, funded with about what you would trade live, and
   place nothing in it by hand. The adapter follows every fill from the first.
2. Decide whether this account may sell short.
   **No:** in its settings turn short selling off and set the margin multiplier to 1,
   and leave both `shorts` limits at 0. Any one of the three refuses every short.
   **Yes:** it needs $2,000 of equity or more, short selling on and a multiplier of 2
   or more. In `config/risk.yaml` set both `shorts` limits above 0, and add `short`
   (beside `stock`) to the strategy's `asset_classes`. A multiplier of 2 lends you
   nothing here: every entry, a short too, must still fit in the account's own cash.
   Either way, check that the market data use you declare covers automated trading.
3. Generate the paper account's API keys. The key ID starts with `PK`.
4. Set your own limits in `config/risk.yaml`. The template's zeros refuse every
   order. For long stock the ones that matter are `mode: paper`, the `alpaca` alias
   (one new alias for each paper account), `margin.max_gross_exposure_ratio`,
   `position_max_per_underlying_pct` (a 3x fund counts three times against both, by
   the name Alpaca lists it under; `leverage` holds your word where a name does not
   say), `order.llm_orders_per_day`, the loss limits,
   `freshness.llm_quote_seconds` and `day_trades`. Alpaca no longer counts day
   trades, so whether to add it to `exempt_brokers` is yours to decide.
5. Register at least one strategy with `stock` and its symbols in `strategies/`.
   Take `option` out of the template's `asset_classes`: the backtester refuses it, and
   without a backtest the eight weeks cannot be judged.
6. Start the gateway from an environment that holds the keys, never from a file in
   this repository and never from a chat:

```sh
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_EXEC_BROKER=alpaca-paper
export QUANTFLUX_ALPACA_PAPER_KEY_ID=...       # not the QUANTFLUX_ALPACA_KEY_ID that
export QUANTFLUX_ALPACA_PAPER_SECRET_KEY=...   # fetches prices for research
uv run --locked quantflux-exec
```

   An MCP client starts the server itself, and many clients pass on only the variables
   that their own settings name. Name all four there, with `QUANTFLUX_RISK_CONFIG` and
   `QUANTFLUX_STRATEGIES` as full paths unless the client starts it in this folder, and
   give the research server the same `QUANTFLUX_LAKE`. `/.mcp.json` is gitignored.

7. Run `quantflux-exec-admin reconcile` once a trading day, with the same variables.
   Entries stop when it falls behind or finds a difference. It also records the day,
   so a day without it does not count towards the eight weeks below.

The keys work on Alpaca's paper host and its price host, and the gateway can reach no
other. It stops at the start if the account's number does not say paper. One gateway
runs per account on a computer; a second one refuses to start. Its ledger is
`lake/ledger/paper-<alias>/`, and the kill switch is shared with the simulator. The
lock is a file in `~/.quantflux/`.

What differs from the simulator:

- You confirm every order. The autoconfirm variable does nothing here.
- The model sees verdicts, quantities and cash, but no price, equity or percentage
  worked out from one: Alpaca's data terms keep those from an MCP server. You see
  them in the confirmation. A verdict still says a little about the price, so the
  model may propose six orders a day in one stock, and
  look at the verdict on each six times. Stops and market flattens do not
  count.
- An entry without a stop lasts for the day. One with a stop, and any whole-share
  limit or stop exit, rests until cancelled.
- An attached stop works only once its entry has filled **in full**. So an entry with
  a stop gets 15 seconds. What has not filled by then is cancelled, and the part that
  has gets a stop order of its own at the same price. The confirmation of the entry
  says so, and that you are not asked again. The gate can refuse that stop, on an old
  price for one. Then, and for as long as part of an entry is open, the answers and
  the portfolio say how many shares have no stop. After a sale or a split in that stock
  no such stop is sent any more: its price was agreed for other shares. The model cannot
  cancel this stop, and it comes back when a flatten that removed it is refused. When you
  or Alpaca cancel it, it stays cancelled, and the warning stays.
- While a stop rests it holds its shares, so the only way out for those is a market
  flatten of the whole position. The stop is cancelled first. If the flatten is then
  refused, the answer says that the position has no stop.
- One entry may be open at a time. Cancel an open buy before you close that stock.
  Only a flatten is sent while the market is closed.
- The kill switch leaves stops in place, those placed as an exit included. It does not
  queue behind other tools: it blocks new entries at once and ends an entry's wait.
- A new buy of a stock with a stop resting needs a stop of its own. Alpaca refuses a
  plain one as a possible wash trade.
- **Options.** To allow them, set the four `options` limits in `config/risk.yaml` above 0
  and put `option` in the strategy's `asset_classes`. The account's options level must be
  1 for covered calls and cash-secured puts, 2 to buy, 3 for spreads; a paper account has
  them on. Entries are limit orders for the day, on whole standard contracts of 100
  shares, never on an option's last day, and only when bid and ask stand no further apart
  than `max_spread_pct`. An option carries no stop: the confirmation shows the most it can
  lose instead. The cash behind a sold put or a credit spread counts as spent.
- **Which option quotes.** Alpaca's free ones are "indicative": it says that they are not
  the exchanges' own. Without its paid feed every option entry is refused, unless you set
  `indicative_quotes: true`. Then each confirmation, the portfolio, `reconcile` and the
  scorecard say so, and no result there is worth more than those quotes.
- A spread is closed whole, in one order. A covered call goes call first, then the shares.
  A close may end over the position cap when what is left can only lose a known amount;
  the confirmation says what is left, that amount and what to close next. Orders nobody
  is asked about may do that with stock only as a flatten.
- **Close options before their last day.** The portfolio and `reconcile` say
  `EXPIRES SOON` from two weekdays before. On the day itself Alpaca can close them from
  3:30 PM New York time at any price, a spread's sold leg alone, and exercises what is
  worth a cent or more.
- A sold option can be exercised against you on any day. A covered call then sells your
  shares at the strike, most likely the day before a dividend. A call spread leaves you
  SHORT the stock: the portfolio says `YOU ARE SHORT`, and to buy the shares back first.
- On paper Alpaca posts what became of an option only the day after, though the position
  changes at once. Until then entries wait. The rest can still be flattened.
- The backtester has no options, and there is no history of option prices here. The eight
  weeks below cannot judge an options strategy.
- **A short can lose more than it can earn, without limit.** Its confirmation says so
  beside what the stop would lose at its price, and a price that jumps past the stop
  loses more. It also says whether Alpaca lists the stock as easy to borrow. That is
  asked again right before the order goes out, and a stock that no longer is stops it.
- While you are short, a dividend that goes ex is owed by you. The lender can ask for
  the shares back, and Alpaca can then buy them at any price without asking. If the
  stock turns hard to borrow, `get_portfolio` and `reconcile` say
  `BORROWING HAS CHANGED`; nothing is closed for you, and a cover is always allowed. A
  purchase Alpaca makes itself shows up as an order nobody here sent. If the short's
  stop is still there, the answers say `A STOP IS LARGER THAN WHAT IS HELD`: cancel it.
- **A paper short's profit is not a real one's.** The paper account charges neither the
  borrowing fee nor the dividend. The portfolio, `reconcile` and the scorecard say so
  whenever a short is or was held. The backtester has no shorts at all, so the eight
  weeks below cannot judge a strategy that sells short.
- An entry never works against what you hold: no short of a stock you own, and no buy
  of one you are short. Close that first. A cover never buys more than you owe.
- After a lost answer the gateway looks for the order and never sends it twice. If it
  cannot be found, everything but a flatten waits: reconcile after two minutes. If it
  is found later, orders proposed before that must be proposed again.
- A split or a name change in a held stock is followed when Alpaca's two entries for it
  match what was held and what is held now. Look at the stop afterwards: Alpaca's
  pages do not agree on what happens to one.
- Any other change to a position (a merger, a spin-off, a stock dividend, a transfer, or
  a split that does not add up) stops entries and exits. A flatten of what Alpaca says
  is held still works, and its confirmation says what is not known. To go on, look at
  the position in Alpaca's dashboard and accept it, with the share count you see there:

```sh
uv run --locked quantflux-exec-admin accept-position --symbol ACME --quantity 40 --reason "4-for-1 split"
```

  The accepted position starts afresh at Alpaca's cost, and counts as a possible loss
  sale for the wash-sale check. Nothing in the ledger is changed: the review is added.

## Eight weeks of paper trading: each morning, and the verdict

Nothing goes live before 40 trading days on the paper account have passed. Two
commands of yours say where that stands. They reach no broker, need no keys and never
write to the ledger. Neither is in an MCP server, because what they print follows from
Alpaca's prices.

**Before day one**

1. The strategy's `train`, `validation` and `sealed` windows must all end before the
   first paper day. Days it was chosen on, or is still to be tested on, cannot judge it.
2. The backtester always has the whole account invested, in equal parts. An account
   your limits hold at 80% invested fails on tracking about one time in six, and one at
   60% nearly always. The morning check says
   so under `room to track`: change the strategy's `count` or your limits before you
   start, not after.
3. Then leave the strategy file alone. One change after the first order, a comment
   included, fails the eight weeks. New limits are allowed and are told.
4. Trade one strategy on the account, and nothing by hand.

**Each trading day**, before the first order:

```sh
uv run --locked quantflux-exec-admin reconcile   # with the keys
uv run --locked quantflux-paper morning example-swing
```

`morning` says for each thing whether it is `ready`, worth a `look`, or `NOT READY` and
what to do: the regime reading, yesterday's prices, the reconciliation, the kill switch,
the limits and the strategy. It exits 1 when something is not ready.

**Whenever you want to know**, and after 40 days:

```sh
uv run --locked quantflux-paper scorecard example-swing
```

It says `not yet`, `passed` or `failed`, with every reason, and exits 0 only for
`passed`. A trading day counts from the first fill on, when you reconciled on it, the
stops were looked at, and its close and the one before are known. A close is known from
the next day's run, so the 40th day counts on the 41st, and a verdict needs a run since
the last close and prices up to it.

These fail it for good, acknowledged or not. Start again under a new alias:

- An order at the broker, or a fill, without its whole chain: a proposal of this
  strategy, a passed check, your answer to the prompt, a second passed check and the
  mark that it was sent. An order the broker refused needs them too. The stop the
  gateway sends for a part-filled entry has no prompt of its own. It counts when the
  entry's prompt said it would come, and it is exactly the stop the entry carried, for
  exactly what filled.
- Any other difference a reconciliation ever found.
- Shares held without the stop their entry carried, at any daily run. Shares that a
  flatten waiting for the open will sell do not count. When an entry fills in part, the
  gateway sends the stop for that part itself; if the answer says it could not, flatten
  before the next run.
- Borrowed money or a margin call. Cash is replayed fill by fill, so a loan that lasted
  an hour shows. Cash that no fill explains, such as a deposit, fails as well.

**Splits and changed positions.** These do not fail it by themselves:

- A split or name change the gateway followed. The backtest counts total return, so a
  split moves neither side. Alpaca may end your stop or leave it at the old size: you
  have the day of the first run after it to place a new one or flatten. Shares still
  without a stop at the run of the next trading day fail it.
- A position you accepted with `accept-position`. The scorecard tells you each one,
  because nothing in it can check what you accepted. While a position waits for that,
  the answer is `not yet`. Cash that came with it, as in a cash merger, is money no fill
  explains, and that does fail it.

After 40 days the account must also have done what the backtest says it should have, on
the same days, before tax. Both must hold over the first 40 days, so going on until it
looks right does not help, and over all days so far:

- Its return is inside the 95% interval of the backtest's.
- Its tracking error is under 40% of an idle account's, at the low end of that interval.

Those rules are this tool's reading of "tracking error inside the backtest interval".
The backtest they use is the one this gateway could have run: positions are held whole
and never trimmed, and it takes over the account's own stop-outs and the days your loss
limits kept entries out. Nothing you or the model chose is taken over.

The 40% was measured on two years of real prices, 2,256 cases in about nine separate
stretches of 40 days. Of simulated people who followed their strategy faithfully 94%
passed, of accounts only 60% invested 1%, and of those in cash, out of the market after
ten days or following something else none. The calibration in `tracking.py` has the whole
table. What it means for you:

- **Order late in the day.** The backtester buys at the close. Of followers who bought
  at the open only 68% passed.
- **Fund the account with $100,000 rather than $10,000,** or trade cheap stocks: whole
  shares alone brought 94% down to 79%. Stops of 5% in place of 10% brought it to 83%.
- **About one honest follower in seventeen still fails, and one in ten cannot be
  judged,** because the loss limits kept it out of the market for most of the weeks.
- A week in one poor stock passes about one time in ten. The scorecard is no substitute
  for reading your own orders.
- Your sealed test had no stops and no loss limits. The scorecard prints what the
  backtest made without them, so a large difference means you are trading something
  that was never tested.

What is missing or unreadable never helps: it says `not yet`. A missed day does not
count and is not skipped either, since the comparison runs across it.

**Recorded from the first day**, because Alpaca does not give it back later: each day's
last close, cash, margin requirement, holdings and shares without their stop
(`reading`), and the strategy and limits files, whole, at each start of the gateway
(`start`). They are in `lake/ledger/paper-<alias>/`, like the rest of the ledger, and
`quantflux-backup` never sends the ledger. **Copy that folder somewhere safe yourself:
if it is lost, the eight weeks are lost.**

## The daily loop: strategies that trade by themselves, simulated

`quantflux-loop evening` runs every strategy you gave it, once, after the evening's
prices are built. Each has a simulated account of its own, with the same cash. For each
it settles the last session, works out what the account is worth, decides, and sends the
orders for the next session through the exec gateway and your limits. Nobody is asked,
and no language model runs in it. It reaches no broker.

**What fills.** An order written to the ledger before a session opens can fill in it, and
one written later never does. Entries are limits, one session long. At the open come the
sales, then stops and targets the open has already passed, at the open's price. During the
day a stop comes before a target when both were touched. Every fill pays the half-spread
the declared table gives for the stock's dollar volume (`control_plane/trading_costs.yaml`), plus
`slippage_bps`. A stock whose cost is not known is never bought.
A swap sells one day and buys the next, whole, because the gate counts only cash held now. A
target works from the session after its entry on.

**Shorts** follow the backtester's rules (`control_plane/shorting.yaml`): margin at each
day's worst prices, with every short bought back when it fails; the declared borrow fee for
every night; dividends owed; and an account worth nothing ends there. A stop buys at the
worse of its price and the open. Nobody here knows what could be borrowed, so every stock is
assumed to be, at that fee, and each order says so. The tests give the day book and the
backtester's short account the same trades and get the same money. Their results still
differ, because the backtest resizes every position at each rebalance, trades at closes,
has no stop, buys back at its last close a stock that had no price that day, and keeps its
N-session calendar when the loop misses an evening. Cash that is still borrowed after a
forced purchase pays no interest in either. In
your limits, `shorts` must allow them and the strategy's `asset_classes` must name `short`.

**What it keeps.** The account is worked out from its ledger alone: the cash it opened
with, every order, and every session with the prices it was settled at. Any machine gets
the same account, and a price the vendor corrects later changes nothing that happened. A
second run in one evening trades nothing. An evening nobody ran is settled later, takes
no decision, and is counted. Splits and dividends are followed. A held stock without a
price for five sessions is sold at its last close, as in the backtester. So
is one whose ticker passed to another company.

**When it stops.** A strategy halts, and no other does, when its file has changed (give
the new one an ID of its own), the prices do not reach the last close, or its orders and
fills disagree. Entries wait when `get_regime` has no reading.

**Kinds of strategy** (`research` in its file):

- Ranked: the backtester's own. The loop trades one variant, so take the `grid` out and
  write the one you chose as the `signal`. Signals made from prices only: the job loads
  no SEC data, and `insider_flow` would read its absence as zero. It rebalances daily,
  weekly, monthly or every so many sessions. Its `short` legs are sold short, and then
  the file needs `loop: {short_stop_pct: 40}`: the gate lets no short go without a stop.
- `kind: threshold`: a fixed list. Buy at so much under the highest close of the last
  days, sell at a target, with an optional stop and time limit, a cap on buying the same
  fall again and a cap on how many are held.
- `kind: hold`: buy a list once and keep it, such as an index fund to beat.

A decision is one function for the backtest (`dayrun.backtest`), for the book a paper
account is compared with, and for the loop. The tests replay a synthetic past through the
loop, each evening on a build that ends that evening, and get the backtest's trades.

**Who wins.** Every strategy is measured against an index fund and against your own rule,
on the same sessions, after costs. Nobody is judged before 126 sessions, and then every
63, with a 99% interval. `compete.py` has the measurements behind that: forty days cannot
tell two strategies apart, and after a year only a difference of about 67% a year to the
index shows four times in five. A strategy that has lost `drop_loss_pct` of its cash, or
is worse than your rule at a look, sells and buys no more. One that beats both has earned
more money: the loop says so, and moves none itself.

**What you do once**, with this on `main` and `HF_TOKEN` a secret there (it may write):

1. Copy `examples/loop/` to `lake/loop/owner/` and write your settings, limits and strategies there.
2. Run `uv sync --locked --no-editable --extra backup`, then `uv run --no-sync quantflux-backup push quantflux-lake-loop-owner`.
3. Nothing else: the job runs every weekday evening. Later edits are the same push, or on huggingface.co.

In the limits, `leverage` must name every stock a strategy may buy: 1 for an ordinary
one. They hold for the loop only. The job reads these files and never writes them.

**When GitHub mails you that the job failed**, the log holds only counts. Then:

```sh
uv run --no-sync quantflux-backup pull quantflux-lake-loop-owner quantflux-lake-loop
ls lake/loop/evenings                    # the newest says which strategy, and why
uv run --no-sync quantflux-loop standings
```

The states that fail the job: `halted`, `missed` (it ran after the open), `blocked` (every
order a strategy ever wanted was refused, so the limits are not right yet) and `locked`
(your drawdown limit set the kill switch tonight; later evenings say `still locked` and do
not fail). So does an order that met an error rather than a refusal. A locked strategy still sells. It can buy again once its value is back within
`max_drawdown_pct` of its highest and you have cleared the switch:

```sh
QUANTFLUX_LAKE="$PWD/lake/loop/accounts/<id>" uv run --no-sync quantflux-exec-admin clear-kill-switch --reason "reviewed"
uv run --no-sync quantflux-backup push quantflux-lake-loop
```

A push is refused when the dataset holds records your copy lacks: pull into a fresh lake
and start again.

**What it cannot see.** A held stock that opens 40% lower or 70% higher with no split
listed halts its strategy for up to three sessions, and is then taken as a real move; one
not held is not bought for as long. A listed split that does not fit the price halts it
until the list is right. If you have looked it up and the list is right, say so in
`settings.yaml`, under `account:`, with `looked_up: {ACME: 2026-08-03}`. A split of under
6-for-5 that is wrong or late, or a single stock's price that comes a day late, is settled
as it stood, and stays so. A loss limit crossed on an evening nobody ran acts on the next
evening after it is settled. A stock
that stops trading is sold at its last close, which flatters an account when it would have
reopened lower. While a strategy is halted its value
stands still, and nobody is judged on days it lacks. Each new ID starts with fresh cash, so
`standings` says how many were tried.

## Develop

```sh
uv run --locked pre-commit install   # once per clone; run it again in an existing one
make lint                            # before pushing: every gate on every file
```

A push runs the test files edited on the branch since it left `origin/main`, and CI runs
every test, so nobody picks tests. A break in a test nobody edited shows only in CI.

`make check` runs what CI runs on a pull request: the hooks, covenant's code gates and
every test, with all branches of `gate.py` and a floor for the rest. It needs Git, Node
18 or later (the copy-paste check) and a fetched `origin/main`, which changes are
compared with; `make check BASE=<ref>` names another base. `make lint` and `make test`
run each half. Lint fixes what it can, so look at `git diff` after it. `make
sprawl-update` takes a fixed finding off the lists of old ones. CI adds an audit of the
dependencies and a search of the whole history for secrets, and ends in one check, **CI
result**.

[covenant](https://github.com/jtouley/covenant) is the library this repository
shares with the owner's other data projects. It fetches, stores and checks loads,
writes the dbt project from the contracts, builds, tests and serves the warehouse,
keeps the lake's copies, and runs the code gates. `covenant.yaml` says how it does
that here. What lives in this repository is only QuantFlux's own: the catalog,
contracts, products and metrics, the adapters for its publishers, its tools and the
order gateway.

- `pyproject.toml` names a release of covenant by its tag, and `uv.lock` holds the
  commit. Dependabot raises both, and the actions in `.github/workflows/`, in the week
  a release comes out. After one that changes generated files: `uv run covenant generate`.
- Something covenant should do and does not is an
  [issue there](https://github.com/jtouley/covenant/issues), not code here.
  `covenant lint` refuses the usual ways round: its private parts, patches, a second
  dbt run, contract reader or generic test.

[CLAUDE.md](CLAUDE.md) has the rules every change is held to,
[docs/prior-art.md](docs/prior-art.md) what was taken from other projects and what
was left out, and [SECURITY.md](SECURITY.md) how to report a vulnerability.

## Licence

[Apache-2.0](LICENSE), for the code. The data keeps each publisher's own terms.
