"""Shorts in the backtester: hand-worked accounts, on synthetic prices only."""

import math
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from quantflux_research.backtest import (
    Backtester,
    Costs,
    Research,
    Series,
    Signal,
    Taxes,
    Window,
    load_strategy,
    load_tester,
    rebalance_days,
    signal_targets,
    signed_targets,
)
from quantflux_research.features import Bar, Bars, FeatureContext
from quantflux_research.looks import OutsideLooks, record
from quantflux_research.short_book import simulate_book
from quantflux_research.shorting import Shorting, shorting

RULES = shorting()
COSTS = Costs(slippage_bps=5)
NO_TAX = Taxes(short_term_rate=0, long_term_rate=0)
# 5 bps, and the high top row of the spread table for a stock at $100 or more.
RATE = (5 + 7.4) / 10_000
# Monday to Friday, then the next Monday.
DAYS = [date(2020, 1, 6) + timedelta(days=n) for n in (0, 1, 2, 3, 4, 7)]


def bars(closes: list[float], days: list[date] = DAYS, **changes) -> list[Bar]:
    """Bars whose traded price is 100 times the index, and whose high and low are
    the close unless `high` or `low` gives a day's own."""
    highs, lows = changes.pop("high", {}), changes.pop("low", {})
    scale = changes.pop("scale", 100)
    return [
        Bar(
            day=day,
            close=close,
            raw_close=close * scale,
            raw_high=highs.get(n, close) * scale,
            raw_low=lows.get(n, close) * scale,
            dollar_volume=1e9,
            **changes,
        )
        for n, (day, close) in enumerate(zip(days, closes, strict=False))
    ]


def run(series: dict[str, list[Bar]], weights: dict[str, float], **changes) -> Series:
    """Decide on the first day, fill on the second, hold to the end."""
    asked = {"fee": 0.0, "taxes": NO_TAX, "decide": lambda day: weights} | changes
    return simulate_book(
        Bars(series),
        asked.get("days", DAYS),
        asked["decide"],
        asked.get("decisions", {DAYS[0]}),
        COSTS,
        asked["taxes"],
        "high",
        asked["fee"],
        asked.get("rules", RULES),
    )


def grown(series: Series) -> float:
    return math.prod(1 + r for r in series.returns)


def test_a_short_gains_what_the_stock_loses_and_pays_costs_both_ways() -> None:
    made = run({"AAA": bars([1.0, 1.0, 0.9, 0.9, 0.8, 0.8])}, {"AAA": -1.0})
    # Sold for 1, bought back for 0.8; the cost of each trade is on its amount.
    assert grown(made) == pytest.approx(1 + 0.2 - RATE * 1 - RATE * 0.8)
    assert made.costs == pytest.approx(RATE * 1.8)
    assert made.gross[1] == pytest.approx(1 / (1 - RATE)) and made.net[1] < -1
    assert made.forced_covers == made.stopped_while_short == 0
    # Decided on day 0 and filled on day 1's close: the first day earns nothing.
    late = run({"AAA": bars([1.0, 0.5, 0.5, 0.5, 0.5, 0.5])}, {"AAA": -1.0})
    assert grown(late) == pytest.approx(1 - 2 * RATE)


def test_a_dividend_that_goes_ex_is_owed_not_received() -> None:
    """The price falls from 100 to 90 because a $10 dividend went ex. The total
    return is zero, so the short has made nothing: it owes the $10."""
    index = [1.0] * 6
    paid = [
        replace(b, raw_close=p, raw_high=p, raw_low=p)
        for b, p in zip(bars(index), (100, 100, 90, 90, 90, 90), strict=True)
    ]
    assert grown(run({"AAA": paid}, {"AAA": -1.0})) == pytest.approx(1 - 2 * RATE)
    # A fall with no dividend is a gain of the same size.
    fell = run({"AAA": bars([1.0, 1.0, 0.9, 0.9, 0.9, 0.9])}, {"AAA": -1.0})
    assert grown(fell) == pytest.approx(1.1 - RATE * 1.9)


def test_the_borrow_fee_runs_on_weekends_over_360() -> None:
    made = run({"AAA": bars([1.0] * 6)}, {"AAA": -1.0}, fee=3.6)
    nights = 6  # Tuesday's fill to the next Monday: three weekdays and a weekend
    assert (DAYS[5] - DAYS[1]).days == nights
    assert made.borrow_paid == pytest.approx(3.6 * nights / 360)
    assert grown(made) == pytest.approx(1 - 2 * RATE - 0.06)


