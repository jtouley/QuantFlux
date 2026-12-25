"""The rehearsal of `test_rehearsal`, with one link of the chain broken at a time."""

import asyncio
import traceback

import pytest
from ingest_fixtures import no_pause
from rehearsal_exec import BREAKS
from rehearsal_fixtures import Rehearsal, World

# The step of the rehearsal that notices each one.
NOTICED = {
    "stop": "enter",
    "record": "enter",
    "fills": "enter",
    "restart": "enter",
    "kill": "stopped",
}


@pytest.mark.parametrize("broken", sorted(BREAKS))
def test_the_rehearsal_fails_when_one_link_is_broken(
    tmp_path, monkeypatch, broken
) -> None:
    no_pause(monkeypatch)
    world = World(tmp_path, broken)
    with pytest.raises(BaseException) as caught:
        asyncio.run(Rehearsal(world).run())
    world.close()
    why = caught.value
    while isinstance(why, BaseExceptionGroup):
        why, *_ = why.exceptions
    assert isinstance(why, AssertionError), why
    steps = [frame.name for frame in traceback.extract_tb(why.__traceback__)]
    assert NOTICED[broken] in steps, steps
