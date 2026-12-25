"""The one command, quantflux-ingest: catalog-driven jobs, --list, --reparse."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from covenant.lake.sources import Asked, adapter_type
from covenant.lake.store import newest_per_period
from dataset_fixtures import form345
from ingest_fixtures import AGENT, landing_docs, manifests, no_pause, respond

from quantflux_research import ingest
from quantflux_research.project import context
from quantflux_research.registry import Source, load_catalog

INDEX = (
    b'<a href="/files/structureddata/data/insider/2026q3_form345.zip">x</a>'
    b'<a href="/files/structureddata/data/insider/2026q2_form345.zip">y</a>'
)
EMPTY = b'{"adjusted": false, "results": []}'
FULL = b'{"adjusted": false, "results": [{"T": "SYNA"}]}'


@pytest.fixture(autouse=True)
def unpaced(monkeypatch: pytest.MonkeyPatch) -> None:
    no_pause(monkeypatch)


def run(
    patch: pytest.MonkeyPatch,
    lake: Path,
    client: httpx.Client,
    *argv: str,
    agent: str = AGENT,
) -> None:
    patch.setenv("QUANTFLUX_LAKE", str(lake))
    patch.setenv("QUANTFLUX_SEC_USER_AGENT", agent)
    patch.setattr(sys, "argv", ["quantflux-ingest", *argv])
    # A client per run, as the command makes one; only ingest sees the stand-in.
    transport = client._transport
    stand_in = SimpleNamespace(
        Client=lambda **settings: httpx.Client(transport=transport),
        HTTPError=httpx.HTTPError,
    )
    patch.setattr(ingest, "httpx", stand_in)
    ingest.main()


def periods(lake: Path, source_id: str) -> dict[str, int]:
    files = newest_per_period(lake, source_id)
    return {entry.period: entry.records for entry in files}


def test_a_day_range_fetches_what_is_due_and_an_empty_day_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daily = "massive-stocks-daily"
    days = ("--start", "2026-03-05", "--end", "2026-03-09")  # Thursday to Monday
    seen: list[httpx.Request] = []
    early = {"/v2/aggs/grouped/locale/us/market/stocks/2026-03-09": EMPTY, "/v2/": FULL}
    run(monkeypatch, tmp_path, respond(early, seen), daily, *days)
    assert periods(tmp_path, daily) == {
        "2026-03-05": 1,
        "2026-03-06": 1,
        "2026-03-09": 0,
    }
    # Monday was fetched before the vendor had it. Only Monday is asked again.
    seen.clear()
    run(monkeypatch, tmp_path, respond({"/v2/": FULL}, seen), daily, *days)
    assert [request.url.path.rsplit("/", 1)[-1] for request in seen] == ["2026-03-09"]
    assert periods(tmp_path, daily)["2026-03-09"] == 1
    seen.clear()
    run(monkeypatch, tmp_path, respond({"/v2/": FULL}, seen), daily, *days)
    assert seen == []


def test_one_refused_load_does_not_stop_the_others_but_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    daily = "massive-stocks-daily"
    pages = {
        "/v2/aggs/grouped/locale/us/market/stocks/2026-03-05": b"<html>",
        "/v2/": FULL,
    }
    with pytest.raises(SystemExit) as stopped:
        run(
            monkeypatch,
            tmp_path,
            respond(pages),
            daily,
            "--start",
            "2026-03-05",
            "--end",
            "2026-03-06",
        )
    assert stopped.value.code == 1
    assert periods(tmp_path, daily) == {"2026-03-06": 1}
    printed = capsys.readouterr()
    assert "not JSON" in printed.err and "1 load(s) were refused" in printed.err
    refused = [doc for doc in landing_docs(tmp_path, source(daily)) if doc["problem"]]
    assert [doc["scope"] for doc in refused] == [{"period": "2026-03-05"}]

    # The same load, checked again from disk by name.
    (path,) = [
        p
        for p in (tmp_path / "landing" / daily).glob("*.json")
        if json.loads(p.read_text())["problem"]
    ]
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, respond({}), "--reparse", daily, path.stem)
    assert "not JSON" in capsys.readouterr().err
    assert len(manifests(tmp_path, source(daily))) == 1


def test_a_missing_file_stops_only_itself_but_a_refused_key_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    daily, days = "massive-stocks-daily", ("--start", "2026-03-05", "--end")
    pages = {"/v2/aggs/grouped/locale/us/market/stocks/2026-03-06": FULL}
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, respond(pages), daily, *days, "2026-03-06")
    assert "answered 404" in capsys.readouterr().err
    assert periods(tmp_path, daily) == {"2026-03-06": 1}  # the 5th had no file

    asked = []

    def refuse(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(403)

    client = httpx.Client(transport=httpx.MockTransport(refuse))
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path / "b", client, daily, *days, "2026-03-06")
    assert len(asked) == 1


@pytest.mark.parametrize("source_id", ["massive-splits", "sec-form13f"])
def test_a_run_without_its_secret_fails(
    source_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub gives a job an empty text for a secret nobody has set."""

    def publisher(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(401)

    monkeypatch.setenv("QUANTFLUX_MASSIVE_API_KEY", "")
    client = httpx.Client(transport=httpx.MockTransport(publisher))
    asked = ["--new"] if source_id.startswith("sec-") else []
    with pytest.raises(SystemExit) as stopped:
        run(monkeypatch, tmp_path, client, source_id, *asked, agent="")
    assert stopped.value.code
    assert not manifests(tmp_path, source(source_id))


def test_the_command_sets_a_file_aside_and_takes_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    daily = "massive-stocks-daily"
    days = ("--start", "2026-03-05", "--end", "2026-03-05")
    run(monkeypatch, tmp_path, respond({"/v2/": FULL}), daily, *days)
    (path,) = manifests(tmp_path, source(daily))
    client = respond({})
    with pytest.raises(SystemExit):  # no reason given
        run(monkeypatch, tmp_path, client, daily, "--reject", path.stem)
    assert "--reason" in capsys.readouterr().err
    why = ("--reason", "the vendor withdrew it")
    run(monkeypatch, tmp_path, client, daily, "--reject", path.stem, *why)
    assert json.loads(capsys.readouterr().out)["reason"] == why[1]
    assert periods(tmp_path, daily) == {}
    run(monkeypatch, tmp_path, client, daily, "--restore", path.stem, *why)
    assert periods(tmp_path, daily) == {"2026-03-05": 1}


def source(source_id: str) -> Source:
    return load_catalog()[source_id]


def test_list_prints_the_index_and_a_file_name_fetches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    insider = "sec-insider-transactions"
    client = respond({"/files/": form345(), "/data-research/": INDEX})
    run(monkeypatch, tmp_path, client, insider, "--list")
    assert capsys.readouterr().out.split() == [
        "2026q2_form345.zip",
        "2026q3_form345.zip",
    ]
    assert manifests(tmp_path, source(insider)) == []
    assert landing_docs(tmp_path, source(insider))[0]["got"] == 1  # the page is kept

    run(monkeypatch, tmp_path, client, insider, "2026q3_form345.zip")
    printed = json.loads(capsys.readouterr().out)
    assert printed["period"] == "2026q3_form345.zip" and "members" not in printed
    assert len(manifests(tmp_path, source(insider))) == 1
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, client, insider, "2019q1_form345.zip")
    assert "not listed on the SEC index page" in capsys.readouterr().err