def test_a_broken_margin_buys_back_at_the_high_not_the_close() -> None:
    """A stock at 100 needs 30% of its value: 1 of equity, sold for 1, breaks when
    2 - x < 0.3x, above 1.538. It closes where it opened, and the short is gone."""
    flat = [1.0] * 6
    safe = run({"AAA": bars(flat, high={3: 1.5})}, {"AAA": -1.0})
    assert safe.forced_covers == 0 and grown(safe) == pytest.approx(1 - 2 * RATE)
    forced = run({"AAA": bars(flat, high={3: 1.6})}, {"AAA": -1.0})
    assert forced.forced_covers == 1 and forced.ended_on is None
    assert grown(forced) == pytest.approx(1 - 0.6 - RATE * 2.6)
    assert forced.gross[3:] == [0, 0, 0]  # flat until the next decision


def test_a_cheap_stock_needs_all_of_its_value() -> None:
    """Under $5, the greater of $2.50 a share and 100%."""
    cheap = bars([1.0] * 6, scale=4, high={2: 1.01})
    made = run({"AAA": cheap}, {"AAA": -1.0})
    assert made.forced_covers == 1  # the first uptick is enough
    # At $1 a share it needs 250%, so only 0.4 can be opened at all.
    penny = run({"AAA": bars([1.0] * 6, scale=1)}, {"AAA": -1.0})
    assert penny.gross[1] == pytest.approx(0.4, rel=0.01)


def test_an_account_can_lose_more_than_it_had_and_stays_ended() -> None:
    jump = bars([1.0, 1.0, 1.0, 0.1, 0.1, 0.1], high={3: 5.0})
    made = run({"AAA": jump}, {"AAA": -1.0}, decisions=set(DAYS))
    assert made.ended_on == DAYS[3] and made.returns[3] == -1
    assert made.returns[4:] == [0, 0] and grown(made) == 0
    assert any("it ended there" in note for note in made.notes)
    # A later window cannot bring it back.
    made.add(run({"AAA": bars([1.0, 1.0, 0.5, 0.5, 0.5, 0.5])}, {"AAA": -1.0}))
    assert grown(made) == 0 and len(made.returns) == len(made.gross) == 12


def test_a_stock_that_stops_trading_is_never_a_free_win() -> None:
    calm = {"SPY": bars([1.0] * 6)}
    fell = run(calm | {"AAA": bars([1.0, 1.0, 0.2])}, {"AAA": -1.0})
    assert fell.stopped_while_short == 1
    assert grown(fell) == pytest.approx(1 - 2 * RATE)  # not the 0.8 it had gained
    rose = run(calm | {"AAA": bars([1.0, 1.0, 1.2])}, {"AAA": -1.0})
    assert grown(rose) == pytest.approx(1 - 0.2 - RATE * 2.2)  # a loss is kept
    # The same where another security took the ticker.
    taken = bars([1.0, 1.0, 0.2], series=DAYS[0])
    taken += [replace(b, series=DAYS[3]) for b in bars([1.0] * 6)[3:]]
    assert run({"AAA": taken}, {"AAA": -1.0}).stopped_while_short == 1


def test_long_and_short_together() -> None:
    """Half of each position's value opens it: 1 long and 1 short is the most."""
    pair = {
        "AAA": bars([1.0, 1.0, 1.1, 1.1, 1.1, 1.1]),
        "BBB": bars([1.0, 1.0, 0.9, 0.9, 0.9, 0.9]),
    }
    made = run(pair, {"AAA": 1.0, "BBB": -1.0})
    assert grown(made) == pytest.approx(1.2 - RATE * 4)
    assert made.gross[1] == pytest.approx(2, rel=0.01)
    assert made.net[1] == pytest.approx(0, abs=0.01)
    # The long at its low counts against the margin on the same day.
    pair["AAA"] = bars([1.0] * 6, low={2: 0.5})
    pair["BBB"] = bars([1.0] * 6, high={2: 1.3})
    assert run(pair, {"AAA": 1.0, "BBB": -1.0}).forced_covers == 1
    pair["AAA"] = bars([1.0] * 6)
    assert run(pair, {"AAA": 1.0, "BBB": -1.0}).forced_covers == 0


def test_a_rebalance_turns_a_short_into_a_long() -> None:
    wanted = {DAYS[0]: {"AAA": -1.0}, DAYS[2]: {"AAA": 1.0}}
    closes = [1.0, 1.0, 1.0, 0.5, 1.0, 1.0]
    made = run(
        {"AAA": bars(closes)}, {}, decide=wanted.__getitem__, decisions=set(wanted)
    )
    # Short from 1 to 0.5, then long from 0.5 to 1.
    assert grown(made) == pytest.approx(3.0, rel=0.01)
    assert made.net[1] < 0 < made.net[3]


