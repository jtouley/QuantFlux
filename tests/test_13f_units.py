"""Each 13F filing's unit, size and repeats, judged from what managers reported, built
by dbt.

Two securities, AA at 50 dollars and BB at 20, are held by five managers who follow
the form, in 2022 (thousands) and in 2026 (dollars). Every other filing here is wrong
in one way, or looks wrong and is not. All of it is synthetic (hard rule 11).
"""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from dataset_fixtures import COVER, INFO, SUB13F, form345, store, tsv, zipped

from quantflux_research.build import build
from quantflux_research.query import run_metric

AA, BB, COMMON, RARE = "000000AA0", "000000BB0", "000000DD0", "000000CC0"
EE, LISTED = "000000EE0", "000000FF0"
Q3_2022, Q1_2026, Q2_2026 = "30-SEP-2022", "31-MAR-2026", "30-JUN-2026"
FILED = {Q3_2022: "14-NOV-2022", Q1_2026: "14-MAY-2026", Q2_2026: "14-AUG-2026"}
LATER = "28-AUG-2026"
FOLLOWS = [(AA, 100, 5000), (BB, 100, 2000)]
FIVE = [(c, 100, p) for c, p in [(AA, 5000), (BB, 2000), (COMMON, 1000), (EE, 3000)]]
FIVE = [*FIVE, (AA, 101, 5050)]
# So the odd lines are as rare as on real filings, or the mart's rules fail the build.
MANY = [(COMMON, n, n * 10) for n in range(1, 401)]
PEERS = [*FOLLOWS, (EE, 100, 3000)]


