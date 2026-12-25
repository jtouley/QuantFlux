"""An evening that breaks off anywhere, and the run after it that goes on."""

import pytest
from loop_fixtures import DAYS, START, House, market, threshold, trades

from quantflux_exec.daybroker import book_of
from quantflux_exec.ledger import Ledger
from quantflux_exec.reconcile import SETTLE_AFTER


class Broken(BaseException):
    """The machine went away: nothing after it runs."""


@pytest.fixture(scope="module")
def whole(tmp_path_factory) -> tuple[list, dict]:
    """Eight evenings nothing broke, with the ledger writes of the busiest one."""
    patch = pytest.MonkeyPatch()
    home = House(tmp_path_factory.mktemp("w"), patch, market(), swing=threshold())
    writes, count = {}, [0]
    real = Ledger.append

    def counted(self, *args, **more):
        count[0] += 1
        return real(self, *args, **more)

    patch.setattr(Ledger, "append", counted)
    for day in DAYS[START : START + 8]:
        count[0] = 0
        home.evening(day)
        writes[day] = count[0]
    patch.undo()
    return trades(book_of(home.ledger("swing"))), writes


def break_at(patch, number: int, after: bool) -> None:
    """Every ledger write from this one on fails, this one before or after it wrote."""
    real, left = Ledger.append, [number]

    def breaks(self, *args, **more):
        left[0] -= 1
        if left[0] >= 0 or (left[0] == -1 and after):
            done = real(self, *args, **more)
        if left[0] < 0:
            raise Broken
        return done

    patch.setattr(Ledger, "append", breaks)


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("part", range(4))
def test_an_evening_that_breaks_anywhere_goes_on(
    whole, tmp_path, monkeypatch, after, part
) -> None:
    """Stop before and after each write of an evening, then run it again."""
    expected, writes = whole
    busiest = max(writes, key=writes.get)
    assert writes[busiest] >= 12
    for number in range(part, writes[busiest], 4):
        home = House(tmp_path / f"{number}", monkeypatch, market(), swing=threshold())
        for day in writes:
            if day == busiest:
                with monkeypatch.context() as patch, pytest.raises(Broken):
                    break_at(patch, number, after)
                    home.evening(day)
                # The gateway refuses entries while a send may still be answered.
                home.clock.now += SETTLE_AFTER
                (found,) = home.run()
            else:
                (found,) = home.evening(day)
            assert found.state in ("traded", "idle"), (number, home.why())
        assert trades(book_of(home.ledger("swing"))) == expected, number
