"""The Alpaca adapter reaches a paper account only, and keeps keys and numbers in."""

import json
import logging
import pickle
import traceback
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from alpaca_fake import (
    ACCOUNT_ID,
    ACCOUNT_NUMBER,
    KEY_ID,
    PRIVATE,
    SECRET,
    FakeAlpaca,
    Paper,
    buy,
)
from exec_fixtures import (
    ALIAS,
    EXIT_PLAN,
    LIMITS,
    NOW,
    Clock,
    admin,
    contract,
    environment,
    leg,
    order,
    place,
    result_file,
)

import quantflux_exec
from quantflux_exec import alpaca_http
from quantflux_exec.alpaca import AlpacaPaperBroker
from quantflux_exec.alpaca_http import (
    DATA_HOST,
    KEY_ID_VAR,
    PAPER_HOST,
    SECRET_VAR,
    Credentials,
    Line,
)
from quantflux_exec.alpaca_shapes import SHAPES, check_recording
from quantflux_exec.broker import BrokerError
from quantflux_exec.server import (
    ALPACA_PAPER,
    BROKER_VAR,
    PRICE_FREE_CHECKS,
    gateway_from_environment,
)


@pytest.fixture
def account(tmp_path, monkeypatch) -> tuple[FakeAlpaca, str]:
    """The owner's environment for the paper account, at an hour the test sets."""
    environment(tmp_path, monkeypatch)
    clock = Clock()

    class Now(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            return clock().astimezone(tz)

    for module in ("admin", "alpaca", "server"):
        monkeypatch.setattr(f"quantflux_exec.{module}.datetime", Now)
    reading = {"state": "calm", "as_of": (NOW - timedelta(hours=1)).isoformat()}
    regime = result_file(tmp_path / "lake", "get_regime", reading)
    fake = FakeAlpaca(clock)
    fake.trade_age = 5
    monkeypatch.setattr(alpaca_http, "_open_wire", lambda: fake)
    monkeypatch.setattr(alpaca_http, "_pause", lambda seconds: None)
    monkeypatch.setattr("quantflux_exec.server._lock_folder", lambda: tmp_path)
    monkeypatch.setenv(BROKER_VAR, ALPACA_PAPER)
    monkeypatch.setenv(KEY_ID_VAR, KEY_ID)
    monkeypatch.setenv(SECRET_VAR, SECRET)
    return fake, regime


def unlock(gateway) -> None:
    for lock in gateway.lock:
        lock.close()


# Hosts ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.alpaca.markets/v2/orders",
        "http://paper-api.alpaca.markets/v2/orders",
        "https://paper-api.alpaca.markets:8443/v2/orders",
        "https://paper-api.alpaca.markets.example.com/v2/orders",
        "https://paper-api.alpaca.markets@api.alpaca.markets/v2/orders",
        "https://data.alpaca.markets/v2/orders",
    ],
)
def test_the_trading_line_reaches_the_paper_host_only(paper, url) -> None:
    line = Line(PAPER_HOST, {"GET", "POST", "DELETE"}, Credentials(KEY_ID, SECRET))
    before = len(paper.fake.requests)
    with pytest.raises(BrokerError, match="reaches paper-api.alpaca.markets only"):
        line.send("POST", url, body={})
    assert len(paper.fake.requests) == before


def test_a_forged_host_header_is_refused(paper) -> None:
    line = Line(PAPER_HOST, {"GET"}, Credentials(KEY_ID, SECRET))
    line._client.headers["host"] = "api.alpaca.markets"
    with pytest.raises(BrokerError, match="reaches"):
        line.send("GET", "/v2/account")


def test_the_price_line_cannot_trade(paper) -> None:
    line = Line(DATA_HOST, {"GET"}, Credentials(KEY_ID, SECRET))
    for method in ("POST", "DELETE", "PATCH", "PUT"):
        with pytest.raises(BrokerError, match="not allowed"):
            line.send(method, "/v2/orders")