def _thousands(lines: list[tuple]) -> list[tuple]:
    return [
        (cusip, shares, value // 1000, *rest) for cusip, shares, value, *rest in lines
    ]


def _times(n: int, lines: list[tuple]) -> list[tuple]:
    return [(cusip, shares * n, value * n) for cusip, shares, value in lines]


# Per case: the manager, the quarter, the amendment type if it is one, and its lines as
# filed: CUSIP, shares, value and, for an option or a bond, its type and put or call.
FILINGS: dict[str, tuple[str, str, str, list[tuple]]] = {
    **{f"2022 {n}": (f"P{n}", Q3_2022, "", _thousands(PEERS)) for n in range(5)},
    **{f"q1 {n}": (f"P{n}", Q1_2026, "", [*PEERS, (COMMON, 1, 10)]) for n in range(5)},
    **{
        f"q2 {n}": (f"P{n}", Q2_2026, "", [*PEERS, *MANY, (LISTED, 100, 9000)])
        for n in range(5)
    },
    "dollars in 2022": (
        "A",
        Q3_2022,
        "",
        [(AA, 200, 10000), (AA, 9, 450, "SH", "Put")],
    ),
    "thousands in 2026": ("B", Q2_2026, "", [(AA, 200, 10), (BB, 1000, 20)]),
    # A bond's principal may be in thousands too, so it says nothing of the unit.
    "bond": ("C", Q2_2026, "", [(AA, 100, 5000), *[(RARE, 7, 7000, "PRN", "")] * 3]),
    "ten times over": ("D", Q2_2026, "", [(AA, 100, 55000), (BB, 100, 22000)]),
    "swapped": ("E", Q2_2026, "", [(AA, 5000, 100), (BB, 2000, 100), (EE, 3000, 100)]),
    "one line wrong": (
        "F",
        Q2_2026,
        "",
        [(AA, 100, 5000), (AA, 60, 3000), (BB, 7_000_000, 2000)],
    ),
    "nothing to compare": ("G", Q2_2026, "", [(RARE, 10, 1)]),
    "options only": ("H", Q2_2026, "", [(AA, 10, 500, "SH", "Call")]),
    # Its eight lines of COMMON outnumber the seven others that quarter, and must not
    # make the managers who are right about it look wrong.
    "many lines in thousands": (
        "I",
        Q1_2026,
        "",
        [
            (cusip, 1000 * n, price * n)
            for cusip, price, count in [
                (COMMON, 10, 8),
                (AA, 50, 9),
                (BB, 20, 7),
                (EE, 30, 6),
            ]
            for n in range(1, count + 1)
        ],
    ),
    # The value is as the manager always files it; the shares are 1,000 times too big.
    "usual size": ("J", Q1_2026, "", FOLLOWS),
    "shares too big": ("J", Q2_2026, "", [(AA, 100_000, 5000), (BB, 100_000, 2000)]),
    # Shares and values 1,000 times too big together, on every line.
    "usual size of five": ("K", Q1_2026, "", FIVE),
    "all too big": ("K", Q2_2026, "", _times(1000, FIVE)),
    # A holding that lists is worth 1,000 times the rest, and is real.
    "before a listing": ("L", Q1_2026, "", FIVE),
    "after a listing": ("L", Q2_2026, "", [*FIVE, (LISTED, 200_000, 18_000_000)]),
    "first report": ("M", Q2_2026, "", [(AA, 11, 550), (BB, 12, 240), (EE, 13, 390)]),
    # A restatement called new holdings: one line changed, the other two are the same.
    "restated as new": (
        "M",
        Q2_2026,
        "NEW HOLDINGS",
        [(AA, 11, 550), (BB, 12, 240), (EE, 14, 420)],
    ),
    "second report": ("N", Q2_2026, "", [(AA, 21, 1050)]),
    # Truly new holdings, more of AA among them, and one line filed before.
    "new holdings": (
        "N",
        Q2_2026,
        "NEW HOLDINGS",
        [(AA, 22, 1100), (BB, 23, 460), (AA, 21, 1050)],
    ),
    # A restatement replaces the report from the day it is public, whatever it repeats.
    "until restated": ("Q", Q2_2026, "", [(AA, 31, 1550)]),
    "restated later": ("Q", Q2_2026, "RESTATEMENT", [(AA, 31, 1550), (BB, 32, 640)]),
    # One made the same day was public as soon as the report it replaces.
    "wrong file": ("R", Q2_2026, "", [(AA, 41, 2050)]),
    "restated that day": ("R", Q2_2026, "RESTATEMENT", [(BB, 42, 840)]),
    # What only the replaced report held is new again.
    "added later": (
        "R",
        Q2_2026,
        "NEW HOLDINGS",
        [(AA, 41, 2050), (EE, 43, 1290), (BB, 42, 840)],
    ),
    # A spreadsheet dropped the leading zeros, and a manager typed lower case.
    "short cusip": ("O", Q2_2026, "", [(AA.lower(), 100, 5000), (BB[2:], 100, 2000)]),
}


def _archive(late: int = 0) -> bytes:
    """The filings, and `late` more in October that report AA at ten times its price."""
    subs, cover, info = [], [], []
    managers = {
        who: n for n, who in enumerate(dict.fromkeys(f[0] for f in FILINGS.values()))
    }
    for n, (name, (who, quarter, amends, lines)) in enumerate(FILINGS.items(), 1):
        accession, form = f"0000000003-26-{n:06}", "13F-HR/A" if amends else "13F-HR"
        filed = LATER if name.endswith("later") else FILED[quarter]
        subs.append([accession, filed, form, f"{managers[who]:010}", quarter])
        flag = "Y" if amends else "N"
        cover.append([accession, quarter, flag, amends, who, "13F HOLDINGS REPORT"])
        for cusip, shares, value, *rest in lines:
            kind, option = rest or ("SH", "")
            key, security = str(len(info) + 1), f"SYNTHETIC {cusip}"
            line = [accession, key, security, "COM", cusip, str(value), str(shares)]
            info.append([*line, kind, option, "SOLE"])
    for n in range(late):
        accession = f"0000000005-26-{n:06}"
        subs.append([accession, "10-OCT-2026", "13F-HR", f"{900 + n:010}", Q2_2026])
        cover.append([accession, Q2_2026, "N", "", "Late", "13F HOLDINGS REPORT"])
        line = [accession, str(len(info) + 1), "SYNTHETIC", "COM", AA, "50000", "100"]
        info.append([*line, "SH", "", "SOLE"])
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
    store(root, "sec-form13f", "01jun2026-31aug2026_form13f.zip", _archive())
    build(root, datetime(2026, 11, 2, tzinfo=UTC))
    return root


Line = tuple[str, str, int | None, Decimal | None, Decimal | None]


@pytest.fixture(scope="module")
def lines(lake: Path) -> dict[str, list[Line]]:
    """Per filing, as the mart has them: CUSIP, status, multiplier, shares, dollars."""
    latest = (lake / "builds" / "LATEST").read_text().strip()
    found: dict[str, list[Line]] = {name: [] for name in FILINGS}
    with duckdb.connect(
        str(lake / "builds" / latest / "warehouse.duckdb"), read_only=True
    ) as con:
        rows = con.execute(
            "select accession_number, cusip, value_status, value_multiplier, shares, "
            "value_usd from marts.fct_13f_holdings order by infotable_sk"
        ).fetchall()
    for accession, *line in rows:
        found[list(FILINGS)[int(accession[-6:]) - 1]].append(tuple(line))
    return found


GONE = (None, None, None)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (
            "2022 0",
            [(AA, "confirmed", 1000, 100, 5000), (BB, "confirmed", 1000, 100, 2000)],
        ),
        ("q2 0", [(AA, "confirmed", 1, 100, 5000), (BB, "confirmed", 1, 100, 2000)]),
        # The whole filing changes unit, its option line too.
        (
            "dollars in 2022",
            [(AA, "corrected", 1, 200, 10000), (AA, "corrected", 1, 9, 450)],
        ),
        (
            "thousands in 2026",
            [(AA, "corrected", 1000, 200, 10000), (BB, "corrected", 1000, 1000, 20000)],
        ),
        (
            "bond",
            [(AA, "confirmed", 1, 100, 5000), *[(RARE, "confirmed", 1, 7, 7000)] * 3],
        ),
        ("ten times over", [(AA, "disputed", *GONE), (BB, "disputed", *GONE)]),
        (
            "swapped",
            [(AA, "disputed", *GONE), (BB, "disputed", *GONE), (EE, "disputed", *GONE)],
        ),
        (
            "one line wrong",
            [
                (AA, "confirmed", 1, 100, 5000),
                (AA, "confirmed", 1, 60, 3000),
                (BB, "disputed", 1, None, None),
            ],
        ),
        ("nothing to compare", [(RARE, "unchecked", 1, 10, 1)]),
        ("options only", [(AA, "unchecked", 1, 10, 500)]),
        ("q1 0", [(AA, "confirmed", 1, 100, 5000), (BB, "confirmed", 1, 100, 2000)]),
        ("shares too big", [(AA, "disputed", *GONE), (BB, "disputed", *GONE)]),
        ("all too big", [(c, "disputed", *GONE) for c in (AA, BB, COMMON, EE, AA)]),
        ("restated as new", []),
        ("second report", [(AA, "confirmed", 1, 21, 1050)]),
        (
            "new holdings",
            [(AA, "confirmed", 1, 22, 1100), (BB, "confirmed", 1, 23, 460)],
        ),
        ("until restated", [(AA, "confirmed", 1, 31, 1550)]),
        (
            "restated later",
            [(AA, "confirmed", 1, 31, 1550), (BB, "confirmed", 1, 32, 640)],
        ),
        ("wrong file", []),
        ("restated that day", [(BB, "confirmed", 1, 42, 840)]),
        (
            "added later",
            [(AA, "confirmed", 1, 41, 2050), (EE, "confirmed", 1, 43, 1290)],
        ),
        (
            "short cusip",
            [(AA, "confirmed", 1, 100, 5000), (BB, "confirmed", 1, 100, 2000)],
        ),
    ],
)
def test_a_filing_is_read_as_its_peers_and_its_past_show(
    lines: dict[str, list[Line]], name: str, expected: list[Line]
) -> None:
    assert lines[name][: len(expected) or None] == expected


