"""What the SDK would otherwise change at a tool's edge: its errors and its threads."""

import time

import anyio
import pytest
from exec_fixtures import run
from mcp.client.client import Client

from quantflux_exec.broker import BrokerError
from quantflux_research import server as research

PROVENANCE = {"source_id": "massive-stocks-daily", "dataset_version": "v"}


def raising(error: type[Exception]):
    def fail(*_, **__):
        raise error("synthetic reason")

    return fail


@pytest.mark.parametrize(
    "error,arrives",
    [(ValueError, True), (BrokerError, True), (OSError, True), (KeyError, False)],
)
def test_the_gateway_says_why_it_refused(world, monkeypatch, error, arrives) -> None:
    gateway = world[0]
    monkeypatch.setattr(gateway, "cancel_answer", raising(error))

    async def journey(session, asked) -> None:
        answer = await session.call_tool("cancel_order", {"broker_order_id": "x"})
        assert answer.is_error
        assert ("synthetic reason" in answer.content[0].text) is arrives

    run(gateway, journey)


@pytest.mark.parametrize(
    "error,arrives", [(ValueError, True), (OSError, True), (KeyError, False)]
)
def test_research_says_why_it_refused(tmp_path, monkeypatch, error, arrives) -> None:
    monkeypatch.setattr(research, "manifest_by_version", raising(error))

    async def main() -> None:
        async with Client(research.create_server(tmp_path)) as session:
            answer = await session.call_tool("get_provenance", PROVENANCE)
            assert answer.is_error
            assert ("synthetic reason" in answer.content[0].text) is arrives

    anyio.run(main)


def test_research_tools_run_one_at_a_time(tmp_path, monkeypatch) -> None:
    inside, most = [], []

    def slow(*_, **__):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.05)
        inside.pop()
        raise ValueError("synthetic reason")

    monkeypatch.setattr(research, "manifest_by_version", slow)
    monkeypatch.setattr(research, "manifests", slow)
    calls = [
        ("get_provenance", PROVENANCE),
        ("describe_dataset", {"source_id": "massive-stocks-daily"}),
        # One tool calls another here: the turn it holds is its own.
        ("list_caveats", {"source_id": "massive-stocks-daily"}),
    ]

    async def main() -> None:
        async with (
            Client(research.create_server(tmp_path)) as session,
            anyio.create_task_group() as group,
        ):
            for tool, arguments in calls * 2:
                group.start_soon(session.call_tool, tool, arguments)

    anyio.run(main)
    assert most == [1] * 6


def test_a_refusal_before_the_question_says_why(world) -> None:
    """What `place_order` works out ahead of its body is a tool error like any."""
    unknown = {"proposal_id": "20260304150000000000-" + "0" * 32}

    async def journey(session, asked) -> None:
        answer = await session.call_tool("place_order", unknown)
        assert answer.is_error
        assert "Unknown proposal" in answer.content[0].text

    run(world[0], journey)