def test_the_environment_cannot_move_the_adapter(tmp_path, monkeypatch) -> None:
    for name in (
        "APCA_API_BASE_URL",
        "ALPACA_API_BASE_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.setenv(name, "https://api.alpaca.markets")
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "false")
    netrc = tmp_path / "netrc"
    netrc.write_text(f"machine {PAPER_HOST} login AK password other\n")
    monkeypatch.setenv("NETRC", str(netrc))
    paper = Paper(tmp_path, monkeypatch)
    place(paper.gateway, paper.regime, buy())
    assert {r.url.host for r in paper.fake.requests} == {PAPER_HOST, DATA_HOST}
    for request in paper.fake.requests:
        assert "authorization" not in request.headers
        assert request.headers["apca-api-key-id"] == KEY_ID
    line = paper.broker._trading._client
    assert line._mounts == {}  # no proxy was picked up


def test_a_redirect_is_not_followed(paper) -> None:
    before = len(paper.fake.requests)
    paper.fake.fail(
        "GET", "/v2/positions", 307, location="https://api.alpaca.markets/v2/positions"
    )
    with pytest.raises(BrokerError, match="HTTP 307"):
        paper.gateway.portfolio()
    assert {r.url.host for r in paper.fake.requests[before:]} == {PAPER_HOST}


def test_the_live_host_is_named_nowhere() -> None:
    package = Path(quantflux_exec.__file__).parent
    for path in package.glob("*.py"):
        text = path.read_text().replace(PAPER_HOST, "")
        assert "api.alpaca.markets" not in text, path.name


# Keys and account numbers -----------------------------------------------------------


@pytest.mark.parametrize(
    ("key_id", "secret"),
    [
        ("AKLIVEKEY0000000000", SECRET),
        ("", SECRET),
        ("PK\r\nHost: api", SECRET),
        (KEY_ID, "short"),
        (KEY_ID, "a secret with spaces in it"),
    ],
)
def test_keys_that_are_not_paper_keys_are_refused(key_id, secret) -> None:
    with pytest.raises(ValueError) as caught:
        Credentials(key_id, secret)
    assert "LIVEKEY" not in str(caught.value)
    assert secret not in str(caught.value)


def test_keys_do_not_print_or_pickle(paper) -> None:
    keys = Credentials(KEY_ID, SECRET)
    assert repr(keys) == str(keys) == "Credentials(hidden)"
    with pytest.raises(TypeError):
        pickle.dumps(keys)
    assert not any(secret in repr(vars(paper.broker)) for secret in (KEY_ID, SECRET))


@pytest.mark.parametrize("how", [httpx.ReadTimeout, 500, 403, 422, b"[1", b"[]"])
def test_no_error_carries_a_key_or_an_account(paper, caplog, how) -> None:
    caplog.set_level(logging.DEBUG)
    for method, path in (
        ("GET", "/v2/account"),
        ("GET", "/v2/positions"),
        ("POST", "/v2/orders"),
        ("GET", "/v2/orders"),
    ):
        paper.fake.faults.clear()
        paper.fake.fail(method, path, how, times=99)
        try:
            text = place(paper.gateway, paper.regime, buy()).model_dump_json()
        except BrokerError as exc:
            text = "".join(traceback.format_exception(exc))
            while exc is not None:  # nothing hides behind a suppressed context
                assert isinstance(exc, BrokerError)
                exc = exc.__context__
        assert not any(secret in text for secret in PRIVATE)
    assert not any(secret in caplog.text for secret in PRIVATE)
    for path in paper.root.rglob("*.json"):
        assert not any(secret in path.read_text() for secret in PRIVATE)


def test_an_unexpected_failure_names_only_its_type(paper, monkeypatch) -> None:
    def broken(*_args):
        raise KeyError(ACCOUNT_NUMBER)

    monkeypatch.setattr("quantflux_exec.alpaca._record", broken)
    paper.fake.add()
    with pytest.raises(BrokerError, match="order_history: KeyError") as caught:
        paper.broker.order_history()
    assert caught.value.__context__ is None


def test_an_account_number_in_the_models_text_becomes_our_alias(paper) -> None:
    text = f"Account {ACCOUNT_NUMBER} with ID {ACCOUNT_ID}"
    proposal = paper.gateway.propose(buy(), text, [paper.regime], EXIT_PLAN)
    report = paper.gateway.check(proposal)
    shown = paper.gateway.confirmation_text(report)
    assert f"Account {ALIAS} with ID {ALIAS}" in shown


# The owner's side ---------------------------------------------------------------------


