"""The regime rule on made-up files, its reach to the risk gate, and FRED's adapter."""

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import duckdb
import httpx
import pytest
import yaml
from covenant.lake import store
from covenant.lake.ingest import Refused
from covenant.lake.sources import refuse_barred
from covenant.lake.store import held_at
from exec_fixtures import LIMITS, STRATEGY, order
from fsi_fixtures import fsi_csv, held_since, load_fsi, today, wave
from ingest_fixtures import landing_docs, no_pause
from mcp.shared.memory import create_connected_server_and_client_session

from quantflux_exec.broker import SimBroker
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import Quote
from quantflux_exec.server import Gateway
from quantflux_research import fred, ingest, server
from quantflux_research.build import build
from quantflux_research.calendar import EXCHANGE, load_calendar, sessions
from quantflux_research.project import project, tables
from quantflux_research.regime import (
    _sessions_behind,
    load_rule,
    query_regime,
    series,
)
from quantflux_research.registry import load_catalog
from quantflux_research.server import create_server

KEY = "0123456789abcdef0123456789abcdef"
ROOT = Path(__file__).parents[1]
SERIES = ("fred-vixcls", "fred-baa10y", "fred-nfci")


ENV = {"QUANTFLUX_FRED_API_KEY": KEY}


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch) -> None:
    no_pause(monkeypatch)


def fetch_series(root: Path, source_id: str, client: httpx.Client, env=ENV):
    # The catalog bars FRED series on their terms; the reader is what is tested here.
    source = load_catalog()[source_id].model_copy(update={"terms": None})
    return ingest.load(root, source, {}, client, env=env)


def payload(last: date, values: list[str], step: int = 1) -> bytes:
    days = [last - timedelta(days=step * n) for n in range(len(values))][::-1]
    rows = [
        {"date": d.isoformat(), "value": v} for d, v in zip(days, values, strict=True)
    ]
    return json.dumps({"observations": rows}).encode()


def load(root: Path, bodies: dict[str, bytes]) -> dict:
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        series = request.url.params["series_id"]
        source = f"fred-{series.lower()}"
        return httpx.Response(200, stream=httpx.ByteStream(bodies[source]))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        snaps = {sid: fetch_series(root, sid, client) for sid in bodies}
    assert all(request.url.params["api_key"] == KEY for request in seen)
    return snaps


def test_api_key_never_lands_in_the_lake(tmp_path: Path) -> None:
    load(tmp_path, {s: payload(date(2026, 3, 4), ["1"]) for s in SERIES})
    stored = b"".join(
        path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
    )
    assert KEY.encode() not in stored
    (manifest,) = (tmp_path / "manifests" / "fred-nfci").glob("*.json")
    snapshot = fred.SeriesSnapshot.model_validate_json(manifest.read_bytes())
    assert "api_key" not in str(snapshot.source_url)
    assert snapshot.series_id == "NFCI"
    by_version = partial(store.manifest_by_version, model=fred.SeriesSnapshot)
    assert by_version(tmp_path, "fred-nfci", manifest.stem) == snapshot
    for version in ("bad", "20260304150000000000-" + "0" * 32):
        with pytest.raises(ValueError):
            by_version(tmp_path, "fred-nfci", version)


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(400, text=f"bad key {KEY}"),
        lambda request: httpx.Response(302, headers={"Location": "https://x.test"}),
        lambda request: httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"{}")
        ),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError(str(request.url))),
    ],
)
def test_fetch_failures_store_nothing_and_hide_the_key(tmp_path: Path, respond) -> None:
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(ValueError) as caught,
    ):
        fetch_series(tmp_path, "fred-vixcls", client)
    assert KEY not in str(caught.value)
    assert not (tmp_path / "raw").exists()
    stored = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert KEY.encode() not in stored


def test_a_payload_the_reader_cannot_use_is_kept_but_never_a_snapshot(
    tmp_path: Path,
) -> None:
    respond = lambda request: httpx.Response(200, stream=httpx.ByteStream(b"[]"))  # noqa: E731
    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(Refused, match="missing observations"),
    ):
        fetch_series(tmp_path, "fred-vixcls", client)
    (doc,) = landing_docs(tmp_path, load_catalog()["fred-vixcls"])
    assert "missing observations" in doc["problem"] and doc["manifest"] is None
    assert KEY not in doc["fetches"][0]["url"]
    assert not (tmp_path / "manifests").exists()