def test_a_gain_on_a_short_is_short_term_and_a_loss_offsets() -> None:
    taxes = Taxes(short_term_rate=0.4, long_term_rate=0.0)
    won = run({"AAA": bars([1.0, 1.0, 0.8, 0.8, 0.8, 0.8])}, {"AAA": -1.0}, taxes=taxes)
    assert won.taxes == pytest.approx(0.4 * 0.2)
    lost = run(
        {"AAA": bars([1.0, 1.0, 1.2, 1.2, 1.2, 1.2])}, {"AAA": -1.0}, taxes=taxes
    )
    assert lost.taxes == 0


def test_a_bar_with_no_high_cannot_be_held_short() -> None:
    blind = [replace(b, raw_high=None) for b in bars([1.0] * 6)]
    with pytest.raises(ValueError, match="margin is unknown"):
        run({"AAA": blind}, {"AAA": -1.0})


# The declared rules --------------------------------------------------------------


def test_the_margin_rules_are_the_brokers() -> None:
    long = {2.49: 1.0, 2.5: 0.5, 5.99: 0.5, 6.0: 0.3, 400: 0.3}
    assert {p: RULES.long_share(p) for p in long} == long
    short = {1: 2.5, 2: 1.25, 4: 1.0, 5: 1.0, 10: 0.5, 100: 0.3}
    assert {p: RULES.short_share(p) for p in short} == short
    assert RULES.borrow_fees == (0, 0.25, 1, 3) and RULES.judge_fee == 3


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"judge_fee": 0.0}, "never judged under it"),
        ({"judge_fee": 2.0}, "never judged under it"),
        ({"borrow_fees": [0, 3, 1]}, "fees rise"),
        ({"long_maintenance": [{"under": 5, "share": 1}]}, "no price bound"),
        (
            {
                "long_maintenance": [
                    {"under": 6, "share": 1},
                    {"under": 2, "share": 1},
                    {"under": None, "share": 1},
                ]
            },
            "rise in price",
        ),
    ],
)
def test_rules_that_make_no_sense_do_not_load(change: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Shorting.model_validate(RULES.model_dump(mode="json") | change)


# A strategy with short legs ---------------------------------------------------------

LONG_DAYS = [
    day
    for n in range(3 * 365)
    if (day := date(2019, 1, 1) + timedelta(days=n)).weekday() < 5
]
SPLIT = {
    "train": {"start": "2019-06-03", "end": "2019-12-31"},
    "validation": {"start": "2020-01-01", "end": "2020-12-31"},
    "sealed": {"start": "2021-01-04", "end": "2021-06-30"},
}


def universe() -> Bars:
    """Twelve stocks, each falling or rising at its own steady pace with a wobble."""
    found = {}
    for n, name in enumerate(["SPY", *(f"S{i:02d}" for i in range(12))]):
        drift = 0.0002 if name == "SPY" else (n - 6) * 0.0004
        wobble = [0.01 * math.sin(day_number * (n + 2)) for day_number in range(800)]
        closes = [math.exp(drift * i + wobble[i % 800]) for i in range(len(LONG_DAYS))]
        highs = {i: c * 1.01 for i, c in enumerate(closes)}
        found[name] = bars(closes, LONG_DAYS, high=highs)
    return Bars(found)


def strategy(tmp_path: Path, name: str = "synthetic-short", **changes) -> Backtester:
    signal = {
        "feature": "momentum",
        "params": {"lookback_days": 40},
        "count": 2,
        "long_share": 0.0,
        "short": [{"select": "bottom", "count": 2, "share": 0.5}],
    }
    research = {
        "hypothesis": "Synthetic: past losers keep losing.",
        "benchmark": "SPY",
        "signal": signal,
        "rebalance": 5,
        "costs": {"slippage_bps": 5},
        "taxes": {"short_term_rate": 0.0, "long_term_rate": 0.0},
        "split": SPLIT,
    } | changes
    data = {
        "id": name,
        "asset_classes": ["stock", "short"],
        "universe": [f"S{i:02d}" for i in range(12)],
        "research": research,
    }
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data))
    loaded, sha = load_strategy(path)
    return Backtester(tmp_path / "lake", loaded, sha, universe())


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory):
    return strategy(tmp_path_factory.mktemp("short")).train()


