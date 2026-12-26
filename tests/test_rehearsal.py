"""One full trade, from a research answer to a closed position, across both servers.

Real processes, real MCP clients, real clock; only Alpaca's network is made up.
`test_rehearsal_breaks` sees the same rehearsal fail.
"""

import asyncio
from pathlib import Path

import pytest
from alpaca_fake import PRIVATE
from ingest_fixtures import no_pause
from rehearsal_fixtures import Rehearsal, World


@pytest.fixture
def two_servers(tmp_path, monkeypatch, mode):
    no_pause(monkeypatch)
    found = World(tmp_path, mode=mode)
    yield found
    found.close()


def test_one_trade_goes_all_the_way_across_both_servers(two_servers) -> None:
    world = two_servers
    asyncio.run(Rehearsal(world).run())
    # What the owner sees of it afterwards.
    code, card = world.owner("quantflux-paper", "scorecard", "swing")
    assert code == 1 and "strategy swing: not yet" in card, card
    assert "whole chain behind them: 3 of 3" in card
    assert "Failed" not in card
    code, today = world.owner("quantflux-paper", "morning", "swing")
    for item in ("regime", "prices", "reconciliation", "kill switch", "limits"):
        assert f"ready     {item}: " in today, today
    assert code == 0
    written = [card, today, *world.asked]
    written += [path.read_text() for path in Path(world.lake).rglob("*.json")]
    assert not any(secret in text for text in written for secret in PRIVATE)
