"""Ingestion (landing.py, ingest.py): every response is saved and listed before
anything reads it, a load that fails its check is never listed for a build,
and a re-read needs no network.

Ported from health-data-registry's test_landing.py. Synthetic pages only.
"""

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from covenant.lake import ingest as shared
from covenant.lake.checkpoint import TimeUp
from covenant.lake.fetch import FetchRefused
from covenant.lake.ingest import Refused, with_retries
from covenant.lake.store import Load, RawObjectCorrupt, newest_per_period
from covenant.project import Crawl
from ingest_fixtures import (
    SEC_ENV,
    answer,
    landing_docs,
    manifests,
    no_pause,
    respond,
    split_pages,
)

from quantflux_research import ingest, vendor_json
from quantflux_research.project import context, project
from quantflux_research.registry import load_catalog
from quantflux_research.store import latest_snapshot


@pytest.fixture(autouse=True)
def unpaced(monkeypatch: pytest.MonkeyPatch) -> None:
    no_pause(monkeypatch)


def splits(lake: Path, client: httpx.Client, **over):
    source = load_catalog()["massive-splits"]
    return ingest.load(lake, source, {"period": "snapshot"}, client, env={}, **over)


def failing_at(pages: dict[str, bytes], cursor: str, seen: list[str]) -> httpx.Client:
    """`pages`, but the connection drops on the page with `cursor`."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.params.get("cursor") == cursor:
            raise httpx.ReadTimeout("dropped")
        return answer(pages, request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def pages_of(entry: Load) -> list[tuple[str, str]]:
    return [(str(page.source_url), page.raw_sha256) for page in entry.pages]


def test_the_landing_file_lists_what_arrived(tmp_path: Path) -> None:
    source = load_catalog()["massive-splits"]
    entry = splits(tmp_path, respond(split_pages(3)))
    (doc,) = landing_docs(tmp_path, source)
    assert doc["dataset"] == source.id and doc["method"] == "massive"
    assert doc["fetched_all"] is True and doc["got"] == len(doc["fetches"]) == 3
    assert doc["problem"] is None and doc["manifest"] == entry.dataset_version
    for fetched, page in zip(doc["fetches"], entry.pages, strict=True):
        raw = tmp_path / "raw" / fetched["sha256"]
        assert fetched["size"] == raw.stat().st_size
        assert fetched["url"] == str(page.source_url) and fetched["retrieved_at"]
        assert fetched["sha256"] == page.raw_sha256


def test_each_response_is_listed_before_the_next_is_asked_for(tmp_path: Path) -> None:
    source = load_catalog()["massive-splits"]
    listed: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        docs = landing_docs(tmp_path, source)
        listed.append(docs[0]["got"] if docs else 0)
        return answer(split_pages(3), request)

    splits(tmp_path, httpx.Client(transport=httpx.MockTransport(handler)))
    assert listed == [0, 1, 2]


def test_a_paged_fetch_interrupted_at_page_3_goes_on_from_disk(tmp_path: Path) -> None:
    whole = splits(tmp_path / "whole", respond(split_pages(4)))

    lake, seen = tmp_path / "lake", []
    with pytest.raises(FetchRefused):
        splits(lake, failing_at(split_pages(4), "p3", seen))
    source = load_catalog()["massive-splits"]
    (doc,) = landing_docs(lake, source)
    assert (doc["got"], doc["fetched_all"]) == (2, False)
    assert doc["problem"].startswith("interrupted") and manifests(lake, source) == []
    assert len(seen) == 3

    again: list[httpx.Request] = []
    resumed = splits(lake, respond(split_pages(4), again))
    assert [request.url.params.get("cursor") for request in again] == ["p3", "p4"]
    assert pages_of(resumed) == pages_of(whole)
    assert resumed.records == whole.records == 4
    # The resumed load lists every page it used, the two read from disk too.
    assert landing_docs(lake, source)[-1]["got"] == 4
    assert newest_per_period(lake, source.id) == [resumed]


def test_a_stale_checkpoint_starts_the_list_again(tmp_path: Path) -> None:
    with pytest.raises(FetchRefused):
        splits(tmp_path, failing_at(split_pages(4), "p3", []))
    source = load_catalog()["massive-splits"]
    state = next((tmp_path / "crawl_state" / "units" / source.id).glob("*.json"))
    held = json.loads(state.read_text())
    for unit in held["units"].values():
        old = datetime.fromisoformat(unit["retrieved_at"]) - timedelta(days=1)
        unit["retrieved_at"] = old.isoformat()
    state.write_text(json.dumps(held))
    # The list changed since: nothing of yesterday's pages may be mixed in.
    changed = {"/v3/reference/": b'{"results": [{"id": "NEW"}, {"id": "NEW2"}]}'}
    again: list[httpx.Request] = []
    entry = splits(tmp_path, respond(changed, again))
    assert len(again) == 1 and len(entry.pages) == 1 and entry.records == 2


def test_a_page_3_that_is_not_json_is_kept_and_named_with_no_manifest(
    tmp_path: Path,
) -> None:
    source = load_catalog()["massive-splits"]
    pages = split_pages(4, bad={3: b"<html>busy</html>"})
    with pytest.raises(Refused, match="not JSON"):
        splits(tmp_path, respond(pages))
    (doc,) = landing_docs(tmp_path, source)
    assert (doc["got"], doc["fetched_all"], doc["manifest"]) == (3, False, None)
    assert "not JSON" in doc["problem"]
    kept = [(tmp_path / "raw" / f["sha256"]).read_bytes() for f in doc["fetches"]]
    assert kept[2] == b"<html>busy</html>" and all(kept)
    assert manifests(tmp_path, source) == []
    # A failed check ends the load: the next one asks for page 1 again.
    again: list[httpx.Request] = []
    splits(tmp_path, respond(split_pages(4), again))
    assert len(again) == 4


def test_a_refused_load_is_never_read_by_a_build_or_a_reader(tmp_path: Path) -> None:
    catalog = load_catalog()
    good = splits(tmp_path, respond(split_pages(2)))
    with pytest.raises(Refused):
        splits(tmp_path, respond(split_pages(4, bad={2: b"[]"})))
    assert newest_per_period(tmp_path, "massive-splits") == [good]

    wrong_cik = respond({"/api/xbrl/": b'{"cik": 456, "facts": {}}'})
    with pytest.raises(Refused, match="wrong CIK"):
        facts = catalog["sec-companyfacts"]
        ingest.load(tmp_path, facts, {"cik": "123"}, wrong_cik, env=SEC_ENV)
    assert latest_snapshot(tmp_path) is None
    assert latest_snapshot(tmp_path, cik="0000000123") is None

    env = {"QUANTFLUX_FRED_API_KEY": "0" * 32}
    with pytest.raises(Refused):
        vix = catalog["fred-vixcls"].model_copy(update={"terms": None})
        ingest.load(tmp_path, vix, {}, respond({"/fred/": b"{}"}), env=env)
    assert not (tmp_path / "manifests" / "fred-vixcls").exists()
    assert len(list((tmp_path / "landing").rglob("*.json"))) == 4


def test_a_failed_fetch_leaves_a_landing_file_of_what_did_arrive(
    tmp_path: Path,
) -> None:
    source = load_catalog()["massive-splits"]
    with pytest.raises(FetchRefused, match="answered 404"):
        splits(tmp_path, respond({}))
    (doc,) = landing_docs(tmp_path, source)
    assert (doc["got"], doc["fetched_all"]) == (0, False) and "404" in doc["problem"]


# The re-read ------------------------------------------------------------------


def refused_daily(lake: Path) -> tuple[str, bytes]:
    """A daily file the check refuses, and the name of its load."""
    source = load_catalog()["massive-stocks-daily"]
    body = b'{"adjusted": true, "results": [{"T": "SYNA"}]}'
    with pytest.raises(Refused):
        scope = {"period": "2026-03-02"}
        ingest.load(lake, source, scope, respond({"/v2/": body}), env={})
    (path,) = (lake / "landing" / source.id).glob("*.json")
    return path.stem, body


def test_a_reparse_reads_the_saved_bytes_with_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = load_catalog()["massive-stocks-daily"]
    name, body = refused_daily(tmp_path)
    with pytest.raises(ValueError, match="adjusted"):
        ingest.reparse(tmp_path, source, name)  # the same check, the same answer
    assert manifests(tmp_path, source) == []
    # The check was wrong, not the data: once fixed, the load is accepted as
    # it was fetched. There is no client to ask.
    monkeypatch.setattr(vendor_json, "_unadjusted", lambda body: None)
    entry = ingest.reparse(tmp_path, source, name)
    (doc,) = landing_docs(tmp_path, source)
    fetched = doc["fetches"][0]
    assert entry.raw_sha256 == fetched["sha256"] == hashlib.sha256(body).hexdigest()
    assert entry.retrieved_at == datetime.fromisoformat(fetched["retrieved_at"])
    assert doc["manifest"] == entry.dataset_version and doc["problem"] is None
    assert "adjusted" in doc["was_refused_for"]
    assert newest_per_period(tmp_path, source.id) == [entry]
    with pytest.raises(ValueError, match="already accepted"):
        ingest.reparse(tmp_path, source, name)


def test_a_reparse_refuses_what_it_cannot_stand_behind(tmp_path: Path) -> None:
    source = load_catalog()["massive-splits"]
    with pytest.raises(ValueError, match="no landed load"):
        ingest.reparse(tmp_path, source, "20260101T000000.000000Z-1")
    with pytest.raises(ValueError, match="no landed load"):
        ingest.reparse(tmp_path, source, "../../x")
    with pytest.raises(Refused):
        splits(tmp_path, respond(split_pages(4, bad={3: b"<html>"})))
    (path,) = (tmp_path / "landing" / source.id).glob("*.json")
    with pytest.raises(ValueError, match="did not fetch everything"):
        ingest.reparse(tmp_path, source, path.stem)

    daily = load_catalog()["massive-stocks-daily"]
    name, body = refused_daily(tmp_path)
    raw = tmp_path / "raw" / hashlib.sha256(body).hexdigest()
    raw.chmod(0o644)
    raw.write_bytes(b"other bytes")
    with pytest.raises(RawObjectCorrupt, match="other bytes than its name"):
        ingest.reparse(tmp_path, daily, name)


# The run's settings -----------------------------------------------------------


def test_the_packaged_settings_load_and_bound_the_waits() -> None:
    crawling = project().config.ingest.crawl
    assert crawling.resume_within_s > max(crawling.retry_waits_s)
    held = crawling.model_dump()
    for waits in ([10], [7200], [300, 300, 300, 300]):
        with pytest.raises(ValueError):
            Crawl.model_validate(held | {"retry_waits_s": waits})
    with pytest.raises(ValueError):
        Crawl.model_validate(held | {"state_datasets": {}})


def test_a_failed_request_is_tried_again_after_each_wait_then_given_up(
    tmp_path: Path,
) -> None:
    crawling = project().config.ingest.crawl
    slept: list[float] = []
    seen: list[str] = []
    client = failing_at(split_pages(3), "p2", seen)
    with pytest.raises(FetchRefused):
        with_retries(crawling, lambda: splits(tmp_path, client), slept.append)
    assert slept == crawling.retry_waits_s
    # Page 1 was asked for once; only the failed page was asked for again.
    assert [url.count("cursor") for url in seen] == [0, 1, 1, 1]
    with pytest.raises(FetchRefused, match="404"):
        with_retries(
            crawling, lambda: splits(tmp_path / "b", respond({})), slept.append
        )
    assert len(slept) == len(crawling.retry_waits_s)  # a 404 is not tried again


def test_a_spent_run_stops_cleanly_and_the_next_goes_on(tmp_path: Path) -> None:
    source = load_catalog()["massive-splits"]
    spent = project().config.ingest.crawl.model_copy(update={"time_limit_s": 0.000001})
    first: list[httpx.Request] = []
    given = context(source, tmp_path, {})
    given = replace(given, ingest=given.ingest.model_copy(update={"crawl": spent}))
    with pytest.raises(TimeUp):
        shared.load(
            given, {"period": "snapshot"}, respond(split_pages(2), first), started=-1e9
        )
    assert first == [] and manifests(tmp_path, source) == []
    assert landing_docs(tmp_path, source)[0]["problem"].startswith("interrupted")
    assert splits(tmp_path, respond(split_pages(2))).records == 2
