"""Every quality rule in every contract, seen passing on good rows and failing on bad.

A rule nobody has seen fail may be checking nothing. Ported from
health-data-registry's test of the same name: the rules come from the contracts
(quality.checks), never from a list here. Each is measured on a good synthetic
table, where it must pass, then once per corruption, where it must fail as bad
data; a rule that returns no number, or cannot run, has not been seen to fail.

A raw contract's corruption changes the publisher's text, which the generated
staging SQL then types, so the rule judges what a bad file would give it. The
checks every contract gets take a corruption by their name; a rule a contract
writes itself needs one in CORRUPTIONS. A rule with none fails the test that
names it, so no rule is added without being seen to fail.

Every row here is synthetic (hard rule 11).
"""

from collections.abc import Iterable, Iterator
from datetime import date

import duckdb
import pytest
from contract_fixtures import document, table
from covenant.contracts import Column, Table
from covenant.generate import raw_sql
from covenant.quality import Check, checks, relation, relations

from quantflux_research.calendar import sessions
from quantflux_research.project import project, tables

CONTRACTS = tables()
RELATIONS = relations(CONTRACTS)

# The good tables: ROWS rows each, from files of 20, so one row is half a percent.
# Row i of the daily bars is one of 20 symbols on one of 10 sessions, a file a day.
ROWS, PER_FILE = 200, 20
TODAY = "DATE '2026-04-12'"
# The ten sessions round Good Friday, 3 April 2026.
DAYS = sessions(date(2026, 3, 27), date(2026, 4, 10))
DAY = f"([{', '.join(f"DATE '{day}'" for day in DAYS)}])[i // {PER_FILE} + 1]"
MIDNIGHT = "epoch_ms(timezone('America/New_York', CAST({day} AS TIMESTAMP)))"
ACCESSION = "'0000000001-26-' || lpad(CAST(i AS VARCHAR), 6, '0')"
SYMBOL = f"'SYN' || (i % {PER_FILE})"
CUSIP = "'000000AA0'"
FAILS_DAY = f"make_date(2025, CAST(i // {PER_FILE} + 1 AS INTEGER), 10)"
# A raw contract whose rows say which file they are in: the file's name, as SQL over i.
FILE_NAMES = {
    "sec_fails_to_deliver": (
        f"'cnsfails2025' || lpad(CAST(i // {PER_FILE} + 1 AS VARCHAR), 2, '0') "
        "|| 'a.zip'"
    )
}