def test_the_environment_opens_the_paper_account(
    account, monkeypatch, tmp_path
) -> None:
    fake, regime = account
    gateway = gateway_from_environment()
    assert isinstance(gateway.brokers["alpaca"], AlpacaPaperBroker)
    assert place(gateway, regime, buy()).placed
    with pytest.raises(ValueError, match="already runs"):
        gateway_from_environment()
    # Another lake and another alias are still the same account.
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path / "other"))
    limits = LIMITS.model_copy(update={"accounts": {"alpaca": "another-name"}})
    (tmp_path / "risk.yaml").write_text(limits.model_dump_json())
    with pytest.raises(ValueError, match="already runs"):
        gateway_from_environment()
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path / "lake"))
    (tmp_path / "risk.yaml").write_text(LIMITS.model_dump_json())
    for lock in tmp_path.glob("*.lock"):
        assert not any(secret in lock.name for secret in PRIVATE)
    unlock(gateway)
    again = gateway_from_environment()
    assert len(list(again.ledger.events("order"))) == 1
    unlock(again)


@pytest.mark.parametrize("name", [KEY_ID_VAR, SECRET_VAR])
def test_missing_keys_are_named_and_never_shown(account, monkeypatch, name) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(ValueError, match=f"Set {name}"):
        gateway_from_environment()
    assert account[0].requests == []


