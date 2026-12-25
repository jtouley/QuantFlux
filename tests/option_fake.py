"""The options side of the local stand-in for Alpaca: contracts, quotes, several legs,
expiry and assignment, as docs/alpaca-paper.md says that Alpaca documents them."""

import json
from datetime import timedelta
from decimal import Decimal

import httpx

from quantflux_exec.models import EXCHANGE_TIME, OptionContract
from quantflux_exec.options import occ, read_occ


class OptionsDesk:
    """What `FakeAlpaca` adds for options. It uses that class's orders and fills."""

    def __init__(self) -> None:
        # Bid, ask and delta by the exchanges' symbol.
        self.chain: dict[str, tuple[str, str, str]] = {}
        self.contract_changes: dict = {}
        self.snapshot_changes: dict = {}
        self.level = 3
        # Whether the account pays for the real quotes.
        self.real_quotes = True
        self.feeds: list[str] = []
        # On paper, entries about options show the next day.
        self.held_back: list[dict] = []

    def list_option(
        self, option: OptionContract, bid: str, ask: str, delta: str, name="ACME"
    ) -> str:
        symbol = occ(name, option)
        self.chain[symbol] = bid, ask, delta
        self.prices[symbol] = (Decimal(bid) + Decimal(ask)) / 2
        return symbol

    def _contract(self, symbol: str) -> httpx.Response:
        found = read_occ(symbol)
        if symbol not in self.chain or found is None:
            return httpx.Response(404, json={"message": "not found"})
        name, option = found
        item = {
            "id": "00000000-0000-0000-0000-000000000077",
            "symbol": symbol,
            "status": "active",
            "tradable": True,
            "root_symbol": name,
            "underlying_symbol": name,
            "expiration_date": option.expiry.isoformat(),
            "type": option.right,
            "size": "100",
            "multiplier": "100",
        }
        return httpx.Response(200, json=item | self.contract_changes)

    def _snapshots(self, params: httpx.QueryParams) -> httpx.Response:
        self.feeds.append(params["feed"])
        if params["feed"] == "opra" and not self.real_quotes:
            return httpx.Response(403, json={"message": "subscription does not permit"})
        at = (self.clock.now - timedelta(seconds=self.trade_age)).isoformat()
        shown = {}
        for symbol in params["symbols"].split(","):
            if symbol in self.chain:
                bid, ask, delta = self.chain[symbol]
                seen = {"bp": float(bid), "ap": float(ask), "t": at}
                greeks = {"delta": float(delta), "gamma": 0.1}
                shown[symbol] = {"latestQuote": seen, "greeks": greeks}
                shown[symbol] |= self.snapshot_changes
        return httpx.Response(200, json={"snapshots": shown, "next_page_token": None})

    def _option_refusal(self, legs: list[dict], quantity: Decimal) -> str | None:
        """Alpaca's own rules: levels, cover, and never past flat."""
        opens = legs[0]["position_intent"].endswith("open")
        needed = 3 if len(legs) > 1 else 2 if legs[0]["side"] == "buy" else 1
        if opens and self.level < needed:
            return "account not eligible to trade this options level"
        if opens and needed == 1 and not self._covered(legs[0]["symbol"], quantity):
            return "account not eligible to trade uncovered option contracts"
        if not opens and any(self._passes_flat(leg, quantity) for leg in legs):
            return "insufficient qty available for order"
        return None

    def _covered(self, symbol: str, quantity: Decimal) -> bool:
        name, option = read_occ(symbol)
        return option.right == "put" or self._held(name) >= 100 * quantity

    def _passes_flat(self, leg: dict, quantity: Decimal) -> bool:
        held = self._held(leg["symbol"])
        wanted = quantity * Decimal(leg.get("ratio_qty", "1"))
        sign = 1 if leg["side"] == "buy" else -1
        return held * sign >= 0 or abs(held) < wanted

    def _post_options(self, body: dict) -> httpx.Response:
        legs = body.get("legs") or [body]
        quantity = Decimal(body["qty"])
        assert body["time_in_force"] == "day"
        why = self._option_refusal(legs, quantity)
        if why is not None:
            return self._refuse(403, why)
        prices = {key: body.get(key) for key in ("limit_price", "stop_price")}
        common = {"client_order_id": body["client_order_id"], "type": body["type"]}
        if len(legs) == 1:
            one = {key: legs[0][key] for key in ("symbol", "side")}
            entry = self.add(
                asset_class="us_option", qty=body["qty"], **common, **prices, **one
            )
        else:
            whole = {"asset_class": "", "symbol": "", "side": ""}
            entry = self.add(
                order_class="mleg", qty=body["qty"], **whole, **common, **prices
            )
            for leg in legs:
                self.add(
                    asset_class="us_option",
                    order_class="mleg",
                    symbol=leg["symbol"],
                    side=leg["side"],
                    qty=str(quantity * Decimal(leg["ratio_qty"])),
                    ratio_qty=leg["ratio_qty"],
                    type="",
                    parent=entry["id"],
                )
        answer = json.loads(json.dumps(self.nested(entry)))
        if self.fills_at_once and self.is_open:
            self.fill_options(entry)
        return httpx.Response(200, json=answer)

    def fill_options(self, entry: dict, units: str | None = None) -> None:
        """Fill whole units of an order, every leg of each at the middle."""
        size = Decimal(units or entry["qty"])
        parts = [o for o in self.orders if o["parent"] == entry["id"]] or [entry]
        for part in parts:
            ratio = Decimal(part.get("ratio_qty", "1"))
            self.fill(part, str(size * ratio))
        if parts != [entry]:
            entry["filled_qty"] = str(Decimal(entry["filled_qty"]) + size)
            whole = entry["filled_qty"] == entry["qty"]
            entry["status"] = "filled" if whole else "partially_filled"

    def option_event(self, kind: str, symbol: str, contracts: str, late=False) -> None:
        """An option expires, or is exercised or assigned. Positions change at once."""
        name, option = read_occ(symbol)
        held = self._held(symbol)
        gone = Decimal(contracts) * (-1 if held > 0 else 1)
        day = self.clock.now.astimezone(EXCHANGE_TIME).date().isoformat()
        self._ids += 1
        common = {"id": self._activity_id(), "date": day, "status": "executed"}
        entries = [
            common
            | {
                "activity_type": kind,
                "symbol": symbol,
                "qty": str(gone),
                "net_amount": "0",
            }
        ]
        moves = {symbol: gone}
        if kind != "OPEXP":
            sign = 1 if (option.right == "call") == (kind == "OPEXC") else -1
            shares = 100 * abs(gone) * sign
            paid = -shares * option.strike
            entries.append(
                common
                | {
                    "activity_type": "OPTRD",
                    "symbol": name,
                    "qty": str(shares),
                    "net_amount": str(paid),
                    "price": str(option.strike),
                }
            )
            moves[name] = shares
            self.cash += paid
        for key, size in moves.items():
            self.moved[key] = self.moved.get(key, Decimal(0)) + size
        (self.held_back if late else self.actions).extend(entries)

    def post_held_back(self) -> None:
        """What was kept back is posted now, and its ID starts with that time."""
        ids = {}
        for item in self.held_back:
            if item["id"] not in ids:
                self._ids += 1
                ids[item["id"]] = self._activity_id()
            self.actions.append(item | {"id": ids[item["id"]]})
        self.held_back = []