# What a column's good value is where its type's (DEFAULTS) will not do, as SQL over i.
GOOD = {
    "massive_daily_bars": {
        "symbol": SYMBOL,
        "bar_start_ms": MIDNIGHT.format(day=DAY),
        "open": "10",
        "high": "11",
        "low": "9",
        "close": "10.5",
    },
    "massive_dividends": {"symbol": SYMBOL, "cash_amount": "0.25", "currency": "'USD'"},
    "massive_splits": {"symbol": SYMBOL, "split_from": "1", "split_to": "2"},
    "ofr_fsi": {  # weekdays from Monday 4 January 2016
        "day": "DATE '2016-01-04' + CAST(i // 5 * 7 + i % 5 AS INTEGER)",
        "credit": "10 + i % 2",
        "ofr_fsi": "50 + i % 2",
    },
    "sec_13f_coverpage": {
        "isamendment": "i % 10 = 0",
        "amendmenttype": "CASE WHEN i % 10 = 0 THEN 'RESTATEMENT' END",
    },
    "sec_13f_infotable": {
        "cusip": CUSIP,
        "putcall": "CASE WHEN i % 10 = 0 THEN 'Put' END",
    },
    "fct_13f_holdings": {"cusip": CUSIP},
    # A file is the first half of a month, named as the SEC names it.
    "sec_fails_to_deliver": {
        "settlement_date": FAILS_DAY,
        "cusip": "lpad(CAST(i + 1 AS VARCHAR), 9, '0')",
        "price": "CASE WHEN i % 10 = 0 THEN '.' ELSE '12.50' END",
    },
    "fct_security_tickers": {
        "ticker": f"'SYN' || chr(65 + CAST(i % {PER_FILE} AS INTEGER))",
        "file": f"'file ' || (i // {PER_FILE})",
        "last_day": f"{TODAY} - CAST(i AS INTEGER)",
    },
    "fct_cusip_changes": {"is_linked": "true"},
    # One symbol's bars, row 0 the newest: the newest 6, 22 and 64 have no value.
    "int_abnormal_returns": {
        "symbol": "'SYN'",
        **{f"abn_{bars}": f"CASE WHEN i > {bars} THEN 0.1 END" for bars in (5, 21, 63)},
    },
    "fct_daily_bars": {
        "symbol": SYMBOL,
        "day": DAY,
        "series_start": f"DATE '{DAYS[0]}'",
        "raw_close": "100",
        "volume": "1000",
        # A symbol's first bar has no return.
        "total_return": f"CASE WHEN i >= {PER_FILE} THEN (i % 7 - 3) / 200.0 END",
    },
    "int_daily_bar_events": {
        "symbol": SYMBOL,
        "day": DAY,
        "split_ratio": "CASE WHEN i % 7 = 0 THEN 2 END",
        "declared_ratio": "NULL",
        "declared_cash": "NULL",
        "dividend": "CASE WHEN i % 7 = 0 THEN 0.1 END",
        "starts_series": f"i < {PER_FILE}",
    },
    "fct_insider_transactions": {"trans_date": f"{TODAY} - CAST(i AS INTEGER) - 2"},
}
DEFAULTS = {
    "integer": "i",
    "number": "10",
    "date": f"{TODAY} - CAST(i AS INTEGER)",
    "boolean": "i % 2 = 0",
    "timestamp": f"CAST({TODAY} AS TIMESTAMP)",
}

# What odcs_check makes of a value outside a rule's bound, by the rule's severity.
OUTSIDE = {"error": "fail", "warning": "warn"}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(text: object) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def raw_relation(contract: Table) -> str:
    """Where the publisher's text of a raw contract is loaded."""
    return f"raw.{quote(contract.id)}"


def change(edit: str, rows: int = 1) -> str:
    return f"update {{rows}} set {edit} where rowid < {rows}"