def test_one_filing_with_many_lines_does_not_set_the_price(
    lines: dict[str, list[Line]],
) -> None:
    common = [lines[f"q1 {n}"][3] for n in range(5)]
    assert common == [(COMMON, "confirmed", 1, 1, 10)] * 5
    assert {line[1] for line in lines["many lines in thousands"]} == {"corrected"}


def test_a_holding_that_lists_is_not_an_error(lines: dict[str, list[Line]]) -> None:
    assert lines["after a listing"][-1] == (LISTED, "confirmed", 1, 200_000, 18_000_000)


def _crowding(lake: Path, cusip: str, as_of: datetime) -> dict[str, str]:
    head, row = run_metric(lake, "crowding", cusip, as_of, 1).csv.splitlines()
    return dict(zip(head.split(","), row.split(","), strict=True))


def test_crowding_counts_what_it_leaves_out(lake: Path) -> None:
    found = _crowding(lake, BB, datetime(2026, 10, 1, tzinfo=UTC))
    # A manager whose line is disputed is still a holder; its numbers add nothing.
    assert found["period_of_report"] == "2026-06-30"
    assert (found["holders"], found["shares"]) == ("17", "1809")
    assert found["value_usd"] == "36180"
    assert found["lines_without_shares"] == found["lines_without_value_usd"] == "5"


