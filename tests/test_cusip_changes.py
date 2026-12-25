"""CUSIPs followed through a change, and every way a ticker passes to another security.

Each made-up security below meets one trap. Twenty-two managers hold it before and
after, in two report quarters, and the fails-to-deliver files list it from January to
June 2026. All of it is synthetic (hard rule 11).
"""

import csv
import io
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import httpx
import pytest
from dataset_fixtures import COVER, INFO, SUB13F, form345, store, tsv, zipped
from ingest_fixtures import (
    SEC_ENV,
    Recording,
    crawl,
    landing_docs,
    no_pause,
    response,
)

from quantflux_research import ingest, sec_datasets, securities
from quantflux_research.build import build
from quantflux_research.query import MetricResult, load_metrics, run_metric
from quantflux_research.registry import load_catalog
from quantflux_research.sec_datasets import check_archive, table_text
from quantflux_research.securities import as_listed

SOURCE = "sec-fails-to-deliver"
CONFIG = load_catalog()[SOURCE].source
Q1, Q2 = "31-MAR-2026", "30-JUN-2026"
JANUARY = date(2026, 1, 1)
CHANGE, EVE = date(2026, 5, 12), date(2026, 5, 11)
OCTOBER = datetime(2026, 10, 1, tzinfo=UTC)
MANAGERS = range(22)

# A security: ticker, CUSIP before and after, price before and after, new shares per old
# share (one number, or one per manager) and the names before and after.
SAME = [1.0] * 22
CHANGES: dict[str, tuple] = {
    # As Exxon Mobil did: a new home, a new issuer number, nothing else changed.
    "MOVE": ("10000A101", "20000B102", 50.0, 50.5, SAME),
    "SPLT": ("10000C101", "10000C200", 2.0, 20.0, [0.1] * 22),
    # A buyer takes the ticker of what it bought, at nearly the same price.
    "TAKE": ("10000D101", "20000E102", 50.0, 51.0, [2 + n / 5 for n in MANAGERS]),
    # What was spun off takes the ticker; the company goes on under another CUSIP.
    "SPIN": ("10000F101", "20000G102", 100.0, 40.0, SAME),
    # Nothing marks it, but every manager has one share for two, at twice the price.
    "ADRS": ("10000H101", "20000J102", 50.0, 100.0, [0.5] * 22),
    # The company sold most of itself and gave the ticker to a small part, whose price
    # happens to be near the old one.
    "LEFT": ("10000R101", "20000S102", 50.0, 48.0, [1 / 3] * 22),
    # Every manager still has the share count it had, as those left with one share do.
    "JUMP": ("10000T101", "10000T200", 2.0, 40.0, SAME),
    "KEEP": ("10000K101", "10000K200", 50.0, 25.0, SAME),
    "CLAS": ("10000N101", "10000N200", 50.0, 50.0, SAME),
    "PAST": ("10000P101", "20000Q102", 50.0, 50.0, SAME),
}
NAMES = {"CLAS": ("N INC CL A", "N INC CLASS C COM STK")}
FILLER = [f"30000{n:02}10" for n in range(30)]
STEADY, ZEROS = "30000S100", "00100Z101"


def _halves() -> list[tuple[str, date, date]]:
    """Each half month's file name, first day and last."""
    out = []
    for month in range(1, 7):
        first = date(2026, month, 1)
        after = (first + timedelta(days=31)).replace(day=1)
        for half, start, end in (
            ("a", first, first.replace(day=14)),
            ("b", first.replace(day=15), after - timedelta(days=1)),
        ):
            out.append((f"cnsfails2026{month:02}{half}.zip", start, end))
    return out


def fails(rows: list[list[str]], said: int | None = None) -> bytes:
    """A file as the SEC sends it: pipes, latin-1 and the row count underneath."""
    head = "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE"
    count = len(rows) if said is None else said
    lines = [head, *("|".join(row) for row in rows)]
    lines += [f"Trailer record count {count}", "Trailer total quantity of shares 1"]
    text = "\r\n".join(lines) + "\r\n"
    archive = io.BytesIO()
    with sec_datasets.zipfile.ZipFile(archive, "w") as out:
        out.writestr("cnsfails", text.encode("latin-1"))
    return archive.getvalue()


def _row(day: date, cusip: str, symbol: str, price: float | str, name: str) -> list:
    return [f"{day:%Y%m%d}", cusip, symbol, "100", name, str(price)]