# Per rule a contract writes itself: what is wrong with the rows, and the SQL that
# makes it so. {rows} is where a contract's rows come from: the publisher's text for a
# raw contract (staging then types it again), else the model. {object} is always the
# table the rule reads. A rule that joins conditions with OR has a corruption for each
# that can break alone.
CORRUPTIONS: dict[str, dict[str, str]] = {
    "massive_daily_bars.symbol_format": {
        "a ticker in lower case": change("symbol = lower(symbol)"),
    },
    "massive_daily_bars.ohlc_consistent": {
        "an open above the high": change("open = '12'"),
        "an open below the low": change("open = '8'"),
        "a close above the high": change("close = '12'"),
        "a close below the low": change("close = '8'"),
    },
    "massive_daily_bars.positive_prices": {
        "a missing open sent as zero": change("open = '0'"),
        "a missing low sent as zero": change("low = '0'"),
        "a missing close sent as zero": change("close = '0'"),
    },
    "massive_daily_bars.complete_daily_files": {
        "the newest day cut to 9 of its 20 bars": (
            "delete from {rows} where rowid > 188"
        ),
    },
    "massive_daily_bars.no_missing_trading_days": {
        "a day between two others with no bars": (
            "delete from {rows} where _period = 'file 5'"
        ),
    },
    "massive_daily_bars.bars_only_on_sessions": {
        "a bar on Good Friday": change(
            f"bar_start_ms = {MIDNIGHT.format(day="DATE '2026-04-03'")}"
        ),
    },
    "massive_dividends.positive_cash": {
        "a dividend of zero": change("cash_amount = '0'"),
    },
    "massive_dividends.large_usd_dividends": {
        "1% of dividends with their decimal point lost": change(
            "cash_amount = '250'", rows=2
        ),
    },
    "massive_dividends.currency_code": {
        "a currency in lower case": change("currency = 'usd'"),
    },
    "massive_splits.positive_ratio": {
        "a split from zero shares": change("split_from = '0'"),
        "a split to zero shares": change("split_to = '0'"),
    },
    "ofr_fsi.one_row_per_day": {
        "a day sent twice": change("day = '2016-01-05'"),
    },
    "ofr_fsi.categories_add_up": {
        "two columns that changed places": change("ofr_fsi = credit, credit = ofr_fsi"),
    },
    "ofr_fsi.weekdays_only": {
        "a day read as a Saturday": change("day = '2016-01-09'"),
    },
    "ofr_fsi.two_business_days_behind": {
        "a Monday in a file fetched on that Tuesday": change(
            "_snapshot_id = '20160105160000'"
        ),
        "a Thursday in a file fetched that Saturday, UTC Sunday": change(
            "_snapshot_id = '20160110040000', day = '2016-01-07'"
        ),
    },
    "ofr_fsi.last_days_complete": {
        "one session of the last month left out": (
            "delete from {rows} where rowid = 190"
        ),
    },
    "ofr_fsi.values_move": {
        "a day that repeats the one before": change(
            "credit = '10', ofr_fsi = '50'", rows=2
        ),
    },
    "ofr_fsi.no_long_gap": {
        "two weeks left out": "delete from {rows} where rowid between 50 and 59",
    },
    "ofr_fsi.no_missing_sessions": {
        "one day of each of five weeks left out": (
            "delete from {rows} where rowid in (51, 56, 61, 66, 71)"
        ),
    },
    "ofr_fsi.no_feed_jump": {
        "a decimal point lost": change("ofr_fsi = '500'"),
    },
    "sec_13f_coverpage.known_amendment_type": {
        "an amendment of a new kind": change("amendmenttype = 'WITHDRAWAL'"),
    },
    "sec_13f_infotable.complete_quarter_files": {
        "the newest data set cut to 6 of its 20 rows": (
            "delete from {rows} where rowid > 185"
        ),
    },
    "sec_13f_infotable.known_amount_type": {
        "an amount neither shares nor principal": change("sshprnamttype = 'UNITS'"),
    },
    "sec_13f_infotable.known_option_type": {
        "an option in another case": change("putcall = 'PUT'"),
    },
    "sec_13f_submission.accession_format": {
        "an accession number without its dashes": change(
            "accession_number = replace(accession_number, '-', '')"
        ),
    },
    "sec_13f_submission.known_submission_type": {
        "a report of a new type": change("submissiontype = '13F-XX'"),
    },
    "sec_form345_nonderiv_trans.complete_quarter_files": {
        "the newest data set cut to 6 of its 20 rows": (
            "delete from {rows} where rowid > 185"
        ),
    },
    "sec_form345_nonderiv_trans.implausible_prices": {
        "a price with its decimal point lost": change("trans_pricepershare = '105000'"),
    },
    "sec_form345_nonderiv_trans.known_trans_code": {
        "a code the SEC does not list": change("trans_code = 'Q'"),
    },
    "sec_form345_nonderiv_trans.known_direction": {
        "a direction neither A nor D": change("trans_acquired_disp_cd = 'B'"),
    },
    "sec_form345_submission.complete_quarter_files": {
        "the newest data set cut to 6 of its 20 rows": (
            "delete from {rows} where rowid > 185"
        ),
    },
    "sec_form345_submission.accession_format": {
        "an accession number without its dashes": change(
            "accession_number = replace(accession_number, '-', '')"
        ),
    },
    "fct_13f_holdings.implausible_values": {
        "1.5% of values multiplied by 1,000 when already in dollars": change(
            "value_usd = shares * 150 * 1000", rows=3
        ),
    },
    "fct_13f_holdings.values_in_thousands": {
        "a filer's whole report left in thousands": change(
            "value_usd = 0.05 * shares", rows=20
        ),
    },
    "fct_13f_holdings.disputed_lines": {
        "4% of lines at odds with their peers": change(
            "value_status = 'disputed', shares = NULL, value_usd = NULL", rows=8
        ),
        # Under 1% of all the lines, so a rule over the whole history would pass it.
        "a bad newest quarter after nine good ones": (
            "update {rows} set value_status = CASE WHEN rowid < 1 THEN 'disputed' "
            f"ELSE 'confirmed' END, filing_date = {TODAY} - 100 * (rowid // 20)::INT"
        ),
    },
    "fct_13f_holdings.corrected_lines": {
        "every third filing in the other unit": (
            "update {rows} set value_status = 'corrected' where rowid % 3 = 0"
        ),
        "the same with one date in the future": (
            "update {rows} set value_status = CASE WHEN rowid % 3 = 0 THEN 'corrected' "
            f"ELSE 'confirmed' END, filing_date = {TODAY} + 9999 * (rowid = 1)::INT"
        ),
    },
    "fct_13f_holdings.unchecked_lines": {
        "peer prices that no longer join": change(
            "value_status = 'unchecked'", rows=ROWS
        ),
    },
    "fct_13f_holdings.steady_total": {
        "one line of the newest quarter 1,000 times too big": (
            "update {rows} set is_common_long = true, replaced_at = NULL, "
            "value_usd = CASE WHEN rowid = 0 THEN 100000 ELSE 100 END, "
            f"period_of_report = {TODAY} - 60 - 91 * (rowid // 100)::INT"
        ),
    },
    "fct_13f_holdings.disputed_by_most_holders": {
        "six stocks priced by the few managers who are wrong": (
            "update {rows} set is_common_long = true, replaced_at = NULL, "
            f"filing_date = {TODAY}, period_of_report = {TODAY} - 45, "
            "cusip = (rowid // 25)::VARCHAR, filer_cik = rowid::VARCHAR, "
            "value_status = CASE WHEN rowid < 150 AND rowid % 25 < 13 "
            "THEN 'disputed' ELSE 'confirmed' END"
        ),
    },
    "fct_13f_holdings.fresh_filings": {
        "nothing filed in the last 150 days": (
            f"delete from {{rows}} where filing_date > {TODAY} - 151"
        ),
        "nothing filed lately but one date in the future": (
            "update {rows} set filing_date = "
            f"CASE WHEN rowid = 0 THEN {TODAY} + 9999 ELSE {TODAY} - 151 END"
        ),
    },
    "fct_13f_holdings.cusip_format": {
        "1% of CUSIPs with their leading zeros lost": change(
            "cusip = ltrim(cusip, '0')", rows=2
        ),
    },
    "sec_fails_to_deliver.cusip_format": {
        "a CUSIP with its leading zeros lost": change("cusip = ltrim(cusip, '0')"),
    },
    "sec_fails_to_deliver.price_format": {
        "a price pushed out by a pipe in a name": change("price = 'NEW INC'"),
    },
    "sec_fails_to_deliver.one_row_per_day": {
        "a row sent twice": "insert into {rows} select * from {rows} limit 1",
    },
    "sec_fails_to_deliver.days_in_the_files_half": {
        "a day of the month's second half": change("settlement_date = '20250120'"),
        "a day of another month": change("settlement_date = '20250310'"),
    },
    "sec_fails_to_deliver.complete_files": {
        "a file cut to 6 of its 20 rows": "delete from {rows} where rowid > 185",
    },
    "fct_security_tickers.ticker_format": {
        "a ticker that is a placeholder for a payment": change("ticker = 'W103PAY'"),
    },
    "fct_security_tickers.tickers_with_two_cusips": {
        "every twentieth ticker on two CUSIPs": (
            "insert into {rows} select * replace ('000000ZZ0' as cusip) from {rows} "
            "where rowid % 20 = 0"
        ),
    },
    "fct_security_tickers.fresh_files": {
        "nothing listed in the last 75 days": (
            f"delete from {{rows}} where last_day > {TODAY} - 76"
        ),
    },
    "fct_cusip_changes.known_verdict": {
        "a verdict off the list": change("verdict = 'probably'"),
    },
    "fct_cusip_changes.one_successor_per_cusip": {
        "one CUSIP linked to two later ones": change("old_cusip = 'same'", rows=2),
        "two CUSIPs linked to one later one": change("new_cusip = 'same'", rows=2),
    },
    "int_abnormal_returns.no_outcome_before_its_bars": {
        **{
            f"a {bars}-bar value one bar too late": (
                f"update {{rows}} set abn_{bars} = 1 where day = (select max(day) "
                f"from {{rows}}) - {bars}"
            )
            for bars in (5, 21, 63)
        },
        "a 63-bar value with no outcome time": (
            f"update {{rows}} set outcome_available_at = NULL where rowid = {ROWS - 1}"
        ),
    },
    "fct_daily_bars.returns_present": {
        "every return missing": change("total_return = NULL", rows=ROWS),
        "one return missing": (
            "update {rows} set total_return = NULL where rowid = 100"
        ),
    },
    "fct_daily_bars.market_wide_move": {
        "a day priced at half on every symbol": (
            "update {rows} set total_return = -0.5 where day = DATE '2026-04-08'"
        ),
    },
    "fct_daily_bars.extreme_returns": {
        "1% of returns from a split missed": change("total_return = 9", rows=2),
    },
    "fct_daily_bars.extreme_returns_rising": {
        "half a percent of returns from a split missed": change("total_return = -0.9"),
    },
    "fct_daily_bars.rise_without_trading": {
        "two reverse splits nobody listed": (
            "update {rows} set total_return = 9, volume = 100 where rowid in (150, 171)"
        ),
    },
    "int_daily_bar_events.large_payment_without_a_fall": {
        "four payments dated before their fall": (
            "update {rows} set dividend = 3 where rowid between 100 and 103"
        ),
    },
    "int_daily_bar_events.payment_restated_for_a_later_split": {
        "two payments of five times the last, before 1-for-5 reverse splits": (
            "update {rows} set dividend = CASE day WHEN DATE '2026-04-01' THEN 0.06 "
            "WHEN DATE '2026-04-07' THEN 0.3 END, "
            "split_ratio = CASE WHEN day = DATE '2026-04-08' THEN 0.2 END "
            "where symbol in ('SYN1', 'SYN2')"
        ),
    },
    "int_daily_bar_events.declared_event_is_still_missing": {
        "a declared split the vendor lists a day later": (
            "update {rows} set declared_ratio = CASE WHEN day = DATE '2026-04-07' "
            "THEN 0.1 END, split_ratio = CASE WHEN day = DATE '2026-04-08' "
            "THEN 0.1 END where symbol = 'SYN1'"
        ),
        "a declared payment the vendor lists a day later": (
            "update {rows} set declared_cash = CASE WHEN day = DATE '2026-04-07' "
            "THEN 4 END, dividend = CASE WHEN day = DATE '2026-04-08' THEN 4 END "
            "where symbol = 'SYN1'"
        ),
    },
    "fct_daily_bars.no_missing_trading_days": {
        "a day between two others with no bars": (
            "delete from {rows} where day = DATE '2026-04-06'"
        ),
    },
    "fct_daily_bars.bars_only_on_sessions": {
        "a bar on Good Friday": change("day = DATE '2026-04-03'"),
    },
    "fct_daily_bars.fresh_bars": {
        "no bar in the last five days": (
            "delete from {rows} where day > DATE '2026-04-06'"
        ),
    },
    "fct_insider_transactions.filed_before_trade": {
        "a filing date and a trade date swapped": change(
            "filing_date = trans_date, trans_date = filing_date"
        ),
    },
    "fct_insider_transactions.fresh_filings": {
        "nothing filed in the last 150 days": (
            f"delete from {{rows}} where filing_date > {TODAY} - 151"
        ),
    },
}


