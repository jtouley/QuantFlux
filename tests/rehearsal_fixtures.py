"""One full paper trade across both real servers, on a synthetic lake.

`quantflux-research` and `quantflux-exec` run as the owner starts them: two
processes, each spoken to over stdio by a real MCP client that answers the
confirmation. Only Alpaca's network is replaced (`rehearsal_exec`).
"""

import json
import os
import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import yaml
from alpaca_fake import KEY_ID, SECRET, FakeAlpaca
from eval_fixtures import Row, weekdays, write_mart
from exec_fixtures import ALIAS, LIMITS, PROTOCOLS, YES, Clock
from fsi_fixtures import fsi_csv, load_fsi
from fsi_fixtures import today as new_york_today
from mcp import StdioServerParameters
from mcp.client.client import Client as McpClient
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult
from rehearsal_exec import HOST_HEADER

from quantflux_exec.ledger import Ledger

HERE = Path(__file__).parent
BIN = Path(sys.executable).parent
STOCKS = ("ACME", "BOLT", "MKTX")


def strategy_file(
    first: date, last: date, universe: tuple[str, ...] = STOCKS[:2], **research: Any
) -> dict[str, Any]:
    """A strategy both servers read, its three windows ending on `last`."""
    span = (last - first) // 3
    edges = [first, first + span, first + 2 * span, last]
    day = timedelta(days=1)
    windows = {
        name: {"start": start, "end": end - day}
        for name, start, end in zip(
            ("train", "validation", "sealed"), edges, edges[1:], strict=False
        )
    }
    return {
        "id": "swing",
        "asset_classes": ["stock"],
        "universe": list(universe),
        "research": {
            "hypothesis": "Synthetic: past winners keep winning.",
            "benchmark": "MKTX",
            "signal": {
                "feature": "momentum",
                "params": {"lookback_days": 5},
                "count": 1,
            },
            "rebalance": "weekly",
            "costs": {"slippage_bps": 5, "default_half_spread_bps": 0},
            "taxes": {"short_term_rate": 0.0, "long_term_rate": 0.0},
            "split": windows,
        }
        | research,
    }


