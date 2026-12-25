"""A local stand-in for Alpaca's paper host and price host, and a gateway on it.

Its answers follow the shapes in Alpaca's API reference (docs/alpaca-paper.md),
with invented accounts, stocks and prices. It opens no socket: it replaces the
adapter's wire, below the check on the host. How it behaves (a stop asleep until
its entry has filled, shares reserved by a resting sale, a cancel that is only a
request) is what Alpaca documents. Only a real paper account can prove it.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
from exec_fixtures import (
    ALIAS,
    LIMITS,
    NOW,
    STRATEGY,
    Clock,
    leg,
    order,
    result_file,
)

from quantflux_exec import alpaca_http
from quantflux_exec.alpaca import AlpacaPaperBroker, account_scope
from quantflux_exec.alpaca_http import Credentials
from quantflux_exec.history import recorded_adjustments
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import EXCHANGE_TIME
from quantflux_exec.server import Gateway

ACCOUNT_NUMBER = "PA0SYNTHETIC1"
ACCOUNT_ID = "11111111-2222-4333-8444-555555555555"
KEY_ID = "PKSYNTHETIC00000TEST"
SECRET = "synthetic-secret-0000-never-real"
PRIVATE = (ACCOUNT_NUMBER, ACCOUNT_ID, KEY_ID, SECRET)
LIVE_STATES = {"new", "partially_filled", "accepted", "pending_new", "held"}


def stamp(at: datetime) -> str:
    """Nanoseconds and a Z, as Alpaca writes a time."""
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


class FakeAlpaca(httpx.BaseTransport):
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.requests: list[httpx.Request] = []
        self.faults: list[dict] = []
        self.orders: list[dict] = []
        self.fills: list[dict] = []
        self.actions: list[dict] = []
        # Shares moved by anything but a fill, by symbol.
        self.moved: dict[str, Decimal] = {}
        self.cash = Decimal(100_000)
        self.prices = {"ACME": Decimal(100)}
        self.is_open = True
        self.fills_at_once = True
        # How much of a new buy fills at once when only a part of it does.
        self.part: str | None = None
        self.on_cancel = "cancel"
        self.account_changes: dict = {}
        self.position_changes: dict = {}
        self.asset_changes: dict = {}
        self.trade_changes: dict = {}
        self.trade_age = 60
        self._ids = 0

    # Faults ---------------------------------------------------------------

    def fail(self, method: str, path: str, how, *, after=False, times=1, **headers):
        """Lose or refuse the next calls; `after` lets the call take effect first."""
        fault = {"method": method, "path": path, "how": how, "after": after}
        self.faults.append(fault | {"times": times, "headers": headers})

    def _fault(self, method: str, path: str) -> dict | None:
        for fault in self.faults:
            fits = method == fault["method"] and path.startswith(fault["path"])
            if fits and fault["times"] > 0:
                fault["times"] -= 1
                return fault
        return None

    def sent(self, method: str, path: str = "") -> list[httpx.Request]:
        return [
            item
            for item in self.requests
            if item.method == method and item.url.path.startswith(path)
        ]

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        fault = self._fault(request.method, request.url.path)
        if fault is None:
            return self._answer(request)
        if fault["after"]:
            self._answer(request)
        if isinstance(fault["how"], int):
            text = {"message": f"account {ACCOUNT_NUMBER} says no", "code": 1}
            headers = {k.replace("_", "-"): v for k, v in fault["headers"].items()}
            return httpx.Response(fault["how"], json=text, headers=headers)
        if isinstance(fault["how"], bytes):
            return httpx.Response(200, content=fault["how"])
        raise fault["how"](f"lost, key {SECRET}", request=request)

    # Endpoints ---------------------------------------------------------------

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if request.url.host == alpaca_http.DATA_HOST:
            assert (method, path) == ("GET", "/v2/stocks/trades/latest")
            return httpx.Response(200, json=self._trades(request.url.params))
        assert request.url.host == alpaca_http.PAPER_HOST
        if path.startswith("/v2/orders"):
            return self._order_call(request)
        assert method == "GET"
        if path.startswith("/v2/assets/"):
            return self._asset(path.rpartition("/")[2])
        answers: dict[str, Callable] = {
            "/v2/account": self._account,
            "/v2/positions": self._positions,
            "/v2/calendar": self._calendar,
            "/v2/account/activities": lambda: self._activity(request.url.params),
            "/v2/clock": lambda: {
                "timestamp": stamp(self.clock.now),
                "is_open": self.is_open,
                "next_open": stamp(self.clock.now),
                "next_close": stamp(self.clock.now),
            },
        }
        return httpx.Response(200, json=answers[path]())

    def _held(self, symbol: str) -> Decimal:
        return sum(
            Decimal(f["qty"]) * (1 if f["side"] == "buy" else -1)
            for f in self.fills
            if f["symbol"] == symbol
        ) + self.moved.get(symbol, Decimal(0))

    def _reserved(self, symbol: str) -> Decimal:
        return sum(
            Decimal(o["qty"]) - Decimal(o["filled_qty"])
            for o in self.orders
            if o["symbol"] == symbol
            and o["side"] == "sell"
            and o["status"] in LIVE_STATES - {"held"} | {"pending_cancel"}
        )

    def _account(self) -> dict:
        value = sum(self._held(name) * price for name, price in self.prices.items())
        today = self.clock.now.astimezone(EXCHANGE_TIME).date().isoformat()
        yesterday = max(d["date"] for d in self._calendar() if d["date"] < today)
        return {
            "id": ACCOUNT_ID,
            "account_number": ACCOUNT_NUMBER,
            "status": "ACTIVE",
            "currency": "USD",
            "equity": str(self.cash + value),
            "cash": str(self.cash),
            "last_equity": "100000",
            "balance_asof": yesterday,
            "maintenance_margin": "0",
            "non_marginable_buying_power": str(self.cash),
            "buying_power": str(self.cash * 2),
            "account_blocked": False,
            "trading_blocked": False,
            "trade_suspended_by_user": False,
        } | self.account_changes

    def _calendar(self) -> list[dict]:
        today = self.clock.now.astimezone(EXCHANGE_TIME).date()
        days = [today - timedelta(days=back) for back in range(14, -1, -1)]
        return [{"date": day.isoformat()} for day in days if day.weekday() < 5]

    def _positions(self) -> list[dict]:
        found = []
        for symbol, price in self.prices.items():
            held = self._held(symbol)
            if held:
                item = {
                    "asset_id": str(UUID(int=7)),
                    "asset_class": "us_equity",
                    "symbol": symbol,
                    "side": "long",
                    "qty": str(held),
                    "qty_available": str(held - self._reserved(symbol)),
                    "cost_basis": str(held * 100),
                    "current_price": str(price),
                }
                found.append(item | self.position_changes)
        return found

    def _activity(self, params: httpx.QueryParams) -> list[dict]:
        size, after = int(params["page_size"]), params.get("page_token")
        asked = params["activity_types"].split(",")
        found = sorted(self.fills + self.actions, key=lambda item: item["id"])
        found = [item for item in found if item["activity_type"] in asked]
        ids = [item["id"] for item in found]
        start = ids.index(after) + 1 if after else 0
        return found[start : start + size]

    def post(self, kind: str, sub: str, *entries: tuple[str, str], **changes) -> None:
        """Post a corporate action as Alpaca's examples show it, one item an entry."""
        day = self.clock.now.astimezone(EXCHANGE_TIME).date().isoformat()
        for symbol, quantity in entries:
            self._ids += 1
            item = {
                "activity_type": kind,
                "activity_sub_type": sub,
                "id": self._activity_id(),
                "status": "executed",
                "symbol": symbol,
                "qty": quantity,
                "date": day,
                "net_amount": "0",
            }
            self.actions.append(item | changes)
            before = self.moved.get(symbol, Decimal(0))
            self.moved[symbol] = before + Decimal(quantity)

    def _activity_id(self) -> str:
        """New York time first, as in the reference's example of a fill."""
        at = self.clock.now.astimezone(EXCHANGE_TIME)
        return f"{at:%Y%m%d%H%M%S}000::{UUID(int=self._ids)}"

    def _asset(self, symbol: str) -> httpx.Response:
        if symbol not in self.prices:
            return httpx.Response(404, json={"message": "asset not found", "code": 1})
        item = {
            "id": str(UUID(int=7)),
            "class": "us_equity",
            "symbol": symbol,
            "status": "active",
            "tradable": True,
            "fractionable": True,
            "shortable": True,
            "borrow_status": "easy_to_borrow",
            "name": "Synthetic Company Inc. Common Stock",
        }
        return httpx.Response(200, json=item | self.asset_changes)

    def _trades(self, params: httpx.QueryParams) -> dict:
        assert params["feed"] == "iex"
        at = stamp(self.clock.now - timedelta(seconds=self.trade_age))
        return {
            "trades": {
                name: {"p": float(self.prices[name]), "t": at, "s": 1}
                | self.trade_changes
                for name in params["symbols"].split(",")
                if name in self.prices
            }
        }

    # Orders ------------------------------------------------------------------

    def _order_call(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if request.method == "POST":
            return self._post(json.loads(request.content))
        if path == "/v2/orders:by_client_order_id":
            wanted = params["client_order_id"]
            found = [o for o in self.orders if o["client_order_id"] == wanted]
        elif path == "/v2/orders":
            top = [self.nested(o) for o in self.orders if not o["parent"]]
            ids = [o["id"] for o in top]
            after = params.get("after_order_id")
            start = ids.index(after) + 1 if after else 0
            return httpx.Response(200, json=top[start : start + int(params["limit"])])
        else:
            found = [o for o in self.orders if o["id"] == path.rpartition("/")[2]]
        if not found:
            return httpx.Response(404, json={"message": "order not found", "code": 1})
        if request.method == "DELETE":
            return self._delete(found[0])
        return httpx.Response(200, json=self.nested(found[0]))

    def nested(self, item: dict) -> dict:
        legs = [o for o in self.orders if o["parent"] == item["id"]]
        return item | {"legs": [leg | {"legs": None} for leg in legs] or None}

    def add(self, **fields) -> dict:
        """An order as Alpaca shows it. Tests also use it for orders placed by hand."""
        self._ids += 1
        now = stamp(self.clock.now)
        item = {
            "id": str(UUID(int=self._ids)),
            "client_order_id": f"by-hand-{ACCOUNT_NUMBER}-{self._ids}",
            "asset_class": "us_equity",
            "symbol": "ACME",
            "side": "buy",
            "qty": "10",
            "notional": None,
            "filled_qty": "0",
            "type": "limit",
            "limit_price": None,
            "stop_price": None,
            "status": "new",
            "submitted_at": now,
            "replaces": None,
            "parent": None,
        } | fields
        self.orders.append(item)
        return item

    def _refuse(self, status: int, message: str) -> httpx.Response:
        body = {"code": 40310000, "message": message, "account": ACCOUNT_NUMBER}
        return httpx.Response(status, json=body)

    def _post(self, body: dict) -> httpx.Response:
        if any(
            o["client_order_id"] == body["client_order_id"]
            and o["status"] in LIVE_STATES
            for o in self.orders
        ):
            return self._refuse(422, "client_order_id must be unique")
        symbol, sells = body["symbol"], body["side"] == "sell"
        free = self._held(symbol) - self._reserved(symbol)
        if sells and Decimal(body["qty"]) > free:
            return self._refuse(403, "insufficient qty available for order")
        if self._crosses(body):
            return self._refuse(403, "potential wash trade detected")
        fields = {
            key: body[key]
            for key in ("client_order_id", "symbol", "side", "qty", "type")
        }
        prices = {key: body.get(key) for key in ("limit_price", "stop_price")}
        group = {}
        if body.get("order_class") == "oto":
            group = {"group_id": str(UUID(int=900 + self._ids))}
        entry = self.add(
            status="pending_new",
            **fields,
            **prices,
            **group | ({"group_role": "entry"} if group else {}),
        )
        if group:
            self.add(
                status="held",
                symbol=symbol,
                side="sell",
                qty=body["qty"],
                type="stop",
                stop_price=body["stop_loss"]["stop_price"],
                parent=entry["id"],
                group_role="stop_loss",
                **group,
            )
        answer = json.loads(json.dumps(self.nested(entry)))
        entry["status"] = "new" if self.is_open else "accepted"
        if self.part is not None and not sells:
            self.fill(entry, self.part)
        elif self.fills_at_once and self.is_open and self._marketable(entry):
            self.fill(entry)
        return httpx.Response(200, json=answer)

    def _crosses(self, body: dict) -> bool:
        """Alpaca's wash-trade table, which an order of a group is exempt from."""
        resting = [
            o
            for o in self.orders
            if o["symbol"] == body["symbol"]
            and o["side"] != body["side"]
            and o["status"] in LIVE_STATES
        ]
        if body["side"] == "buy":
            guarded = any(o["stop_price"] for o in resting)
            return guarded and body.get("order_class") != "oto"
        return any(
            body["type"] in ("market", "stop")
            or Decimal(o["limit_price"]) >= Decimal(body["limit_price"])
            for o in resting
        )

    def _marketable(self, item: dict) -> bool:
        price = self.prices[item["symbol"]]
        if item["type"] == "market":
            return True
        if item["type"] != "limit":
            return False
        limit = Decimal(item["limit_price"])
        return limit >= price if item["side"] == "buy" else limit <= price

    def fill(self, item: dict, quantity: str | None = None, price: str | None = None):
        """Fill an order in part or in full. A full entry wakes its stop."""
        left = Decimal(item["qty"]) - Decimal(item["filled_qty"])
        size = left if quantity is None else Decimal(quantity)
        paid = self.prices[item["symbol"]] if price is None else Decimal(price)
        self._ids += 1
        self.fills.append(
            {
                "activity_type": "FILL",
                "id": self._activity_id(),
                "order_id": item["id"],
                "symbol": item["symbol"],
                "side": item["side"],
                "qty": str(size),
                "price": str(paid),
                "transaction_time": stamp(self.clock.now),
                "type": "fill" if size == left else "partial_fill",
            }
        )
        self.cash -= size * paid * (1 if item["side"] == "buy" else -1)
        item["filled_qty"] = str(Decimal(item["filled_qty"]) + size)
        item["status"] = "filled" if size == left else "partially_filled"
        if size == left:
            for other in self.orders:
                if other["parent"] == item["id"] and other["status"] == "held":
                    other["status"] = "new"

    def _delete(self, item: dict) -> httpx.Response:
        if item["status"] in {"filled", "canceled", "expired", "rejected", "replaced"}:
            return self._refuse(422, "order is not cancelable")
        if self.on_cancel == "fill":
            self.fill(item)
        elif self.on_cancel == "wait":
            item["status"] = "pending_cancel"
        else:
            self.end(item, "canceled")
        return httpx.Response(204)

    def end(self, item: dict, status: str) -> None:
        """End an order. Alpaca ends the rest of its group with it."""
        item["status"] = status
        for other in self.orders:
            related = other["parent"] == item["id"] or (
                item.get("group_id") and other.get("group_id") == item["group_id"]
            )
            if related and other["status"] in LIVE_STATES:
                other["status"] = "canceled"


class Paper:
    """A gateway on the fake account, over a ledger that a restart keeps."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root = root
        self.clock = Clock()
        self.fake = FakeAlpaca(self.clock)
        self.waits: list[float] = []
        self.unwatched = False
        monkeypatch.setattr(alpaca_http, "_open_wire", lambda: self.fake)
        monkeypatch.setattr(alpaca_http, "_pause", self.waits.append)
        at = (NOW - timedelta(hours=1)).isoformat()
        self.regime = result_file(root, "get_regime", {"state": "calm", "as_of": at})
        self.restart()

    def restart(self) -> Gateway:
        broker = AlpacaPaperBroker(
            Credentials(KEY_ID, SECRET), ALIAS, self.clock, self.reviews
        )
        self.broker = broker
        if self.unwatched:
            broker._watch = lambda result: result
        self.ledger = Ledger(
            self.root, broker.account_aliases(), namespace=account_scope(ALIAS)
        )
        self.gateway = Gateway(
            limits=LIMITS,
            limits_sha256="0" * 64,
            strategies={STRATEGY.id: STRATEGY},
            brokers={"alpaca": broker},
            ledger=self.ledger,
            results_dir=self.root / "results",
            clock=self.clock,
        )
        return self.gateway

    def reviews(self) -> list:
        ledger = Ledger(self.root, namespace=account_scope(ALIAS))
        return [c for c in recorded_adjustments(ledger) if c.kind == "review"]

    def leave_entries_open(self) -> None:
        """As if the gateway stopped right after it sent and recorded an entry."""
        self.unwatched = True
        self.broker._watch = lambda result: result
        self.gateway.finish_entries = lambda: ""

    def outcomes(self) -> list[str]:
        return [event["payload"]["status"] for event in self.ledger.events("order")]


def buy(quantity="10", **fields):
    return order(quantity=Decimal(quantity), **fields)


def sell(quantity="10", purpose="exit", **fields):
    return order(leg("sell"), quantity=Decimal(quantity), purpose=purpose, **fields)


def flatten(quantity="10"):
    return sell(quantity, purpose="flatten", order_type="market")
