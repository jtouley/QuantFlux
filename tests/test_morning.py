"""The morning check: ready on a good day, and each thing that makes it not so."""

import json
import shutil
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from exec_fixtures import ALIAS, LIMITS
from ingest_fixtures import no_pause
from paper_weeks import FIRST, LAST, WEEKS, at, play, write_files, write_prices
from test_regime import history, payload

from quantflux_exec.admin import clear_kill_switch
from quantflux_exec.alpaca import account_scope
from quantflux_exec.ledger import Ledger
from quantflux_research import morning
from quantflux_research.fred import SeriesSnapshot
from quantflux_research.registry import load_catalog
from quantflux_research.store import new_version, publish, save_manifest

NOW = at(LAST, 10)


def gauges(lake: Path, latest: str = "50", hours: int = 2) -> None:
    """The three stress gauges, as they were loaded some hours before NOW."""
    import hashlib

    fetched = NOW - timedelta(hours=hours)
    for source_id, step in (("fred-vixcls", 1), ("fred-baa10y", 1), ("fred-nfci", 7)):
        raw = payload(LAST - timedelta(days=1), history(latest), step)
        sha = hashlib.sha256(raw).hexdigest()
        publish(lake / "raw" / sha, raw)
        entry = SeriesSnapshot(
            source_url="https://api.stlouisfed.org/fred/series/observations",
            retrieved_at=fetched,
            raw_sha256=sha,
            dataset_version=new_version(fetched),
            series_id=source_id.removeprefix("fred-").upper(),
        )
        save_manifest(lake, load_catalog()[source_id].id, entry)