def test_every_fee_and_every_start_day_is_in_the_report(report) -> None:
    shorts = report.shorts
    assert [r.borrow_fee_per_year for r in shorts.by_fee] == [0, 0.25, 1, 3]
    assert [r.judged for r in shorts.by_fee] == [False, False, False, True]
    middles = [r.starts.middle for r in shorts.by_fee]
    assert middles == sorted(middles, reverse=True) and middles[0] > 1 > middles[3]
    judged = shorts.by_fee[3]
    assert report.scores == judged.scores == report.by_cost.high
    assert report.starts == judged.starts
    for found in (r.starts for r in shorts.by_fee):
        growths = [r.growth for r in found.results]
        assert [r.start for r in found.results] == [0, 1, 2, 3, 4]
        assert (found.best, found.worst) == (max(growths), min(growths))
        assert found.middle == sorted(growths)[2] == growths[found.judged_start]
    assert shorts.gross_exposure_mean == pytest.approx(0.5, abs=0.05)
    assert shorts.net_exposure_mean == pytest.approx(-0.5, abs=0.05)
    assert shorts.borrow_paid > 0


def test_the_report_says_that_the_fee_decides(report) -> None:
    assert "THE BORROW FEE DECIDES" in report.shorts.fee_decides
    for words in ("at 0%", "at 25%", "at 100%", "at 300%", "start day"):
        assert words in report.shorts.fee_decides and words in report.method
    assert report.scores.trials == 1  # fees and start days are not new trials


def test_validation_and_a_long_rule_with_start_days(tmp_path: Path) -> None:
    found = strategy(tmp_path).validation()
    assert found.shorts and len(found.starts.results) == 5
    signal = {"feature": "momentum", "params": {"lookback_days": 40}, "count": 2}
    long = strategy(tmp_path, "synthetic-long", signal=signal).train()
    assert long.shorts is None and len(long.starts.results) == 5
    monthly = strategy(tmp_path, "monthly", signal=signal, rebalance="monthly")
    assert monthly.train().starts is None


def test_the_paper_scorecard_refuses_a_strategy_that_sells_short(
    tmp_path: Path,
) -> None:
    after = [day for day in LONG_DAYS if day > date(2021, 6, 30)][:10]
    with pytest.raises(ValueError, match="cannot be compared yet"):
        strategy(tmp_path).forward(after)


def test_rules_traded_every_few_days_start_on_each_of_them() -> None:
    assert rebalance_days(DAYS, 3) == {DAYS[0], DAYS[3]}
    assert rebalance_days(DAYS, 3, 2) == {DAYS[2], DAYS[5]}


def refused(change: Callable[[dict], None], tmp_path: Path) -> str:
    """The message a changed strategy file is refused with."""
    data = yaml.safe_load((tmp_path / "synthetic-short.yaml").read_text())
    change(data)
    (tmp_path / "synthetic-short.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError) as stopped:
        load_strategy(tmp_path / "synthetic-short.yaml")
    return str(stopped.value)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.update(asset_classes=["stock"]), "names short"),
        (lambda d: d.update(asset_classes=["stock", "option"]), "option"),
        (lambda d: d["research"].update(rebalance="weekly"), "every start day"),
        (lambda d: d["research"]["signal"].update(long_share=1.6), "less than"),
        (lambda d: d["research"]["signal"].update(short=[]), "long_share is for"),
        (
            lambda d: d["research"]["signal"].update(
                long_share=1.0,
                short=[{"select": "top", "count": 1, "share": 1.5}],
            ),
            "add to 2 at most",
        ),
        (
            lambda d: d["research"]["signal"].update(
                short=[{"select": "top", "count": n, "share": 0.5} for n in (1, 2)]
            ),
            "One short leg",
        ),
    ],
)
def test_a_strategy_nobody_could_run_is_refused(
    tmp_path: Path, change: Callable[[dict], None], message: str
) -> None:
    strategy(tmp_path)
    assert message in refused(change, tmp_path)


def test_both_ends_and_no_stock_in_two_legs() -> None:
    universe_ = Bars({f"S{i}": bars([1.0, 1.0 + i / 10]) for i in range(5)})
    legs = [{"select": e, "count": 2, "share": 0.5} for e in ("top", "bottom")]
    signal = Signal(
        feature="reversal", params={"days": 2}, count=2, long_share=1.0, short=legs
    )
    context = FeatureContext(bars=universe_)
    names = frozenset(universe_.symbols())
    signal = signal.model_copy(update={"feature": "distance_from_high"})
    drops = {f"S{i}": bars([1.0, 1.0 - i / 10]) for i in range(5)}
    context = FeatureContext(bars=Bars(drops))
    picks = signed_targets(Bars(drops), names, signal, context)(DAYS[1])
    # S0 is nearest its high: the long leg takes S0 and S1, the short legs the rest.
    assert picks == {"S0": 0.5, "S1": 0.5, "S2": -0.25, "S3": -0.25, "S4": -0.5}
    with pytest.raises(ValueError, match="long only"):
        signal_targets(Bars(drops), names, signal, context)
    # A stock that trades too little is not ranked.
    thin = drops | {"S0": [replace(b, dollar_volume=1e6) for b in drops["S0"]]}
    floor = signal.model_copy(update={"min_dollar_volume": 2e7})
    context = FeatureContext(bars=Bars(thin))
    assert "S0" not in signed_targets(Bars(thin), names, floor, context)(DAYS[1])