def _unreadable(contract: Table, tolerated: bool) -> dict[str, str]:
    """Each column values_are_read judges, left blank and sent as other text."""
    judged = [
        prop
        for prop in contract.columns
        if bool(prop.custom("tolerateUnreadable")) == tolerated
    ]
    blank = {
        f"{prop.name} left blank": change(f"{quote(prop.name)} = ' '")
        for prop in judged
        if prop.required
    }
    text = {
        f"{prop.name} sent as n/a": change(f"{quote(prop.name)} = 'n/a'")
        for prop in judged
        if prop.logical != "string"
    }
    return blank | text


# Filled on one row in ten here, as on real ones: twenty rows without are no surprise.
SPARSE = {"amendmenttype", "putcall"}


def _emptied(contract: Table) -> dict[str, str]:
    """Each optional column sent empty, by every file and by the newest alone."""
    newest = "cnsfails202510a.zip" if contract.id in FILE_NAMES else "file 9"
    return {
        f"{prop.name} empty in {files}": (
            f"update {{rows}} set {quote(prop.name)} = NULL where {which}"
        )
        for prop in contract.columns
        if not prop.required and not prop.custom("mayBeAbsent")
        for files, which in (
            ("every file", "true"),
            ("the newest file", f"_period = {literal(newest)}"),
        )
        if which == "true" or prop.name not in SPARSE
    }