@pytest.fixture(scope="module")
def played(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("morning")
    with pytest.MonkeyPatch.context() as patch:
        no_pause(patch)
        weeks = play(root, patch, WEEKS)
        (root / "risk.yaml").write_text(weeks.limits.model_dump_json())
    write_prices(root)
    return root


@pytest.fixture
def lake(played, tmp_path) -> Path:
    found = Path(shutil.copytree(played, tmp_path / "lake"))
    gauges(found)
    return found


def look(lake: Path, now=NOW) -> dict[str, morning.Item]:
    desk = morning.Desk(
        lake=lake,
        ledger=Ledger(lake, namespace=account_scope(ALIAS)),
        limits_path=lake / "risk.yaml",
        strategies=lake / "strategies",
        strategy_id="swing",
        now=now,
    )
    return {item.what: item for item in morning.morning(desk)}


def only(found: dict[str, morning.Item], what: str, state: str, text: str) -> None:
    """One item is not ready, says why, and nothing else is troubled by it."""
    assert (found[what].state, text in found[what].detail) == (state, True), found[what]
    others = {name: item for name, item in found.items() if name != what}
    assert all(item.state == "ready" for item in others.values()), others


def test_a_good_morning(lake) -> None:
    found = look(lake)
    assert {item.state for item in found.values()} == {"ready"}, found
    assert len(morning.render(list(found.values())).splitlines()) == len(morning.ITEMS)


def test_a_closed_market(lake) -> None:
    found = look(lake, at(LAST + timedelta(days=1), 10))
    assert found["today"].state == "look" and "closed" in found["today"].detail


def test_an_old_regime_reading(lake) -> None:
    shutil.rmtree(lake / "manifests")
    only(look(lake), "regime", "NOT READY", "quantflux-ingest")
    gauges(lake, hours=72)
    only(look(lake), "regime", "NOT READY", "too old")


def test_a_stressed_market(lake) -> None:
    gauges(lake, latest="100", hours=1)
    only(look(lake), "regime", "look", "refuses new entries")


def test_old_or_missing_prices(lake) -> None:
    shutil.rmtree(lake / "builds")
    only(look(lake), "prices", "NOT READY", "quantflux-build")
    from eval_fixtures import Row, write_mart

    write_mart(lake, [Row("ACME", day, 100.0) for day in WEEKS[:-2]])
    only(look(lake), "prices", "NOT READY", f"No {WEEKS[-2]} close for 2")


def reconciliations(lake: Path) -> list[Path]:
    folder = lake / "ledger" / account_scope(ALIAS) / "reconciliation"
    return sorted(folder.glob("*.json"))


def test_today_not_reconciled(lake) -> None:
    reconciliations(lake)[-1].unlink()
    only(look(lake), "reconciliation", "NOT READY", "Not run today")


def test_yesterday_not_reconciled(lake) -> None:
    reconciliations(lake)[-2].unlink()
    only(look(lake), "reconciliation", "look", f"not on {WEEKS[-2]}")


def test_a_close_that_is_not_known_yet(lake) -> None:
    folder = lake / "ledger" / account_scope(ALIAS) / "reading"
    path = sorted(folder.glob("*.json"))[-1]
    event = json.loads(path.read_text())
    event["payload"]["day_start_equity"] = "0"
    path.write_text(json.dumps(event))
    only(look(lake), "reconciliation", "NOT READY", "is not recorded yet")


def test_a_difference_with_the_broker(lake) -> None:
    path = reconciliations(lake)[-1]
    event = json.loads(path.read_text())
    finding = {
        "kind": "unknown_to_us",
        "what": "order",
        "ledger": None,
        "at_broker": "",
    }
    event["payload"]["findings"] = [finding | {"broker_order_id": "o-1"}]
    path.write_text(json.dumps(event))
    only(look(lake), "reconciliation", "NOT READY", "already failed")


def test_a_broken_record(lake) -> None:
    path = reconciliations(lake)[5]
    path.write_text("{")
    found = look(lake)["reconciliation"]
    assert found.state == "NOT READY"


def test_the_kill_switch(lake) -> None:
    ledger = Ledger(lake)
    ledger.append("kill_switch", {"on": True, "reason": "x"}, NOW)
    only(look(lake), "kill switch", "NOT READY", "clear-kill-switch")
    clear_kill_switch(ledger, "seen", NOW + timedelta(seconds=1))
    assert look(lake)["kill switch"].state == "ready"


def test_the_limits(lake) -> None:
    path = lake / "risk.yaml"
    good = json.loads(path.read_text())
    path.write_text(json.dumps(good | {"crypto_max_pct": 3}))
    only(look(lake), "limits", "NOT READY", "restart it")
    path.write_text(json.dumps(good | {"position_max_per_underlying_pct": 0}))
    assert "refuse every entry" in look(lake)["limits"].detail
    path.write_text(json.dumps(good | {"accounts": {"alpaca": "PA0SECRETNUMBER"}}))
    detail = look(lake)["limits"].detail
    assert "ValidationError" in detail and "SECRET" not in detail


def test_limits_too_tight_to_follow_the_backtest(lake) -> None:
    path = lake / "risk.yaml"
    tight = {"position_max_per_underlying_pct": Decimal(10)}
    path.write_text(LIMITS.model_copy(update=tight).model_dump_json())
    found = look(lake)["room to track"]
    assert found.state == "look" and "allow 10% invested" in found.detail


def test_the_strategy(lake) -> None:
    path = lake / "strategies" / "swing.yaml"
    good = path.read_text()
    path.write_text(good + "# edited\n")
    only(look(lake), "strategy", "NOT READY", "restart it")
    body = yaml.safe_load(good)
    body["research"]["split"]["sealed"]["end"] = LAST
    path.write_text(yaml.safe_dump(body))
    only(look(lake), "strategy", "look", "Its own windows run to")
    path.write_text(yaml.safe_dump(body | {"asset_classes": ["stock", "option"]}))
    assert "do not model ['option']" in look(lake)["strategy"].detail
    path.unlink()
    assert look(lake)["strategy"].state == "NOT READY"


def test_day_one(tmp_path) -> None:
    """Before anything has run, each line says what to run."""
    write_files(tmp_path)
    (tmp_path / "risk.yaml").write_text(LIMITS.model_dump_json())
    found = look(tmp_path, at(FIRST, 9))
    for what in ("regime", "prices", "reconciliation"):
        assert found[what].state == "NOT READY" and "To do: " in found[what].detail
    assert found["limits"].state == found["strategy"].state == "look"