def test_a_restatement_counts_from_the_day_after_it_was_filed(lake: Path) -> None:
    # Filed on 28 August, so public by midnight in New York, which is 4 am UTC.
    before = _crowding(lake, BB, datetime(2026, 8, 29, 3, 59, tzinfo=UTC))
    after = _crowding(lake, BB, datetime(2026, 8, 29, 4, tzinfo=UTC))
    assert (before["holders"], before["shares"]) == ("16", "1777")
    assert (after["holders"], after["shares"]) == ("17", "1809")
    # What it repeats is counted once on either side of it.
    sides = [
        _crowding(lake, AA, datetime(2026, 8, day, tzinfo=UTC)) for day in (28, 30)
    ]
    assert sides[0]["holders"] != "0" and sides[0]["shares"] != "0"
    added = int(sides[1]["shares"]) - int(sides[0]["shares"])
    assert added == 41  # manager R's new holding, not manager Q's restated 31


@pytest.fixture(scope="module")
def late_lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The same lake with 25 late filers who are wrong about AA, more than all the
    managers who reported it on time."""
    root = tmp_path_factory.mktemp("late")
    store(root, "sec-insider-transactions", "2026q3_form345.zip", form345())
    store(root, "sec-form13f", "01jun2026-31aug2026_form13f.zip", _archive(late=25))
    build(root, datetime(2026, 11, 2, tzinfo=UTC))
    return root


def _on_time(lake: Path) -> list[tuple]:
    latest = (lake / "builds" / "LATEST").read_text().strip()
    path = lake / "builds" / latest / "warehouse.duckdb"
    with duckdb.connect(str(path), read_only=True) as con:
        return con.execute(
            "select accession_number, infotable_sk, value_status, shares, value_usd, "
            "verdict_at from marts.fct_13f_holdings where filing_date < '2026-10-01' "
            "order by all"
        ).fetchall()


def test_a_late_report_never_changes_what_was_said(lake: Path, late_lake: Path) -> None:
    assert _on_time(lake) == _on_time(late_lake)
    september = datetime(2026, 9, 1, tzinfo=UTC)
    said = [run_metric(root, "crowding", AA, september) for root in (lake, late_lake)]
    assert said[0].csv == said[1].csv
    assert not any("after as_of" in note for note in said[0].not_covered)


def test_an_early_question_says_its_verdicts_came_later(lake: Path) -> None:
    # On 16 August other managers could still report; from the 17th, 48 days after the
    # quarter, midnight in New York, nothing they file changes a verdict.
    early = run_metric(lake, "crowding", AA, datetime(2026, 8, 17, 3, 59, tzinfo=UTC))
    (note,) = [n for n in early.not_covered if "after as_of" in n]
    assert "of 2026-06-30" in note and "up to 2026-08-17" in note
    settled = run_metric(lake, "crowding", AA, datetime(2026, 8, 17, 4, tzinfo=UTC))
    assert not any("after as_of" in n for n in settled.not_covered)