def _generated(contract: Table, check: Check) -> dict[str, str]:
    """The corruptions of a check quality.py writes itself, by the check's name."""
    by_name = {
        "has_rows": {"files that gave no rows": "delete from {rows}"},
        "rows_raw_to_staging": {
            "a row lost in staging": "delete from {object} where rowid = 0",
            "a row doubled in staging": (
                "insert into {object} select * from {object} limit 1"
            ),
        },
        "columns_have_values": _emptied(contract),
        "values_are_read": _unreadable(contract, tolerated=False),
        "values_are_read_tolerated": _unreadable(contract, tolerated=True),
    }
    if check.column:
        edit = f"{quote(check.column)} = 'unlisted'"
        by_name[f"enum_{check.column}"] = {"a value off the list": change(edit)}
    return by_name.get(check.name, {})


def _rules(contracts: Iterable[Table]) -> dict[str, tuple[Table, Check]]:
    return {
        f"{c.id}.{check.name}": (c, check)
        for c in contracts
        for check in checks(c, tables())
    }


def _corruptions(rule: str, contract: Table, check: Check) -> dict[str, str]:
    return CORRUPTIONS.get(rule) or _generated(contract, check)


def _never_seen_failing(contracts: Iterable[Table]) -> list[str]:
    found = _rules(contracts).items()
    return [rule for rule, of in found if not _corruptions(rule, *of)]