def _on(day: date) -> list[list[str]]:
    """What the files list on one day."""
    rows = [_row(day, ZEROS, "ZERO", 40.0, "ZEROS INC")]
    for ticker, (old, new, before, after, _) in CHANGES.items():
        names = NAMES.get(ticker, (f"{ticker} CORP COM", f"{ticker} HLDGS COM"))
        cusip, price, name = (
            (old, before, names[0]) if day < CHANGE else (new, after, names[1])
        )
        rows.append(_row(day, cusip, ticker, price, name))
    others = [
        # The share class that had KEEP goes on as KEEPL.
        (day >= CHANGE, CHANGES["KEEP"][0], "KEEPL", "K CORP CLASS A"),
        # What takes PAST was listed as BUYR for months before.
        (day < CHANGE, CHANGES["PAST"][1], "BUYR", "BUYER HLDGS COM"),
        # REUS is dropped by one company in January and used by another in June.
        (day < date(2026, 1, 20), "10000L101", "REUS", "FIRST USER INC"),
        (day > date(2026, 6, 1), "20000M102", "REUS", "SECOND USER INC"),
        (day < date(2026, 1, 10), "10000W101", "GONE", "GONE INC"),
        # The two marks round a change, as the files have them.
        (day == EVE, CHANGES["MOVE"][1], "MOVEZZZZ", "NEW"),
        (day == CHANGE, CHANGES["MOVE"][0], "MOVEXXXX", "OLD"),
        (day == EVE, CHANGES["LEFT"][1], "LEFTZZZZ", "NEW"),
    ]
    rows += [
        _row(day, cusip, t, 50.0, name) for there, cusip, t, name in others if there
    ]
    for n, cusip in enumerate(FILLER):
        symbol = "FILL" + chr(65 + n % 26) + chr(65 + n // 26)
        rows.append(_row(day, cusip, symbol, 9.0, "FILL"))
    return rows


# The file with the changes came out on 9 July. The server has lost the others' dates.
MODIFIED = {"cnsfails202605a.zip": datetime(2026, 7, 9, 15, tzinfo=UTC)}


def _store_fails(root: Path) -> None:
    fields = {"cnsfails.txt": ["CUSIP", "file:last_modified"]}
    for period, start, end in _halves():
        days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        raw = fails([row for day in days for row in _on(day)])
        members = check_archive(raw, fields, CONFIG)
        sec_datasets.save(
            root,
            load_catalog()[SOURCE],
            period,
            sec_datasets.HttpUrl(f"https://www.sec.gov/files/data/test/{period}"),
            datetime(2026, 11, 1, tzinfo=UTC),
            raw,
            members,
            MODIFIED.get(period, datetime(1970, 1, 1, tzinfo=UTC)),
        )


def _held(quarter: str, manager: int) -> list[tuple[str, int, float]]:
    """One manager's lines: CUSIP, shares and price."""
    zeros = ZEROS if manager else ZEROS.lstrip("0")
    lines = [(STEADY, 100_000, 100.0), (zeros, 1000, 40.0)]
    shares = 1000 * (manager + 1)
    for ticker, (old, new, before, after, ratio) in CHANGES.items():
        late = ticker == "MOVE" and manager == 9  # has not noticed the change
        if quarter == Q1:
            lines.append((old, shares, before))
        elif late:
            lines.append((old, shares, after))
        else:
            lines.append((new, round(shares * ratio[manager]), after))
    return lines


def _holdings() -> bytes:
    subs, cover, info = [], [], []
    filings = [(q, n) for q in (Q1, Q2) for n in MANAGERS]
    for number, (quarter, n) in enumerate(filings, 1):
        accession = f"0000000004-26-{number:06}"
        filed = "14-MAY-2026" if quarter == Q1 else "14-AUG-2026"
        subs.append([accession, filed, "13F-HR", f"{n + 1:010}", quarter])
        cover.append([accession, quarter, "N", "", "M", "13F HOLDINGS REPORT"])
        for cusip, shares, price in _held(quarter, n):
            key, value = str(len(info) + 1), str(round(shares * price))
            line = [accession, key, "SYNTHETIC", "COM", cusip, value, str(shares)]
            info.append([*line, "SH", "", "SOLE"])
    # An option, which is no holding of the shares, added by an amendment.
    subs.append(["0000000004-26-000099", "14-AUG-2026", "13F-HR/A", "0000000001", Q2])
    cover.append([subs[-1][0], Q2, "Y", "NEW HOLDINGS", "M", "13F HOLDINGS REPORT"])
    line = [subs[-1][0], "9999", "SYNTHETIC", "COM", STEADY, "10000", "100"]
    info.append([*line, "SH", "Put", "SOLE"])
    return zipped(
        {
            "SUBMISSION.tsv": tsv(SUB13F, subs),
            "COVERPAGE.tsv": tsv(COVER, cover),
            "INFOTABLE.tsv": tsv(INFO, info),
        }
    )


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("lake")
    store(root, "sec-insider-transactions", "2026q3_form345.zip", form345())
    store(root, "sec-form13f", "01jun2026-31aug2026_form13f.zip", _holdings())
    _store_fails(root)
    build(root, datetime(2026, 11, 2, tzinfo=UTC))
    return root


def _ask(lake: Path, ticker: str, as_of: datetime = OCTOBER) -> MetricResult:
    return run_metric(lake, "crowding", ticker, as_of, by_ticker=True)


def _table(result: MetricResult) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(result.csv)))