def test_live_mode_and_unknown_brokers_never_reach_alpaca(
    account, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv(BROKER_VAR, "alpaca-live")
    with pytest.raises(ValueError, match="simulator or alpaca-paper"):
        gateway_from_environment()
    monkeypatch.setenv(BROKER_VAR, ALPACA_PAPER)
    for changes in (
        {"mode": "live"},
        {"accounts": {"robinhood": ALIAS}},
        {"accounts": {"alpaca": ALIAS, "robinhood": "other"}},
    ):
        limits = LIMITS.model_copy(update=changes)
        (tmp_path / "risk.yaml").write_text(limits.model_dump_json())
        with pytest.raises(ValueError, match="paper account only"):
            gateway_from_environment()
    assert account[0].requests == []


def test_the_owner_reconciles_the_paper_account(account, monkeypatch, capsys) -> None:
    fake, regime = account
    gateway = gateway_from_environment()
    place(gateway, regime, buy())
    assert admin(monkeypatch, "reconcile") == 0
    assert f"of paper account {ALIAS}" in capsys.readouterr().out
    fake.add(limit_price="50")
    assert admin(monkeypatch, "reconcile") == 1
    waiting = capsys.readouterr().out.rpartition(": ")[2].strip()
    arguments = ("acknowledge-reconciliation", "--id", waiting, "--reason", "by hand")
    assert admin(monkeypatch, *arguments) == 0
    assert admin(monkeypatch, "reconcile") == 0
    assert admin(monkeypatch, "reconcile", "--run", "x") == 1
    fake.fail("GET", "/v2/orders", 500, times=9)
    capsys.readouterr()
    assert admin(monkeypatch, "reconcile") == 1
    assert not any(secret in capsys.readouterr().err for secret in PRIVATE)
    unlock(gateway)


def test_the_owner_accepts_a_position_from_the_shell(
    account, monkeypatch, capsys
) -> None:
    fake, regime = account
    gateway = gateway_from_environment()
    place(gateway, regime, buy())
    fake.moved["ACME"] = Decimal(30)
    gateway.portfolio()
    assert gateway.unexplained
    command = ("accept-position", "--symbol", "ACME", "--quantity")
    for quantity, reason in (("10", "seen"), ("forty", "seen"), ("40", " ")):
        assert admin(monkeypatch, *command, quantity, "--reason", reason) == 1
    assert admin(monkeypatch, *command, "40", "--reason", "a split") == 0
    assert "Accepted 40 ACME" in capsys.readouterr().out
    gateway.portfolio()
    assert gateway.unexplained == {}
    unlock(gateway)
    again = gateway_from_environment()
    assert again.portfolio().positions[0].quantity == 40
    assert again.unexplained == {}
    unlock(again)
    monkeypatch.delenv(BROKER_VAR)
    assert admin(monkeypatch, *command, "40", "--reason", "x") == 1


def test_the_owner_accepts_a_short_from_the_shell(account, monkeypatch, capsys) -> None:
    fake, regime = account
    gateway = gateway_from_environment()
    place(gateway, regime, order(leg("sell"), attached_stop="105"))
    fake.moved["ACME"] = Decimal(4)
    unlock(gateway)
    command = ("accept-position", "--symbol", "ACME", "--reason", "x", "--quantity")
    assert admin(monkeypatch, *command, "6") == 1
    assert admin(monkeypatch, *command, "-6") == 0
    assert "Accepted -6 ACME" in capsys.readouterr().out


def test_starting_finishes_an_entry_an_earlier_run_left(account, capsys) -> None:
    fake, regime = account
    fake.part = "4"
    gateway = gateway_from_environment()
    gateway.brokers["alpaca"]._watch = lambda result: result
    gateway.finish_entries = lambda: ""
    place(gateway, regime, buy(attached_stop="95"))
    unlock(gateway)
    unlock(gateway_from_environment())
    assert "A stop for the 4 that filled was sent" in capsys.readouterr().err
    assert fake.orders[-1]["type"] == "stop"


def test_reconciling_recovers_an_order_the_gateway_lost(
    account, monkeypatch, capsys
) -> None:
    fake, regime = account
    # Two minutes after midnight in New York: the order was sent the day before.
    midnight = datetime(2026, 3, 5, 5, tzinfo=UTC)
    fake.clock.now = midnight - timedelta(minutes=3)
    gateway = gateway_from_environment()
    fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    fake.fail("GET", "/v2/orders:by_client_order_id", 404, times=5)
    with pytest.raises(BrokerError, match="not sent again"):
        place(gateway, regime, buy())
    fake.faults.clear()
    fake.clock.now = midnight + timedelta(minutes=2)
    assert admin(monkeypatch, "reconcile") == 0, capsys.readouterr().out
    statuses = [e["payload"]["status"] for e in gateway.ledger.events("order")]
    assert statuses == ["error", "filled"]
    assert len(fake.sent("POST")) == 1
    unlock(gateway)


# Shapes ---------------------------------------------------------------------------


def test_a_recording_is_checked_against_the_same_shapes(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    symbol = paper.fake.list_option(contract(100), "4.9", "5.1", "0.5")
    asked = httpx.QueryParams({"symbols": symbol, "feed": "opra"})
    bodies = {
        "/v2/options/contracts": json.loads(paper.fake._contract(symbol).content),
        "/v1beta1/options/snapshots": json.loads(paper.fake._snapshots(asked).content),
        "/v2/account": paper.fake._account(),
        "/v2/positions": paper.fake._positions(),
        "/v2/orders": [paper.fake.nested(paper.fake.orders[0])],
        "/v2/account/activities": paper.fake.fills,
        "/v2/assets": json.loads(paper.fake._asset("ACME").content),
        "/v2/calendar": paper.fake._calendar()[:1],
        "/v2/clock": {"timestamp": "2026-03-04T10:00:00-05:00", "is_open": True},
        "/v2/stocks/trades/latest": {
            "trades": {"ACME": {"p": 99.5, "t": "2026-03-04T15:00:00.123456789Z"}}
        },
    }
    assert bodies.keys() == SHAPES.keys()
    for endpoint, body in bodies.items():
        assert check_recording(endpoint, json.dumps(body).encode()) == 1
    bodies["/v2/account"][ACCOUNT_NUMBER] = bodies["/v2/account"].pop("equity")
    with pytest.raises(BrokerError, match="equity") as caught:
        check_recording("/v2/account", json.dumps(bodies["/v2/account"]).encode())
    assert ACCOUNT_NUMBER not in str(caught.value)


def test_every_check_that_shows_a_price_is_withheld(paper) -> None:
    """The list names the checks that may speak, so a new check starts out silent."""
    report = paper.gateway.check(
        paper.gateway.propose(buy(), "thesis", [paper.regime], "plan")
    )
    names = {check.name for check in report.checks}
    assert names > PRICE_FREE_CHECKS
    assert names - PRICE_FREE_CHECKS == {
        "options_size",
        "option_quotes",
        "stop_move",
        "shorts",
        "margin",
        "crypto",
        "order_type",
        "position_size",
        "daily_loss",
        "drawdown",
    }