RULES = _rules(CONTRACTS.values())
CASES = [(rule, name) for rule, of in RULES.items() for name in _corruptions(rule, *of)]


# The good tables --------------------------------------------------------------


def _default(prop: Column) -> str:
    if prop.name == "accession_number":
        return ACCESSION
    if prop.enum:
        return literal(prop.enum[0].value)
    return DEFAULTS.get(prop.logical, f"{literal(prop.name + ' ')} || i")


def _good_value(contract: Table, prop: Column) -> str:
    """The column's good value as SQL: typed, or as a publisher would write it."""
    value = GOOD.get(contract.id, {}).get(prop.name) or _default(prop)
    if not contract.is_raw:
        return f"CAST({value} AS {prop.type})"
    if prop.logical == "date":
        return f"strftime({value}, {literal(prop.custom('dateFormat') or '%Y-%m-%d')})"
    if prop.logical == "boolean":
        flags = prop.custom("booleanValues") or {"true": ["true"], "false": ["false"]}
        true, false = literal(flags["true"][0]), literal(flags["false"][0])
        return f"CASE WHEN {value} THEN {true} ELSE {false} END"
    return f"CAST({value} AS VARCHAR)"


def _stage(con: duckdb.DuckDBPyConnection, contract: Table) -> None:
    """Type the publisher's text with the generated staging model's own SQL."""
    source = f"{{{{ source('raw', '{contract.id}') }}}}"
    model = raw_sql(contract)
    assert source in model
    typed = model.replace(source, raw_relation(contract))
    con.execute(f"create or replace table {relation(contract)} as {typed}")