def _combined(result: MetricResult) -> list[str]:
    assert result.security is not None
    return [item.cusip for item in result.security.combined]


# What the files prove ----------------------------------------------------------


@pytest.mark.parametrize(
    ("ticker", "verdict"),
    [
        ("MOVE", "pending_mark"),
        ("SPLT", "same_issuer"),
        ("TAKE", "not_proven"),
        ("SPIN", "not_proven"),
        ("ADRS", "positions_carried"),
        ("LEFT", "value_left"),
        ("JUMP", "same_issuer"),
        ("KEEP", "old_lives_on"),
        ("CLAS", "other_class"),
        ("PAST", "new_is_older"),
        ("REUS", "long_gap"),
    ],
)
def test_a_ticker_that_passed_on_is_judged(
    lake: Path, ticker: str, verdict: str
) -> None:
    latest = (lake / "builds" / "LATEST").read_text().strip()
    path = lake / "builds" / latest / "warehouse.duckdb"
    with duckdb.connect(str(path), read_only=True) as con:
        rows = con.execute(
            "select verdict, is_linked from marts.fct_cusip_changes where ticker = ?",
            [ticker],
        ).fetchall()
    linked = verdict in ("pending_mark", "same_issuer", "positions_carried")
    assert rows == [(verdict, linked)]


# What the tool says --------------------------------------------------------------


def test_a_change_of_cusip_is_not_read_as_selling(lake: Path) -> None:
    result = _ask(lake, "move")
    first, second = _table(result)
    assert (first["holders"], second["holders"]) == ("22", "22")
    assert (second["holders_change"], second["shares_change"]) == ("0", "0")
    assert second["filed_cusips"] == "10000A101 20000B102"
    assert _combined(result) == ["10000A101", "20000B102"]
    old, new = result.security.combined
    assert old.share_basis == new.share_basis
    assert "marked the new CUSIP" in new.combined_because
    assert "21 managers" in new.combined_because
    assert "?" in result.sql and "20000B102" not in result.sql
    assert set(result.provenance.sources) == {SOURCE, "sec-form13f"}
    # The old CUSIP and the new one lead to the same answer.
    for cusip in _combined(result):
        assert run_metric(lake, "crowding", cusip, OCTOBER).csv == result.csv


def test_a_change_is_used_only_once_its_file_was_published(lake: Path) -> None:
    # The change is of 12 May. Its file came out on 9 July, so midnight in New York
    # after it, 4 am UTC on the 10th, is the first moment it was known.
    before = _ask(lake, "MOVE", datetime(2026, 7, 10, 3, 59, tzinfo=UTC))
    assert _combined(before) == ["20000B102"]  # from the files of late May and June
    assert _table(before) == []
    after = _ask(lake, "MOVE", datetime(2026, 7, 10, 4, tzinfo=UTC))
    assert _combined(after) == ["10000A101", "20000B102"]
    assert _table(after)[0]["holders"] == "22"


def test_shares_are_not_compared_across_a_reverse_split(lake: Path) -> None:
    result = _ask(lake, "SPLT")
    first, second = _table(result)
    assert second["holders_change"] == "0" and second["shares_change"] == ""
    assert (first["shares"], second["shares"]) == ("253000", "25300")
    assert (first["share_basis"], second["share_basis"]) == ("0", "1")
    assert "not compared" in result.security.notes[0]
    # A ratio of one share for one is not believed when the price went up 20 times.
    jumped = _table(_ask(lake, "JUMP"))
    assert [row["share_basis"] for row in jumped] == ["0", "1"]
    assert jumped[1]["shares_change"] == ""
    # Before the reports that show the ratio were in, it was not known either way.
    early = _ask(lake, "SPLT", datetime(2026, 8, 16, tzinfo=UTC))
    assert _table(early)[1]["shares_change"] == ""


