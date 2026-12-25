"""FRED ingestion, the regime rule, and the regime reaching the risk gate."""

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import httpx
import pytest
import yaml
from exec_fixtures import LIMITS, STRATEGY, order
from ingest_fixtures import landing_docs, no_pause
from mcp.shared.memory import create_connected_server_and_client_session

from quantflux_exec.broker import SimBroker
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import Quote
from quantflux_exec.server import Gateway
from quantflux_research import fred, ingest, server, store
from quantflux_research.backup import backup
from quantflux_research.regime import RegimeRule, load_rule, query_regime
from quantflux_research.registry import Source, barred, load_catalog
from quantflux_research.server import create_server

KEY = "0123456789abcdef0123456789abcdef"
ROOT = Path(__file__).parents[1]
SERIES = ("fred-vixcls", "fred-baa10y", "fred-nfci")


ENV = {"QUANTFLUX_FRED_API_KEY": KEY}


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch) -> None:
    no_pause(monkeypatch)


def fetch_series(root: Path, source_id: str, client: httpx.Client, env=ENV):
    return ingest.load(root, load_catalog()[source_id], {}, client, env=env)


def payload(last: date, values: list[str], step: int = 1) -> bytes:
    days = [last - timedelta(days=step * n) for n in range(len(values))][::-1]
    rows = [{"date": d.isoformat(), "value": v} for d, v in zip(days, values)]
    return json.dumps({"observations": rows}).encode()


def history(latest: str, count: int = 300) -> list[str]:
    """count - 1 values from 1 to 100 in a cycle, then the latest value."""
    return [str(1 + n % 100) for n in range(count - 1)] + [latest]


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


def calm_lake(root: Path, today: date, vix: str = "50", spread: str = "50") -> None:
    load(
        root,
        {
            "fred-vixcls": payload(today - timedelta(days=1), history(vix)),
            "fred-baa10y": payload(today - timedelta(days=1), history(spread)),
            "fred-nfci": payload(today - timedelta(days=3), history("50"), step=7),
        },
    )


def test_api_key_never_lands_in_the_lake(tmp_path: Path) -> None:
    calm_lake(tmp_path, date(2026, 3, 4))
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
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError) as caught:
            fetch_series(tmp_path, "fred-vixcls", client)
    assert KEY not in str(caught.value)
    assert not (tmp_path / "raw").exists()
    stored = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert KEY.encode() not in stored


def test_a_payload_the_reader_cannot_use_is_kept_but_never_a_snapshot(
    tmp_path: Path,
) -> None:
    respond = lambda request: httpx.Response(200, stream=httpx.ByteStream(b"[]"))  # noqa: E731
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ingest.Refused, match="missing observations"):
            fetch_series(tmp_path, "fred-vixcls", client)
    (doc,) = landing_docs(tmp_path, load_catalog()["fred-vixcls"])
    assert "missing observations" in doc["problem"] and doc["manifest"] is None
    assert KEY not in doc["fetches"][0]["url"]
    assert not (tmp_path / "manifests").exists()
    assert fred.latest_series(tmp_path, "fred-vixcls", datetime.now(UTC)) is None


def test_ingest_refuses_bad_keys(tmp_path: Path) -> None:
    with httpx.Client() as client:
        with pytest.raises(ValueError, match="FRED API key"):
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


def test_rule_ships_with_the_package() -> None:
    rule = load_rule()
    assert {c.source_id for c in rule.components} == set(SERIES)
    assert set(SERIES) <= set(load_catalog())


def at(today: date) -> datetime:
    return datetime.combine(today, datetime.min.time(), UTC) + timedelta(hours=20)


def test_calm_and_stressed(tmp_path: Path) -> None:
    today = datetime.now(UTC).date()
    calm_lake(tmp_path, today)
    now = datetime.now(UTC)
    calm = query_regime(tmp_path, now, now, load_rule())
    assert calm.state == "calm"
    assert [r.percentile for r in calm.components] == [Decimal("50.3")] * 3
    assert calm.components[0].history == 300

    calm_lake(tmp_path, today, vix="99")
    now = datetime.now(UTC)
    one = query_regime(tmp_path, now, now, load_rule())
    assert (one.state, one.stressed_components) == ("calm", 1)

    calm_lake(tmp_path, today, vix="99", spread="100")
    now = datetime.now(UTC)
    stressed = query_regime(tmp_path, now, now, load_rule())
    assert (stressed.state, stressed.stressed_components) == ("stressed", 2)
    assert stressed.components[1].percentile == 100

    earlier = query_regime(tmp_path, calm.as_of, now, load_rule())
    assert earlier.state == "calm"