def test_ingest_refuses_bad_keys(tmp_path: Path) -> None:
    with httpx.Client() as client, pytest.raises(ValueError, match="FRED API key"):
        fetch_series(tmp_path, "fred-vixcls", client, env={})


@pytest.mark.parametrize(
    "body",
    [
        b'{"observations": [1]}',
        b'{"observations": [{"date": "2026-01-01", "value": 1}]}',
        b'{"observations": [{"date": "2026-01-01", "value": "x"}]}',
        b'{"observations": [{"date": "2026-01-01", "value": "NaN"}]}',
        b'{"observations": [{"date": "2026-01-01", "value": "1"},'
        b' {"date": "2026-01-01", "value": "2"}]}',
    ],
)
def test_invalid_observations_are_refused(body: bytes) -> None:
    with pytest.raises(ValueError):
        fred.observations(body)


def test_missing_values_are_skipped() -> None:
    body = payload(date(2026, 1, 2), ["1", "."])
    assert fred.observations(body) == [(date(2026, 1, 1), Decimal(1))]


def new_york(day: date, hour: int = 11) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=EXCHANGE)


def read(root: Path, at: datetime):
    return query_regime(root, at, at, load_rule())


def held(root: Path, day: date, at: datetime, **file) -> None:
    """A lake whose newest copy was fetched at `at` and reads as that day's file."""
    held_since(root, load_fsi(root, fsi_csv(day, **file)), at)


def test_the_rule_ships_and_reads_only_what_may_be_stored() -> None:
    rule = load_rule()
    assert [c.source_id for c in rule.components] == ["ofr-fsi"]
    refuse_barred(load_catalog()[c.source_id] for c in rule.components)
    assert tables()["ofr_fsi"].column(rule.components[0].column)


TUESDAY = date(2026, 3, 10)


def test_calm_and_stressed(tmp_path: Path) -> None:
    held(tmp_path, TUESDAY, new_york(TUESDAY))
    calm = read(tmp_path, new_york(TUESDAY, 12))
    (reading,) = calm.components
    assert calm.state == "calm" and 45 < reading.percentile < 60
    assert reading.observation_date == "2026-03-06" and reading.sessions_behind == 1
    assert calm.as_of == new_york(TUESDAY, 12)

    held(tmp_path, TUESDAY, new_york(TUESDAY, 13), latest=4.9)
    assert read(tmp_path, new_york(TUESDAY, 14)).state == "stressed"
    # Asked about noon, it still says what was held at noon.
    assert read(tmp_path, new_york(TUESDAY, 12)).state == "calm"


def test_a_later_correction_is_not_known_before_it_was_fetched(tmp_path: Path) -> None:
    held(tmp_path, TUESDAY, new_york(TUESDAY))
    before = read(tmp_path, new_york(TUESDAY, 12))
    raised = lambda n: wave(n) + 1  # noqa: E731
    held(tmp_path, TUESDAY, new_york(TUESDAY, 13), value=raised, latest=4.0)
    again = read(tmp_path, new_york(TUESDAY, 12))
    assert again == before
    after = read(tmp_path, new_york(TUESDAY, 14)).components[0]
    assert (after.value, before.components[0].value) == (Decimal(4), Decimal(3))
    with pytest.raises(ValueError, match="No ofr-fsi snapshot by as_of"):
        read(tmp_path, new_york(TUESDAY, 10))


@pytest.mark.parametrize(
    ("last", "asked", "behind"),
    [
        (date(2026, 11, 20), date(2026, 11, 23), 0),  # a weekend is no session
        (date(2026, 11, 23), date(2026, 11, 27), 2),  # the day after Thanksgiving
        (date(2026, 12, 22), date(2026, 12, 28), 2),  # the Monday after Christmas
        (date(2026, 11, 9), date(2026, 11, 13), 3),  # after Veterans Day
        (date(2026, 4, 1), date(2026, 4, 6), 1),  # Easter Monday
        (date(2026, 11, 6), date(2026, 11, 13), None),  # four sessions
        (date(2026, 11, 20), date(2026, 11, 30), None),  # hidden by the holiday
    ],
)
def test_staleness_counts_sessions_not_days(
    tmp_path: Path, last: date, asked: date, behind: int | None
) -> None:
    body = fsi_csv(asked, last=last)
    assert body.splitlines()[-1].startswith(str(last).encode())
    held_since(tmp_path, load_fsi(tmp_path, body), new_york(asked, 9))
    if behind is None:
        with pytest.raises(ValueError, match="is stale: 4 sessions"):
            read(tmp_path, new_york(asked))
    else:
        assert read(tmp_path, new_york(asked)).components[0].sessions_behind == behind