def test_what_managers_carried_over_counts_once_they_reported(lake: Path) -> None:
    result = _ask(lake, "ADRS")
    assert _combined(result) == ["10000H101", "20000J102"]
    assert _table(result)[1]["holders_change"] == "0"
    # 30 June and 48 days.
    early = _ask(lake, "ADRS", datetime(2026, 8, 17, 3, 59, tzinfo=UTC))
    assert _combined(early) == ["20000J102"]
    (other,) = early.security.not_combined
    assert other.cusip == "10000H101" and "nothing known at as_of" in other.why


@pytest.mark.parametrize(
    ("ticker", "why"),
    [
        ("TAKE", "nothing proves"),
        ("SPIN", "nothing proves"),
        ("LEFT", "under a third of their value"),
        ("KEEP", "listed under another ticker after"),
        ("CLAS", "two different share classes"),
        ("PAST", "listed under another ticker over 45 days before"),
        ("REUS", "more than 40 days"),
    ],
)
def test_another_security_is_left_out_and_named(
    lake: Path, ticker: str, why: str
) -> None:
    result = _ask(lake, ticker)
    assert len(_combined(result)) == 1
    (other,) = result.security.not_combined
    assert why in other.why
    assert other.cusip not in _combined(result)


def test_a_cusip_without_its_leading_zeros_counts(lake: Path) -> None:
    result = _ask(lake, "ZERO")
    assert result.security.combined[0].also_filed_as == "100Z101"
    assert [row["holders"] for row in _table(result)] == ["22", "22"]


def test_a_ticker_nobody_has_now_is_refused(
    lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="list no security under NOPE"):
        _ask(lake, "NOPE")
    # Long after its last day, another company may have it.
    monkeypatch.setattr(securities, "CURRENT", timedelta(days=90))
    with pytest.raises(ValueError, match="another company may have the ticker"):
        _ask(lake, "GONE")
    spring = _ask(lake, "GONE", datetime(2026, 5, 1, tzinfo=UTC))
    assert _combined(spring) == ["10000W101"]


def test_a_ticker_is_asked_as_the_file_writes_it(lake: Path) -> None:
    assert as_listed(" brk.b ") == "BRKB"
    for bad in ("BACpK", "A1", "", "X' OR 1=1"):
        with pytest.raises(ValueError):
            as_listed(bad)
    with pytest.raises(ValueError, match="expected form"):
        run_metric(lake, "crowding", "MOVE", OCTOBER)
    with pytest.raises(ValueError, match="not asked by ticker"):
        run_metric(lake, "insider_activity", "ZZZQ", OCTOBER, by_ticker=True)


def test_a_half_made_change_of_share_counts_is_blank() -> None:
    from quantflux_research.query import BASIS, _one_basis, _with_changes

    metric = load_metrics()["crowding"]
    columns = ["period_of_report", "holders", "shares", "lines_without_shares"]
    columns += [f"basis{n}_{x}" for n in (0, 1) for x in ("holders", "shares")]
    columns += ["basis0_lines_shares", "basis1_lines_shares", "value_usd"]
    rows = [
        (date(2026, 3, 31), 100, 1000, 0, 100, 0, 1000, None, 100, 0, 1),
        (date(2026, 6, 30), 100, 550, 0, 50, 50, 500, 50, 50, 50, 1),
        (date(2026, 9, 30), 100, 195, 2, 5, 95, 100, 95, 5, 95, 1),
    ]
    order = [0, 1, 2, 3, 4, 6, 5, 7, 8, 9, 10]
    names, out, notes = _one_basis(
        metric, columns, [tuple(row[i] for i in order) for row in rows], {0, 1}
    )
    names, out = _with_changes(metric, names, out)
    said = [dict(zip(names, row, strict=True)) for row in out]
    assert [row["shares"] for row in said] == [1000, None, 95]
    assert [row["lines_without_shares"] for row in said] == [0, 50, 7]
    assert [row[BASIS] for row in said] == [0, 0, 1]
    assert [row["shares_change"] for row in said] == [None, None, None]
    assert [row["holders_change"] for row in said] == [None, 0, 0]
    assert len(notes) == 1 and "two kinds" in notes[0]