def test_new_fetches_only_the_listed_files_the_lake_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    insider = "sec-insider-transactions"
    client = respond({"/files/": form345(), "/data-research/": INDEX})
    run(monkeypatch, tmp_path, client, insider, "2026q3_form345.zip")
    capsys.readouterr()
    run(monkeypatch, tmp_path, client, insider, "--new")
    assert json.loads(capsys.readouterr().out)["period"] == "2026q2_form345.zip"
    run(monkeypatch, tmp_path, client, insider, "--new")
    assert "holds every file" in capsys.readouterr().out
    assert len(manifests(tmp_path, source(insider))) == 2


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["no-such-source"], "Unknown source"),
        (["massive-stocks-daily"], "needs --start and --end"),
        (["alpaca-stocks-daily"], "do not allow a stored copy"),
        (["sec-companyfacts"], "needs one or more CIKs"),
        (["sec-companyfacts", "abc"], "CIK must be"),
        (["sec-insider-transactions"], "needs file names"),
        (["massive-splits", "--list"], "no index to list"),
        (["massive-splits", "--new"], "no index to list"),
        (["fred-vixcls"], "do not allow a stored copy"),
        (["fred-baa10y"], "do not allow a stored copy"),
        (["fred-nfci"], "do not allow a stored copy"),
        (["--reparse", "fred-vixcls", "any"], "do not allow a stored copy"),
        (["--reparse", "massive-splits"], "--reparse takes one load"),
        (["--reparse", "massive-splits", "nothing"], "no landed load"),
    ],
)
def test_a_run_that_cannot_start_says_why_and_asks_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    argv: list[str],
    message: str,
) -> None:
    seen: list[httpx.Request] = []
    monkeypatch.setenv("QUANTFLUX_FRED_API_KEY", "0" * 32)  # a key changes nothing
    with pytest.raises(SystemExit) as stopped:
        run(monkeypatch, tmp_path, respond({}, seen), *argv)
    assert stopped.value.code == 1 and message in capsys.readouterr().err
    assert seen == []


def _jobs(lake: Path, *arguments: str) -> list[dict[str, str]]:
    """The loads a command line asks for."""
    args = ingest._parser().parse_args(arguments)
    source = load_catalog()[args.source]
    asked = Asked(tuple(args.items), args.start, args.end, args.since)
    return adapter_type(source).jobs(context(source, lake), asked)


def test_the_catalog_says_what_each_source_s_jobs_are(tmp_path: Path) -> None:
    jobs = _jobs(tmp_path, "alpaca-stocks-daily", "syna", "--end", "2026-03-06")
    assert [(job["symbol"], job["adjustment"]) for job in jobs] == [
        ("SYNA", "raw"),
        ("SYNA", "all"),
    ]
    assert {job["start"] for job in jobs} == {"2016-01-01"}  # the catalog's `since`
    months = _jobs(tmp_path, "massive-dividends", "--since", "2026-11-15")
    assert months[0] == {"period": "2026-11"} and len(months) >= 4
    assert _jobs(tmp_path, "massive-splits") == [{"period": "snapshot"}]