def test_one_fetch_a_day_is_enough_on_every_session_to_the_end_of_2028() -> None:
    """The OFR publishes on federal business days, two behind. The day before's copy
    is read; the 48 hours then hold over every weekend, and 3 sessions every holiday."""
    federal = {c.day for c in load_calendar().closures if c.reason != "Good Friday"}
    for year in range(2026, 2029):
        october = [date(year, 10, day) for day in range(8, 15)]
        federal |= {next(day for day in october if day.weekday() == 0)}
        veterans = date(year, 11, 11)
        shift = {5: -1, 6: 1}.get(veterans.weekday(), 0)
        federal |= {veterans + timedelta(days=shift)}

    def back(day: date, steps: int) -> date:
        """The business day `steps` before the newest one up to `day`."""
        while True:
            if day.weekday() < 5 and day not in federal:
                if steps == 0:
                    return day
                steps -= 1
            day -= timedelta(days=1)

    limit = load_rule().components[0].max_sessions_behind
    behind = [
        _sessions_behind(back(day - timedelta(days=1), 2), day)
        for day in sessions(date(2026, 1, 15), date(2028, 12, 29))
    ]
    assert max(behind) == limit  # no slack that a stale copy could hide in


def test_missing_stale_or_thin_data_is_an_error(tmp_path: Path) -> None:
    rule, now = load_rule(), new_york(TUESDAY)
    with pytest.raises(ValueError, match="No ofr-fsi snapshot"):
        read(tmp_path, now)
    held(tmp_path, TUESDAY, now)
    with pytest.raises(ValueError, match="too old"):
        read(tmp_path, now + timedelta(hours=48, seconds=1))
    with pytest.raises(ValueError, match="future"):
        query_regime(tmp_path, now + timedelta(minutes=1), now, rule)
    with pytest.raises(ValueError, match="timezone"):
        query_regime(tmp_path, now.replace(tzinfo=None), now, rule)
    greedy = rule.model_copy(update={"stressed_when_at_least": 4})
    with pytest.raises(ValueError, match="more stressed components"):
        query_regime(tmp_path, now, now, greedy)
    with pytest.raises(ValueError, match="too little history"):
        held(tmp_path / "cut", TUESDAY, now, count=2000)
        read(tmp_path / "cut", now)
    # Past the declared calendar nothing is guessed.
    with pytest.raises(ValueError, match="declared range"):
        _sessions_behind(date(2028, 12, 28), date(2029, 1, 3))
    # A day that has not ended cannot have been observed.
    with pytest.raises(ValueError, match="is not before"):
        _sessions_behind(TUESDAY, TUESDAY)


@pytest.mark.parametrize(
    ("spoil", "said"),
    [
        (lambda b: b.replace(b"OFR FSI", b"FSI", 1), "lacks the field OFR FSI"),
        (lambda b: b.replace(b"3.000,3.000", b"3.000,30.00"), "categories_add_up"),
        (lambda b: b.replace(b"3.000,3.000", b"n/a,3.000"), "values_are_read"),
        (lambda b: b + b.splitlines()[-1] + b"\n", "one_row_per_day"),
        (lambda b: b.splitlines()[0] + b"\n", "holds no rows"),
        (lambda b: b"<html>busy</html>", "lacks the field"),
        # A second column of the same name: which one is the index?
        (
            lambda b: b.replace(b"markets\n", b"markets,OFR FSI\n"),
            "names a column twice",
        ),
        (lambda b: b.replace(b"Date,", b"ofr fsi,Date,"), "names a column twice"),
        (lambda b: fsi_csv(today(), last=today()), "two_business_days_behind"),
    ],
)
def test_a_file_that_breaks_its_contract_is_never_read(
    tmp_path: Path, spoil, said: str
) -> None:
    good = load_fsi(tmp_path, fsi_csv(today()))
    with pytest.raises(Refused, match=said) as refused:
        load_fsi(tmp_path, spoil(fsi_csv(today())))
    assert "3.000" not in str(refused.value)  # the refresh's log is public
    assert held_at(tmp_path, "ofr-fsi", datetime.now(UTC)) == good