def _load(con: duckdb.DuckDBPyConnection, contract: Table) -> None:
    columns = [
        f"{_good_value(contract, prop)} AS {quote(prop.name)}"
        for prop in contract.columns
    ]
    if not contract.is_raw:
        table = relation(contract)
    else:
        table = raw_relation(contract)
        columns += [
            "'snapshot' AS _snapshot_id",
            "'sha' AS _raw_sha256",
            FILE_NAMES.get(contract.id, f"'file ' || (i // {PER_FILE})")
            + " AS _period",
        ]
    rows = f"select {', '.join(columns)} from range({ROWS}) as numbers(i)"
    con.execute(f"create table {table} as {rows}")
    if contract.is_raw:
        _stage(con, contract)


@pytest.fixture(scope="module")
def warehouse() -> Iterator[duckdb.DuckDBPyConnection]:
    """A good table for every contract with a rule, in memory, on one fixed day."""
    with duckdb.connect() as con:
        for schema in ("raw", "staging", "intermediate", "marts", "calendar"):
            con.execute(f"create schema {schema}")
        con.execute(f"create macro current_date() as {TODAY}")
        listed = project().dbt_dir / "models" / "calendar" / "nyse_sessions.csv"
        con.execute(
            "create table calendar.nyse_sessions as "
            f"select CAST(day AS DATE) as day from read_csv({literal(str(listed))})"
        )
        sources = {c.custom("catalogSource") for c in CONTRACTS.values()} - {None}
        con.execute("create table raw.pinned_files (source text, files bigint)")
        con.executemany(
            "insert into raw.pinned_files values (?, ?)",
            [[source, ROWS // PER_FILE] for source in sorted(sources)],
        )
        for contract in {c.id: c for c, _ in RULES.values()}.values():
            _load(con, contract)
        yield con


# The tests --------------------------------------------------------------------


def _judged(
    con: duckdb.DuckDBPyConnection, contract: Table, check: Check
) -> tuple[str, float | None]:
    """The rule's status, as the odcs_check dbt test decides it, and its value."""
    measured = check.sql(RELATIONS | {"{object}": relation(contract)})
    value, met = con.execute(
        f"select value, {check.condition} from ({measured})"
    ).fetchone()
    if value is None:
        return "no number", None
    return "pass" if met else OUTSIDE[check.severity], float(value)


def _corrupted(
    con: duckdb.DuckDBPyConnection, contract: Table, check: Check, sql: str
) -> tuple[str, float | None]:
    """The rule's status once the good tables are corrupted; they are then put back."""
    raw = contract.is_raw
    table = relation(contract)
    con.begin()
    try:
        con.execute(
            sql.format(rows=raw_relation(contract) if raw else table, object=table)
        )
        if raw and "{rows}" in sql:
            _stage(con, contract)
        return _judged(con, contract, check)
    finally:
        con.rollback()


@pytest.mark.parametrize(("rule", "corruption"), CASES)
def test_a_rule_passes_on_good_rows_and_fails_on_bad(
    warehouse: duckdb.DuckDBPyConnection, rule: str, corruption: str
) -> None:
    contract, check = RULES[rule]
    good, value = _judged(warehouse, contract, check)
    assert good == "pass", f"{rule} on the good rows: {value}, needs {check.condition}"
    sql = _corruptions(rule, contract, check)[corruption]
    status, value = _corrupted(warehouse, contract, check, sql)
    assert status == OUTSIDE[check.severity], (
        f"{rule} did not catch {corruption}: {value}, needs {check.condition}"
    )


def test_every_rule_is_seen_failing() -> None:
    assert _never_seen_failing(CONTRACTS.values()) == [], (
        "give each of these rules a corruption in CORRUPTIONS"
    )
    assert sorted(set(CORRUPTIONS) - set(RULES)) == [], "no contract has these rules"


def test_a_new_rule_with_no_corruption_is_named() -> None:
    changed = document("massive_splits")
    changed["schema"][0]["quality"].append(
        {
            "name": "brand_new",
            "description": "A rule nobody has seen fail.",
            "metric": "rowCount",
            "dimension": "completeness",
            "severity": "error",
            "mustBeGreaterThan": 0,
        }
    )
    assert _never_seen_failing([table(changed)]) == ["massive_splits.brand_new"]
