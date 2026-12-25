"""Who may be called better, who goes, and what no evening may decide early."""

import random
from datetime import date

from loop_fixtures import DAYS, START, House, market, threshold

from quantflux_research import compete, loop_cli
from quantflux_research.calendar import sessions
from quantflux_research.compete import FIRST_LOOK, LOOK_EVERY, Contest, Track, judge

CONTEST = Contest(index="fund", bar="mine", drop_loss_pct=30)
LONG = sessions(date(2021, 1, 4), date(2025, 12, 31))


def track(daily: float = 0.0, noise: float = 0.01, seed: int = 0, days=LONG) -> Track:
    rng, worth, marks = random.Random(seed), 100.0, {}
    for number, day in enumerate(days):
        worth *= 1 + (daily + rng.gauss(0, noise) if number else 0)
        marks[day] = worth
    return Track(100.0, marks)


def cut(one: Track, size: int, skip: int = 0) -> Track:
    days = sorted(one.marks)[skip : skip + size + 1]
    return Track(one.cash, {day: one.marks[day] for day in days})


def test_nobody_is_judged_before_the_first_look() -> None:
    good, flat = track(0.01, 0.001), track(0, 0.001, seed=1)
    early = judge(cut(good, FIRST_LOOK - 1), flat)
    assert (early.verdict, early.days, early.difference) == (
        "too early",
        FIRST_LOOK - 1,
        None,
    )
    assert judge(cut(good, FIRST_LOOK), flat).verdict == "better"
    assert judge(flat, cut(good, FIRST_LOOK)).verdict == "worse"


def test_between_two_looks_nothing_changes() -> None:
    one, two = track(seed=2), track(seed=3)
    first = judge(cut(one, FIRST_LOOK), two)
    assert judge(cut(one, FIRST_LOOK + LOOK_EVERY - 1), two) == first
    after = judge(cut(one, FIRST_LOOK + LOOK_EVERY), two)
    assert after.days == FIRST_LOOK + LOOK_EVERY and after != first


def test_only_sessions_both_had_are_compared() -> None:
    late = cut(track(0.01, 0.001), FIRST_LOOK, skip=300)
    assert judge(late, track(seed=1)).days == FIRST_LOOK
    assert judge(late, cut(track(seed=1), 200)).days == 0


def test_the_declared_rules() -> None:
    size = FIRST_LOOK
    tracks = {
        "fund": cut(track(0, 0.001, seed=1), size),
        "mine": cut(track(0.002, 0.001, seed=2), size),
        "good": cut(track(0.01, 0.001, seed=3), size),
        "poor": cut(track(0, 0.001, seed=4), size),
        "lost": cut(track(-0.05, 0.001, seed=5), 10),
        "even": cut(track(0.002, 0.001, seed=6), size),
    }
    found = {item.strategy_id: item for item in compete.standings(CONTEST, tracks)}
    assert found["poor"].drop == "it is worse than the owner's rule"
    assert found["lost"].drop == "it reached the declared loss"
    assert [name for name, item in found.items() if item.earned] == ["good"]
    assert found["even"].drop is None
    # What the others are measured against is never dropped by its own measure.
    assert found["fund"].drop is None and found["mine"].drop is None
    text = compete.render(list(found.values()))
    assert "too early, 10 of" in text and "goes on" in text
    # Without an account to measure against nobody is judged, but the limit holds.
    alone = compete.standings(CONTEST, {"lost": tracks["lost"], "good": tracks["good"]})
    assert [item.drop for item in alone] == [None, "it reached the declared loss"]
    assert not any(item.earned for item in alone)
    # Dropped once, it neither goes on nor wins later.
    gone = tracks | {"good": tracks["good"]._replace(dropped="it was dropped")}
    (back,) = [i for i in compete.standings(CONTEST, gone) if i.strategy_id == "good"]
    assert back.drop == "it was dropped" and not back.earned


def test_a_loss_on_a_day_nobody_looked_still_counts() -> None:
    days = LONG[:4]
    marks = dict(zip(days, (100.0, 99.0, 64.0, 96.0), strict=True))
    (found,) = compete.standings(CONTEST, {"back": Track(100.0, marks)})
    assert found.drop == "it reached the declared loss"


def test_equal_strategies_are_seldom_called_different() -> None:
    """Two years of looks at pairs with no true difference between them."""
    called = 0
    for seed in range(40):
        one, two = track(seed=seed), track(seed=1000 + seed)
        looks = range(FIRST_LOOK, 505, LOOK_EVERY)
        said = {judge(cut(one, size), two).verdict for size in looks}
        called += said != {"no difference shown"}
    assert called <= 6


def test_a_drop_comes_from_the_ledgers_and_is_carried_out(
    tmp_path, monkeypatch, capsys
) -> None:
    prices = market()
    for day in DAYS[START + 3 :]:
        bar = prices["ACME"][day]
        less = [round(value * 0.65, 2) for value in bar[:4]]
        prices["ACME"][day] = type(bar)(*less)
    home = House(
        tmp_path / "lake",
        monkeypatch,
        prices,
        fund={"kind": "hold", "symbols": ["BOLT"]},
        mine=threshold(),
        falls={"kind": "hold", "symbols": ["ACME"]},
    )
    settings = home.folder.owner / "settings.yaml"
    body = "compete: {index: fund, bar: mine, drop_loss_pct: 30}\n"
    settings.write_text(settings.read_text() + body)
    states = []
    for day in DAYS[START : START + 6]:
        home.dropped = loop_cli._drops(home.folder)
        states.append({o.strategy_id: o.state for o in home.evening(day)}["falls"])
    assert states[:4] == ["traded", "idle", "idle", "idle"]
    assert states[4:] == ["dropped", "dropped"]
    assert loop_cli._standings(home.lake) == 0
    assert "falls: -" in capsys.readouterr().out