@pytest.mark.parametrize(
    "spoil",
    [
        # A quote in a column nobody contracted once hid the rows after it.
        lambda rows: [
            f"{row},{'Notes' if n == 0 else chr(34) + 'p' if n == 2598 else 'p'}"
            for n, row in enumerate(rows)
        ],
        lambda rows: [*rows[:-1], " " + rows[-1]],
        lambda rows: [rows[0], *reversed(rows[1:])],
    ],
)
def test_what_is_read_is_what_was_judged(tmp_path: Path, spoil) -> None:
    rows = fsi_csv(today(), latest=4.9).decode().splitlines()
    load_fsi(tmp_path, "\n".join(spoil(rows)).encode())
    entry = held_at(tmp_path, "ofr-fsi", datetime.now(UTC))
    values = series(tmp_path, entry, load_rule().components[0])
    assert len(values) == 2600 and values[-1][1] == Decimal("4.9")


def test_an_older_file_never_replaces_a_newer_one(tmp_path: Path) -> None:
    newest = fsi_csv(today())
    load_fsi(tmp_path, newest)
    load_fsi(tmp_path, newest)  # the same file again, as on a weekend
    with pytest.raises(Refused, match="ends before the accepted copy"):
        load_fsi(tmp_path, fsi_csv(today() - timedelta(days=7)))


def test_a_rejection_counts_from_when_it_was_made(tmp_path: Path) -> None:
    good = load_fsi(tmp_path, fsi_csv(today()))
    bad = load_fsi(tmp_path, fsi_csv(today(), latest=4.9))
    held_then = held_at(tmp_path, "ofr-fsi", bad.retrieved_at)
    store.decide(tmp_path, "ofr-fsi", bad.dataset_version, "reject", "a test")
    now = datetime.now(UTC)
    assert held_then == bad and held_at(tmp_path, "ofr-fsi", now) == good
    log = tmp_path / "rejected" / "ofr-fsi.jsonl"
    entry = json.loads(log.read_text())
    later = {**entry, "at": (now + timedelta(hours=1)).isoformat()}
    log.write_text(json.dumps(later) + "\n")
    assert held_at(tmp_path, "ofr-fsi", now) == bad


def test_a_file_that_lost_most_of_its_days_is_refused(tmp_path: Path) -> None:
    load_fsi(tmp_path, fsi_csv(today()))
    with pytest.raises(Refused, match="rows may be missing"):
        load_fsi(tmp_path, fsi_csv(today(), count=1000))


def test_the_index_is_built_from_the_same_file(tmp_path: Path) -> None:
    load_fsi(tmp_path, fsi_csv(today()))
    built = build(tmp_path)
    warehouse = tmp_path / "builds" / built.build_id / "warehouse.duckdb"
    with duckdb.connect(str(warehouse), read_only=True) as con:
        found = con.execute(
            "select count(*), last(ofr_fsi order by day) from staging.stg_ofr_fsi"
        ).fetchone()
    assert found == (2600, 3.0)
    assert built.inputs["ofr-fsi"][0].records == 2600


def test_no_regime_is_read_from_a_source_its_terms_bar(
    tmp_path: Path, monkeypatch
) -> None:
    load_fsi(tmp_path, fsi_csv(today()))  # data alone is not enough
    catalog = load_catalog()
    fsi = catalog["ofr-fsi"]
    terms = fsi.terms.model_copy(update={"may_store": False})
    barred_fsi = fsi.model_copy(update={"terms": terms})
    monkeypatch.setattr(server, "load_catalog", lambda: catalog | {fsi.id: barred_fsi})

    async def ask() -> str:
        async with create_connected_server_and_client_session(
            create_server(tmp_path)
        ) as session:
            result = await session.call_tool("get_regime", {})
            assert result.isError
            return result.content[0].text

    assert "ofr-fsi: its publisher's terms" in asyncio.run(ask())
    assert not (tmp_path / "results").exists()  # nothing for a proposal to cite