class World:
    """The owner's folder and environment, and Alpaca's side of the account."""

    def __init__(self, root: Path, broken: str = "", mode: str = "legacy") -> None:
        self.mode = mode
        self.root, self.lake = root, root / "lake"
        clock = Clock()
        clock.now = datetime.now(UTC)
        self.fake = FakeAlpaca(clock)
        self.fake.trade_age = 1
        self.asked: list[str] = []
        self.answer: ElicitResult | None = None
        self._files()
        self._serve()
        self.env = {
            "PATH": os.environ["PATH"],
            "QUANTFLUX_LAKE": str(self.lake),
            "QUANTFLUX_STRATEGIES": str(root / "strategies"),
            "QUANTFLUX_RISK_CONFIG": str(root / "risk.yaml"),
            "QUANTFLUX_EXEC_BROKER": "alpaca-paper",
            "QUANTFLUX_ALPACA_PAPER_KEY_ID": KEY_ID,
            "QUANTFLUX_ALPACA_PAPER_SECRET_KEY": SECRET,
            "REHEARSAL_PORT": str(self.http.server_port),
            "REHEARSAL_LOCKS": str(root / "locks"),
            "REHEARSAL_BREAK": broken,
        }

    def _files(self) -> None:
        today = datetime.now(UTC).date()
        load_fsi(self.lake, fsi_csv(new_york_today()))
        days = weekdays(today - timedelta(days=120), today - timedelta(days=1))
        rows = [
            Row(symbol, day, 100 + number * (at % 5) + at / 10)
            for number, symbol in enumerate(STOCKS)
            for at, day in enumerate(days)
        ]
        write_mart(self.lake, rows)
        (self.root / "strategies").mkdir()
        text = yaml.safe_dump(strategy_file(days[10], days[-10]))
        (self.root / "strategies" / "swing.yaml").write_text(text)
        limits = json.loads(LIMITS.model_dump_json())
        (self.root / "risk.yaml").write_text(yaml.safe_dump(limits))

    def _serve(self) -> None:
        fake, lock = self.fake, threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def _pass_on(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                url = f"https://{self.headers[HOST_HEADER]}{self.path}"
                with lock:
                    fake.clock.now = datetime.now(UTC)
                    request = httpx.Request(self.command, url, content=body)
                    answer = fake.handle_request(request)
                self.send_response(answer.status_code)
                self.send_header("content-length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content)

            do_GET = do_POST = do_DELETE = _pass_on

            def log_message(self, *_: Any) -> None: ...

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()

    def owner(self, *command: str) -> tuple[int, str]:
        """Run one of the owner's commands and return its exit code and output."""
        if command[0] == "quantflux-exec-admin":
            command = (sys.executable, str(HERE / "rehearsal_exec.py"), *command[1:])
        else:
            command = (str(BIN / command[0]), *command[1:])
        done = subprocess.run(
            command, env=self.env, cwd=self.root, capture_output=True, text=True
        )
        return done.returncode, done.stdout + done.stderr

    @asynccontextmanager
    async def _session(self, command: str, *args: str) -> AsyncIterator["Client"]:
        async def on_elicit(context: Any, params: Any) -> ElicitResult:
            self.asked.append(params.message)
            return self.answer

        start = StdioServerParameters(
            command=command, args=list(args), env=self.env, cwd=self.root
        )
        async with McpClient(
            stdio_client(start), mode=self.mode, elicitation_callback=on_elicit
        ) as session:
            assert session.protocol_version == PROTOCOLS[self.mode]
            yield Client(session)

    def research(self):
        return self._session(str(BIN / "quantflux-research"))

    def gateway(self):
        return self._session(sys.executable, str(HERE / "rehearsal_exec.py"), "serve")


class Client:
    def __init__(self, session: McpClient) -> None:
        self.session = session

    async def ask(self, tool: str, **arguments: Any) -> Any:
        """A tool's answer. An error comes back as its text."""
        result = await self.session.call_tool(tool, arguments)
        text = result.content[0].text if result.content else ""
        if result.is_error:
            return f"ERROR {text}"
        structured = result.structured_content
        if structured is None:
            return json.loads(text)
        if set(structured) == {"result"}:
            return structured["result"]
        return structured


def entry(**changes: Any) -> dict[str, Any]:
    """An order as a model writes it: plain JSON."""
    leg = {"asset_class": "stock", "side": "buy", "effect": "open"}
    order = {
        "strategy_id": "swing",
        "account_alias": ALIAS,
        "underlying": "ACME",
        "legs": [leg],
        "quantity": "10",
        "order_type": "limit",
        "limit_price": "100",
        "attached_stop": "95",
        "purpose": "entry",
    }
    return order | changes


def flatten() -> dict[str, Any]:
    leg = {"asset_class": "stock", "side": "sell", "effect": "close"}
    order = entry(legs=[leg], order_type="market", purpose="flatten")
    return {k: v for k, v in order.items() if k not in ("limit_price", "attached_stop")}


THESIS, PLAN = "Synthetic thesis", "Sell at 95 or after 20 days"


def failing(report: dict) -> set[str]:
    return {check["name"] for check in report["checks"] if check["status"] == "fail"}


def shown_in_full(prompt: str, order: dict, cited: list[str]) -> None:
    """The person saw every field the model sent, and what it rests on."""
    fields = {k: v for k, v in order.items() if k != "legs"}
    for name, value in fields.items():
        assert f"\n{name.replace('_', ' ')}: {value}\n" in prompt, name
    (leg,) = order["legs"]
    assert f"\nleg 1: {leg['side']} to {leg['effect']} 1 x stock\n" in prompt
    for text in (THESIS, PLAN, *cited):
        assert text in prompt


class Rehearsal:
    def __init__(self, world: World) -> None:
        self.world, self.fake = world, world.fake
        self.ledger = Ledger(world.lake, namespace=f"paper-{ALIAS}")
        self.cited: list[str] = []

    def count(self, kind: str) -> int:
        return sum(1 for _ in self.ledger.events(kind))

    async def propose(self, gateway, order: dict) -> str:
        found = await gateway.ask(
            "propose_order",
            order=order,
            thesis=THESIS,
            exit_plan=PLAN,
            research_result_ids=self.cited,
        )
        assert not found.startswith("ERROR"), found
        return found

    async def research(self) -> None:
        async with self.world.research() as server:
            regime = await server.ask("get_regime")
            tested = await server.ask("backtest", strategy_id="swing", window="train")
        assert regime["state"] == "calm"
        # Both answers name the record a proposal cites.
        self.cited = [regime["result_id"], tested["result_id"]]

    async def enter(self) -> str:
        """An unconfirmed order goes nowhere. A confirmed one is sent, and fills."""
        async with self.world.gateway() as gateway:
            proposal = await self.propose(gateway, entry())
            report = await gateway.ask("check_order", proposal_id=proposal)
            assert report["passed"], failing(report)
            self.world.answer = ElicitResult(action="decline")
            refused = await gateway.ask("place_order", proposal_id=proposal)
            assert not refused["placed"] and self.fake.orders == []
            self.world.answer = YES
            placed = await gateway.ask("place_order", proposal_id=proposal)
            assert placed["placed"], placed
            shown_in_full(self.world.asked[-1], entry(), self.cited)
            assert [e["payload"]["confirmed"] for e in self.confirmations()] == [
                False,
                True,
            ]
            assert len(self.fake.orders) == 2, "the stop did not go with its entry"
            bought, stop = self.fake.orders
            assert (stop["side"], stop["stop_price"]) == ("sell", "95")
            assert (bought["status"], stop["status"]) == ("filled", "new")
            book = await gateway.ask("get_portfolio")
            assert [p["quantity"] for p in book["positions"]] == ["10"]
            assert "NO STOP" not in book["note"]
        assert self.count("fill") == 1
        return proposal

    def confirmations(self) -> list[dict]:
        return list(self.ledger.events("confirmation"))

    async def leave(self, sent: str) -> None:
        """A new process knows what the last one did. It closes the position."""
        async with self.world.gateway() as gateway:
            again = await gateway.ask("place_order", proposal_id=sent)
            assert "already sent" in again["reason"]
            proposal = await self.propose(gateway, flatten())
            sold = await gateway.ask("place_order", proposal_id=proposal)
            assert sold["placed"], sold
            shown_in_full(self.world.asked[-1], flatten(), self.cited)
            (_, stop, sale) = self.fake.orders
            assert stop["status"] == "canceled"
            assert sale["status"] == "filled"
            assert (await gateway.ask("get_portfolio"))["positions"] == []
            answer = await gateway.ask("kill_switch", reason="rehearsal")
            assert answer.startswith("Kill switch is on")

    async def stopped(self, expected: set[str]) -> None:
        """What a new entry fails, asked of a gateway that has just started."""
        async with self.world.gateway() as gateway:
            proposal = await self.propose(gateway, entry())
            asked = len(self.world.asked)
            refused = await gateway.ask("place_order", proposal_id=proposal)
            assert not refused["placed"] and len(self.world.asked) == asked
            assert failing(refused["report"]) == expected

    def reconcile(self) -> None:
        code, text = self.world.owner("quantflux-exec-admin", "reconcile")
        assert code == 0 and "findings: 0" in text, text
        *_, last = self.ledger.events("reading")
        assert last["payload"]["without_stop"] == {}

    async def run(self) -> None:
        await self.research()
        sent = await self.enter()
        self.reconcile()
        await self.leave(sent)
        await self.stopped({"kill_switch", "cooldown"})
        command = ("quantflux-exec-admin", "clear-kill-switch", "--reason", "rehearsed")
        assert self.world.owner(*command)[0] == 0
        self.reconcile()
        await self.stopped({"cooldown"})