def test_missing_stale_or_thin_data_is_an_error(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    rule = load_rule()
    with pytest.raises(ValueError, match="No fred-vixcls snapshot"):
        query_regime(tmp_path, now, now, rule)
    calm_lake(tmp_path, now.date())
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="too old"):
        query_regime(tmp_path, now + timedelta(hours=49), now + timedelta(days=3), rule)
    with pytest.raises(ValueError, match="future"):
        query_regime(tmp_path, now + timedelta(minutes=1), now, rule)
    with pytest.raises(ValueError, match="timezone"):
        query_regime(tmp_path, now.replace(tzinfo=None), now, rule)
    strict = rule.model_copy(update={"min_history": 301})
    with pytest.raises(ValueError, match="too little history"):
        query_regime(tmp_path, now, now, strict)
    greedy = rule.model_copy(update={"stressed_when_at_least": 4})
    with pytest.raises(ValueError, match="more stressed components"):
        query_regime(tmp_path, now, now, greedy)

    old = tmp_path / "old"
    load(old, {"fred-vixcls": payload(now.date() - timedelta(days=7), history("1"))})
    one = RegimeRule.model_validate(
        rule.model_dump()
        | {"stressed_when_at_least": 1, "components": [rule.components[0]]}
    )
    with pytest.raises(ValueError, match="stale"):
        query_regime(old, now + timedelta(seconds=1), now + timedelta(seconds=1), one)
    empty = tmp_path / "empty"
    load(empty, {"fred-vixcls": json.dumps({"observations": []}).encode()})
    later = datetime.now(UTC)
    with pytest.raises(ValueError, match="no observations"):
        query_regime(empty, later, later, one)


def licensed() -> dict[str, Source]:
    """The catalog as it would be with every publisher's written permission."""
    return {
        name: source.model_copy(update={"terms": None})
        for name, source in load_catalog().items()
    }


def test_no_regime_is_read_from_series_whose_terms_bar_a_copy(tmp_path: Path) -> None:
    calm_lake(tmp_path, datetime.now(UTC).date())  # data alone does not allow it

    async def ask() -> str:
        async with create_connected_server_and_client_session(
            create_server(tmp_path)
        ) as session:
            result = await session.call_tool("get_regime", {})
            assert result.isError
            return result.content[0].text

    said = asyncio.run(ask())
    assert all(f"{series}: its publisher's terms" in said for series in SERIES)
    assert not (tmp_path / "results").exists()  # nothing for a proposal to cite


def test_the_refresh_covers_each_regime_series_its_terms_allow() -> None:
    """Fetched and backed up when allowed, neither when barred. Once a permission is
    recorded in the catalog this fails until the refresh covers the series."""
    text = (ROOT / ".github/workflows/refresh.yml").read_text()
    steps = [s for job in yaml.safe_load(text)["jobs"].values() for s in job["steps"]]
    ran = "\n".join(step.get("run", "") for step in steps)
    fetched = set(re.findall(r"quantflux-ingest ([a-z0-9-]+)", ran))
    kept = {source for held in backup().datasets.values() for source in held.sources}
    assert fetched and fetched <= kept
    catalog = load_catalog()
    for component in load_rule().components:
        allowed = barred(catalog[component.source_id]) is None
        assert (component.source_id in fetched) is allowed
        assert (component.source_id in kept) is allowed


def test_research_regime_reaches_the_risk_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "load_catalog", licensed)
    calm_lake(tmp_path, datetime.now(UTC).date())

    async def ask() -> dict:
        async with create_connected_server_and_client_session(
            create_server(tmp_path)
        ) as session:
            result = await session.call_tool("get_regime", {})
            assert not result.isError, result.content
            assert (
                await session.call_tool("describe_dataset", {"source_id": "fred-nfci"})
            ).structuredContent["loaded"] is True
            version = result.structuredContent["components"][2]["dataset_version"]
            provenance = await session.call_tool(
                "get_provenance", {"source_id": "fred-nfci", "dataset_version": version}
            )
            assert provenance.structuredContent["series_id"] == "NFCI"
            return result.structuredContent

    regime = asyncio.run(ask())
    assert regime["state"] == "calm"
    now = datetime.now(UTC)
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
    )
    proposal = gateway.propose(order(), "Calm regime", [regime["result_id"]], "Stop 90")
    report = gateway.check(proposal)
    assert report.passed, [c for c in report.checks if c.status == "fail"]