# Against a second strategy ----------------------------------------------------------


def test_a_report_can_be_held_to_a_second_strategy(tmp_path: Path) -> None:
    def picks(select: str) -> dict:
        params = {"lookback_days": 40}
        return {"feature": "momentum", "params": params, "count": 3, "select": select}

    def pair(ours: str, theirs: str) -> Backtester:
        rival = strategy(tmp_path, theirs, signal=picks(theirs))
        found = strategy(tmp_path, ours, signal=picks(ours))
        return Backtester(found.lake, found.strategy, found.sha, found.bars, rival)

    winner = pair("top", "bottom")
    for report in (winner.train(), winner.validation()):
        rival = report.rival
        assert rival and rival.strategy == "bottom" and rival.beats_rival
        gap = report.scores.cagr.estimate - rival.cagr.estimate
        assert rival.excess_cagr.estimate == pytest.approx(gap) and gap > 0
        both = report.scores.beats_benchmark
        assert rival.beats_benchmark_and_rival == both
    loser = pair("bottom", "top").train()
    assert loser.rival and not loser.rival.beats_rival
    assert not loser.rival.beats_benchmark_and_rival
    # The rival's own score on those days is the one it was compared at.
    alone = strategy(tmp_path, "top", signal=picks("top")).train()
    assert loser.rival.cagr.estimate == pytest.approx(alone.scores.cagr.estimate)
    # It was looked at, so it is counted as one of its trials.
    assert list((winner.lake / "eval" / "trials" / "bottom").glob("*.json"))


def test_what_cannot_be_a_rival(tmp_path: Path) -> None:
    ours = strategy(tmp_path)
    grid = strategy(tmp_path, "many", grid=[{"count": 1}])
    with pytest.raises(ValueError, match="one fixed rule"):
        Backtester(ours.lake, ours.strategy, ours.sha, ours.bars, grid)
    early = SPLIT | {
        "train": {"start": "2019-02-01", "end": "2019-06-28"},
        "validation": {"start": "2019-07-01", "end": "2019-10-31"},
        "sealed": {"start": "2019-11-01", "end": "2019-12-31"},
    }
    sealed = strategy(tmp_path, "early", split=early)
    ours = Backtester(ours.lake, ours.strategy, ours.sha, ours.bars, sealed)
    with pytest.raises(ValueError, match="reaches into the sealed period"):
        ours.train()
    with pytest.raises(ValueError, match="with itself"):
        load_tester(tmp_path, tmp_path, "early", "early")
    for ids in (("../early", None), ("early", "../many")):
        with pytest.raises(ValueError, match="Not a strategy id"):
            load_tester(tmp_path, tmp_path, *ids)


# Looks taken elsewhere ------------------------------------------------------------


def test_looks_taken_elsewhere_count_and_spend_the_data(tmp_path: Path) -> None:
    runner = strategy(tmp_path)
    assert runner.train().scores.trials == 1
    batch = OutsideLooks(
        description="Synthetic: rules tried in a scratch script",
        tests=216,
        features=("momentum", "volatility"),
        start=date(2019, 12, 1),
        end=date(2021, 3, 1),
        source="a test",
    )
    record(runner.lake, batch)
    record(runner.lake, batch)  # the same batch is one
    again = runner.train()
    assert again.scores.trials == 217
    assert any("216 of the trials" in note for note in again.notes)
    sealed = Window(start=date(2021, 1, 4), end=date(2021, 6, 30))
    with pytest.raises(ValueError, match="already read for"):
        runner._refuse_spent(sealed)
    runner._refuse_spent(Window(start=date(2021, 3, 2), end=date(2021, 6, 30)))
    other = runner.research.signal.model_copy(update={"feature": "distance_from_high"})
    runner.research = Research.model_validate(
        runner.research.model_dump() | {"signal": other.model_dump()}
    )
    runner._refuse_spent(sealed)