# The files -----------------------------------------------------------------------


def _one(name: str = "SYNTHETIC", symbol: str = "SYNA") -> list[str]:
    return _row(JANUARY, FILLER[0], symbol, 9.0, name)


def test_a_file_is_checked_against_the_count_it_carries() -> None:
    fields = {"cnsfails.txt": ["CUSIP"]}
    check_archive(fails([_one()]), fields, CONFIG)
    with pytest.raises(ValueError, match="has 1 rows and says it has 2"):
        check_archive(fails([_one()], said=2), fields, CONFIG)
    bare = zipped({"cnsfails.txt": "CUSIP|SYMBOL|DESCRIPTION\nx|y|z\n"})
    with pytest.raises(ValueError, match="does not say how many"):
        check_archive(bare, fields, CONFIG)
    two = zipped({"a": "CUSIP\nx\n", "b": "CUSIP\nx\n"})
    with pytest.raises(ValueError, match="holds 2 files, not one"):
        check_archive(two, fields, CONFIG)


def test_an_odd_name_never_moves_a_column() -> None:
    sent = [_one("CORP IV | |"), _one("ENEL AM\xc9RICAS"), _one(symbol="SYNZZZZ\0\0")]
    head = "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\r\n"
    raw = head + "\r\n".join("|".join(row) for row in sent)
    raw += "\r\nTrailer record count 3\r\n"
    rows = [
        line.strip("\r").split("|")
        for line in table_text(raw.encode("latin-1"), CONFIG).strip().split("\n")
    ]
    assert {len(row) for row in rows} == {6}
    assert rows[1][4].split() == ["CORP", "IV"] and rows[1][5] == "9.0"
    assert rows[2][4] == "ENEL AM\xc9RICAS"
    assert rows[3][2] == "SYNZZZZ"


def test_a_half_month_that_should_be_out_is_missed(tmp_path: Path) -> None:
    from quantflux_research import status

    source = load_catalog()[SOURCE]
    assert sec_datasets.covered("cnsfails202602b.zip") == (
        date(2026, 2, 15),
        date(2026, 2, 28),
    )
    assert sec_datasets.covered("cnsfails202308b_0.zip")[1] == date(2023, 8, 31)
    raw = fails([_one()])
    for period in ("cnsfails202601a.zip", "cnsfails202602a.zip"):
        url = sec_datasets.HttpUrl(f"https://www.sec.gov/files/data/test/{period}")
        at = datetime(2026, 3, 20, tzinfo=UTC)
        sec_datasets.save(tmp_path, source, period, url, at, raw, {})
    gap = "no file covers 2026-01-15 to 2026-01-31"
    assert status.overdue(tmp_path, source, datetime(2026, 3, 30, tzinfo=UTC)) == gap
    late = status.overdue(tmp_path, source, datetime(2026, 4, 2, tzinfo=UTC))
    assert late == f"{gap}, after 2026-02-14"


def test_when_the_sec_changed_a_file_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, period = load_catalog()[SOURCE], "cnsfails202601a.zip"
    link = f"/files/data/fails-deliver-data/{period}"
    said = {"Last-Modified": "Fri, 30 Jan 2026 14:00:00 GMT"}
    changed = datetime(2026, 1, 30, 14, tzinfo=UTC)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == link:
            body = httpx.ByteStream(fails([_one()]))
            return httpx.Response(200, headers=said, stream=body)
        page = f'<a href="{link}">January 2026, first half</a>'
        return httpx.Response(200, stream=httpx.ByteStream(page.encode()))

    no_pause(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        accepted = ingest.load(
            tmp_path, source, {"period": period}, client, env=SEC_ENV
        )
    assert accepted.last_modified == changed
    # The landing file has it too, so a load checked again from disk still knows.
    (doc,) = landing_docs(tmp_path, source)
    assert doc["fetches"][1]["last_modified"] == changed.isoformat()
    assert "last_modified" not in doc["fetches"][0]
    # So does the checkpoint a broken load goes on from.
    sent = replace(response("https://www.sec.gov/files/x.zip"), last_modified=changed)
    first = crawl(tmp_path)
    first.wrap(Recording(lambda _url: sent))(sent.url)
    assert crawl(tmp_path).saved(sent.url) == sent
