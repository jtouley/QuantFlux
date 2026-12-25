"""checkpoint.py: what counts as the same request, the same load, a stale
checkpoint and a spent run. Fakes only.

Ported from health-data-registry's test_checkpoint.py.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ingest_fixtures import Recording, crawl, response

from quantflux_research import checkpoint
from quantflux_research.fetch import FetchRefused
from quantflux_research.store import RawFetch

SAVED_AT = datetime(2026, 1, 1, tzinfo=UTC)  # when ingest_fixtures.response says


def test_a_saved_response_is_answered_from_disk_not_asked_again(tmp_path: Path) -> None:
    first, again = Recording(), Recording()
    get = crawl(tmp_path).wrap(first)
    got = [get(url).content for url in ("u1", "u2")]
    resumed = crawl(tmp_path).wrap(again)
    assert [resumed(url).content for url in ("u1", "u2", "u3")] == [*got, b"u3"]
    assert (first.urls, again.urls) == (["u1", "u2"], ["u3"])


def test_the_bytes_are_saved_before_the_checkpoint_names_them(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    order: list[str] = []
    keep, write = c.keep, c._write
    c.keep = lambda got: (order.append("bytes"), keep(got))[1]
    c._write = lambda complete=False: (order.append("checkpoint"), write(complete))[1]
    c.wrap(response)("u")
    assert order == ["bytes", "checkpoint"]


def test_a_saved_response_whose_bytes_changed_is_asked_again(tmp_path: Path) -> None:
    got = crawl(tmp_path).wrap(response)("u")
    path = tmp_path / "raw" / got.sha256
    path.chmod(0o644)
    path.write_bytes(b"other")
    assert crawl(tmp_path).saved("u") is None


def test_another_scope_is_another_crawl(tmp_path: Path) -> None:
    crawl(tmp_path, scope="2024").wrap(response)("u")
    assert crawl(tmp_path, scope="2025").saved("u") is None
    assert crawl(tmp_path, scope="2024").saved("u") is not None
    assert checkpoint.fingerprint({"page_size": 1}) != checkpoint.fingerprint(
        {"page_size": 2}
    )


def refuse(url: str) -> RawFetch:
    raise FetchRefused("Run it again later.", retry=True)


def saved_then_refused(tmp_path: Path) -> checkpoint.Crawl:
    """A crawl with one response saved, at "saved", and one refused, at "u"."""
    c = crawl(tmp_path)
    c.wrap(response)("saved")
    with pytest.raises(FetchRefused):
        c.wrap(refuse)("u")
    return c


def test_an_error_stays_until_its_request_succeeds(tmp_path: Path) -> None:
    saved_then_refused(tmp_path)
    assert crawl(tmp_path).errors == {"u": "Run it again later."}
    resumed = crawl(tmp_path)
    resumed.wrap(response)("u")
    assert resumed.errors == {} and crawl(tmp_path).errors == {}


def test_an_error_never_names_a_key(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    with pytest.raises(FetchRefused):
        c.wrap(refuse)("https://h.example/a?apiKey=SECRET&x=1")
    assert "SECRET" not in c.path.read_text()
    assert list(crawl(tmp_path).errors) == ["https://h.example/a?x=1"]


def test_a_finished_crawl_forgets_its_responses_and_errors(tmp_path: Path) -> None:
    c = saved_then_refused(tmp_path)
    c.complete()
    held = json.loads(c.path.read_text(encoding="utf-8"))
    assert (held["complete"], held["units"], held["errors"]) == (True, {}, {})
    assert crawl(tmp_path).saved("saved") is None


def test_the_time_limit_counts_from_the_start_of_the_run(tmp_path: Path) -> None:
    now = [100.0]
    get = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0]).wrap(response)
    now[0] = 109.0
    get("u1")
    now[0] = 110.0
    with pytest.raises(checkpoint.TimeUp):
        get("u2")
    # A later load of the same run shares its start, so it stops at once.
    later = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0], started=100.0)
    with pytest.raises(checkpoint.TimeUp):
        later.wrap(response)("u2")
    assert later.wrap(response)("u1").content == b"u1"  # what is saved needs no time


def test_an_old_checkpoint_is_dropped_not_mixed_with_new_pages(tmp_path: Path) -> None:
    crawl(tmp_path).wrap(response)("page-1")
    soon = crawl(
        tmp_path, resume_within_s=3600, now=lambda: SAVED_AT + timedelta(hours=1)
    )
    assert soon.stale is None and soon.saved("page-1") is not None
    late = crawl(
        tmp_path,
        resume_within_s=3600,
        now=lambda: SAVED_AT + timedelta(hours=1, seconds=1),
    )
    assert late.saved("page-1") is None and "too old" in (late.stale or "")
    asked = Recording()
    late.wrap(asked)("page-1")
    assert asked.urls == ["page-1"]  # read again from the first request


def test_changed_declarations_start_a_new_crawl(tmp_path: Path) -> None:
    saved_then_refused(tmp_path)
    changed = crawl(tmp_path, config="b")
    assert changed.errors == {} and changed.saved("saved") is None
    assert "declarations changed" in (changed.stale or "")