def test_the_refresh_covers_each_regime_source_every_day() -> None:
    """Fetched and backed up by a job that runs weekends too: a Friday copy is over
    48 hours old on Monday."""
    text = (ROOT / ".github/workflows/refresh.yml").read_text()
    flow = yaml.safe_load(text)
    fetched, daily = set(), set()
    for job in flow["jobs"].values():
        ran = "\n".join(step.get("run", "") for step in job["steps"])
        sources = set(re.findall(r"quantflux-ingest ([a-z0-9-]+)", ran))
        fetched |= sources
        crons = re.findall(r"schedule == '([^']+)'", job["if"])
        assert set(crons) <= {c["cron"] for c in flow[True]["schedule"]}
        if any(cron.endswith(" * * *") for cron in crons):
            daily |= sources
    datasets = project().config.remote.datasets.values()
    kept = {source for part in datasets for source in part.sources}
    assert fetched <= kept
    assert {c.source_id for c in load_rule().components} <= daily


def test_no_step_of_the_refresh_is_skipped_for_want_of_a_secret() -> None:
    """A job that skips its work and ends green hides a lake that no longer grows."""
    flow = yaml.safe_load((ROOT / ".github/workflows/refresh.yml").read_text())
    for name, job in flow["jobs"].items():
        steps = job["steps"]
        pulls = [i for i, step in enumerate(steps) if step.get("id") == "pull"]
        assert len(pulls) == 1, name
        assert not [step for step in steps[: pulls[0] + 1] if "if" in step], name
        assert not [step for step in steps if "continue-on-error" in step], name


def test_research_regime_reaches_the_risk_gate(tmp_path: Path) -> None:
    load_fsi(tmp_path, fsi_csv(today()))

    picked: list[str] = []

    async def ask() -> dict:
        async with create_connected_server_and_client_session(
            create_server(tmp_path)
        ) as session:
            result = await session.call_tool("get_regime", {})
            assert not result.isError, result.content
            # A reading of a moment the caller picks is no evidence for the gate.
            past = await session.call_tool(
                "get_regime", {"as_of": result.structuredContent["as_of"]}
            )
            assert not past.isError, past.content
            picked.append(past.structuredContent["result_id"])
            version = result.structuredContent["components"][0]["dataset_version"]
            provenance = await session.call_tool(
                "get_provenance", {"source_id": "ofr-fsi", "dataset_version": version}
            )
            assert provenance.structuredContent["records"] == 2600
            return result.structuredContent

    regime = asyncio.run(ask())
    assert regime["state"] == "calm"
    now = datetime.now(UTC)
    clock = [now]
    gateway = Gateway(
        limits=LIMITS,
        limits_sha256="0" * 64,
        strategies={STRATEGY.id: STRATEGY},
        brokers={
            "alpaca": SimBroker(
                Decimal(100_000), {"ACME": Quote(price=Decimal(100), as_of=now)}
            )
        },
        ledger=Ledger(tmp_path),
        results_dir=tmp_path / "results",
        clock=lambda: clock[0],
    )
    proposal = gateway.propose(order(), "Calm regime", [regime["result_id"]], "Stop 90")
    report = gateway.check(proposal)
    assert report.passed, [c for c in report.checks if c.status == "fail"]
    chosen = gateway.propose(order(), "Calm then", picked, "Stop 90")
    checks = {c.name: c for c in gateway.check(chosen).checks}
    assert checks["data_freshness"].detail == "No regime reading"
    # Once it is old the same reading no longer lets an entry through.
    later = now + timedelta(seconds=LIMITS.freshness.regime_seconds + 60)
    clock[0] = later
    quotes = {"ACME": Quote(price=Decimal(100), as_of=later)}
    gateway.brokers["alpaca"] = SimBroker(Decimal(100_000), quotes)
    checks = {c.name: c for c in gateway.check(proposal).checks}
    assert checks["data_freshness"].status == "fail"
    assert "Regime reading is" in checks["data_freshness"].detail
