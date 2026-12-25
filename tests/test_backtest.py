"""The backtester on synthetic bars: costs, taxes, timing, splits and trials."""

import hashlib
import json
import math
import random
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from quantflux_exec.models import load_strategies
from quantflux_research.backtest import (
    Backtester,
    BacktestReport,
    Costs,
    Signal,
    Taxes,
    Window,
    deflated_sharpe,
    freeze,
    load_strategy,
    rebalance_days,
    signal_targets,
    simulate,
    trading_days,
)
from quantflux_research.features import Bar, Bars, FeatureContext, momentum
from quantflux_research.trading_costs import trading_costs

COSTS = Costs(slippage_bps=5)
# A stock trading $1bn a day at $1,000 a share: 5 bps, and the table's high top row.
RATE = (5 + 7.4) / 10_000
TAXES = Taxes(short_term_rate=0.4, long_term_rate=0.2)


def weekdays(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def path(days: list[date], prices: list[float]) -> list[Bar]:
    return [
        Bar(day=d, close=p, raw_close=1000, dollar_volume=1e9)
        for d, p in zip(days, prices, strict=True)
    ]


def hold(symbol: str):
    return lambda day: {symbol: 1.0}


def test_round_trip_costs_on_a_flat_price() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 17))
    bars = Bars({"AAA": path(days, [10.0] * len(days))})
    series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, TAXES, "high")
    rate = RATE
    equity = math.prod(1 + r for r in series.returns)
    bought = 1 / (1 + rate)  # the buy and its cost together spend the cash
    assert equity == pytest.approx(bought * (1 - rate))
    assert series.costs == pytest.approx(2 * bought * rate)
    assert series.taxes == 0


def test_fill_is_at_the_next_close() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 10))
    prices = [10.0, 20.0, 20.0, 20.0, 20.0]
    bars = Bars({"AAA": path(days, prices)})
    no_tax = Taxes(short_term_rate=0, long_term_rate=0)
    series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, no_tax, "high")
    # Decided at Monday's close, filled at Tuesday's: the jump is not captured.
    equity = math.prod(1 + r for r in series.returns)
    assert equity == pytest.approx((1 - RATE) / (1 + RATE))


def test_short_and_long_term_gains_are_taxed_at_their_rates() -> None:
    for years, rate in ((0, 0.4), (2, 0.2)):
        days = weekdays(date(2020, 1, 6), date(2020 + years, 6, 30))
        prices = [10.0] * (len(days) - 1) + [11.0]
        bars = Bars({"AAA": path(days, prices)})
        series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, TAXES, "high")
        gain = 0.1 / (1 + RATE)
        assert series.taxes == pytest.approx(gain * rate)


def test_losses_carry_forward() -> None:
    days = weekdays(date(2020, 12, 1), date(2021, 3, 31))
    switch = days.index(date(2020, 12, 15))
    prices = [10.0] * len(days)
    prices[switch:] = [8.0] * (len(days) - switch)
    end_of_year = days.index(date(2020, 12, 31))
    prices[end_of_year + 1 :] = [9.0] * (len(days) - end_of_year - 1)

    def decide(day: date) -> dict[str, float]:
        return {} if day == date(2020, 12, 29) else {"AAA": 1.0}

    decisions = {days[0], date(2020, 12, 29), date(2021, 1, 4)}
    bars = Bars({"AAA": path(days, prices)})
    series = simulate(bars, days, decide, decisions, COSTS, TAXES, "high")
    # The 2020 loss (sold at 8) offsets the 2021 gain (8 to 9), so no tax is due.
    assert series.taxes == pytest.approx(0, abs=1e-6)


def test_delisted_names_are_sold_at_their_last_close() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 31))
    bars = Bars(
        {"AAA": path(days[:5], [10.0] * 5), "SPY": path(days, [1.0] * len(days))}
    )
    series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, TAXES, "high")
    assert any("AAA has no known return after" in note for note in series.notes)
    assert math.prod(1 + r for r in series.returns) < 1


NEW = Bar(day=date(2020, 1, 1), close=1.0, raw_close=50, dollar_volume=1e9)


def test_a_ticker_that_comes_back_pays_no_return_across_the_gap() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 3, 6))
    old = [
        Bar(day=d, close=p, raw_close=9, dollar_volume=1e9, series=days[0])
        for d, p in zip(days, (1.0, 1.0, 0.9), strict=False)
    ]
    # Another security under the ticker, whose own index starts at 1 again.
    new = [
        replace(NEW, day=d, close=1.0 + i, series=days[30])
        for i, d in enumerate(days[30:])
    ]
    bars = Bars({"AAA": old + new, "SPY": path(days, [1.0] * len(days))})
    assert bars.series_end("AAA", days[1]) == days[2]
    assert bars.series_end("AAA", days[20]) == days[2]
    assert bars.series_end("AAA", days[31]) == days[-1]
    assert bars.series_end("AAA", date(2019, 1, 1)) is None
    assert bars.tail("AAA", days[31], 5) == new[:2]
    momentum_1 = momentum(FeatureContext(bars=bars), {"lookback_days": 2})
    assert momentum_1("AAA", days[2]) == pytest.approx(-0.1)
    assert momentum_1("AAA", days[31]) is None
    assert momentum_1("AAA", days[32]) == pytest.approx(2.0)
    series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, TAXES, "high")
    # Bought at day 1's close, sold at the old series' last: -10%, never +9,900%.
    assert math.prod(1 + r for r in series.returns) == pytest.approx(0.9, abs=0.004)
    assert any("AAA has no known return after" in note for note in series.notes)
    # A ticker taken over the next day pays nothing across the change either.
    taken = [replace(NEW, day=days[3], close=50.0, series=days[3])]
    swapped = Bars({"AAA": old + taken, "SPY": path(days, [1.0] * len(days))})
    series = simulate(swapped, days[:5], hold("AAA"), {days[0]}, COSTS, TAXES, "high")
    assert math.prod(1 + r for r in series.returns) == pytest.approx(0.9, abs=0.004)


def test_a_stock_with_no_known_cost_is_never_picked_or_bought() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 31))
    known = path(days, [10.0 + n for n in range(len(days))])
    # The best name by far, whose trailing dollar volume is known from day 12 on.
    late = [
        replace(b, close=10.0 * 2**n, dollar_volume=1e9 if n >= 12 else None)
        for n, b in enumerate(known)
    ]
    bars = Bars({"AAA": known, "NEW": late})
    series = simulate(bars, days[:10], hold("NEW"), {days[0]}, COSTS, TAXES, "low")
    assert set(series.returns) == {0.0} and series.turnover == 0
    signal = Signal(feature="momentum", params={"lookback_days": 2}, count=1)
    context = FeatureContext(bars=bars)
    names = frozenset({"AAA", "NEW"})
    picks = signal_targets(bars, names, signal, context, known_cost_only=True)
    assert picks(days[11]) == {"AAA": 1.0} and picks(days[12]) == {"NEW": 1.0}


def test_a_thin_stock_costs_more_and_a_sale_pays_its_last_known_cost() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 31))
    thin = [replace(b, dollar_volume=100_000) for b in path(days[:5], [10.0] * 5)]
    bars = Bars({"AAA": thin, "SPY": path(days, [1.0] * len(days))})
    made = {}
    for level, bps in (("low", 49.6), ("middle", 74.95), ("high", 149.9)):
        series = simulate(bars, days, hold("AAA"), {days[0]}, COSTS, TAXES, level)
        rate = (5 + bps) / 10_000
        made[level] = math.prod(1 + r for r in series.returns)
        assert made[level] == pytest.approx((1 - rate) / (1 + rate))
    assert made["high"] < made["middle"] < made["low"]


def test_features_never_see_later_bars() -> None:
    days = weekdays(date(2020, 1, 1), date(2020, 12, 31))
    prices = [100 + i for i in range(len(days))]
    context = FeatureContext(bars=Bars({"AAA": path(days, prices)}))
    later = list(prices)
    later[200:] = [1.0] * (len(days) - 200)
    altered = FeatureContext(bars=Bars({"AAA": path(days, later)}))
    feature = momentum(context, {"lookback_days": 20})
    other = momentum(altered, {"lookback_days": 20})
    assert feature("AAA", days[150]) == other("AAA", days[150])
    assert feature("AAA", days[5]) is None
    assert feature("AAA", date(2020, 1, 4)) is None  # a Saturday has no close


def test_rebalance_days() -> None:
    days = weekdays(date(2020, 1, 1), date(2020, 3, 31))
    assert sorted(rebalance_days(days, "monthly")) == [
        date(2020, 1, 31),
        date(2020, 2, 28),
        date(2020, 3, 31),
    ]
    assert len(rebalance_days(days, "weekly")) == 14
    assert rebalance_days(days, "daily") == set(days)


def test_deflated_sharpe_falls_with_trials() -> None:
    rng = random.Random(1)
    returns = [0.0008 + rng.gauss(0, 0.01) for _ in range(750)]
    one, many = deflated_sharpe(returns, 1), deflated_sharpe(returns, 100)
    assert 0 < many < one < 1
    assert deflated_sharpe([0.0] * 10, 5) == 0


def universe_bars() -> Bars:
    """Five names with different drifts, plus the benchmark, 2012 to 2026."""
    rng = random.Random(7)
    days = weekdays(date(2012, 1, 2), date(2026, 6, 30))
    series = {}
    for symbol, drift in (
        ("SPY", 0.0003),
        ("AAA", 0.0009),
        ("BBB", 0.0006),
        ("CCC", 0.0),
        ("DDD", -0.0004),
        ("EEE", 0.0002),
    ):
        price, bars = 100.0, []
        for day in days:
            price *= 1 + drift + rng.gauss(0, 0.012)
            bars.append(Bar(day=day, close=price, raw_close=100, dollar_volume=1e9))
        series[symbol] = bars
    return Bars(series)


STRATEGY = {
    "id": "synthetic-momentum",
    "asset_classes": ["stock"],
    "universe": ["AAA", "BBB", "CCC", "DDD", "EEE"],
    "research": {
        "hypothesis": "Past winners keep winning over the next month.",
        "benchmark": "SPY",
        "signal": {
            "feature": "momentum",
            "params": {"lookback_days": 126, "skip_days": 21},
            "count": 2,
        },
        "grid": [{"count": 1}, {"params": {"lookback_days": 252}}],
        "rebalance": "monthly",
        "costs": {"slippage_bps": 5},
        "taxes": {"short_term_rate": 0.37, "long_term_rate": 0.2},
        "split": {
            "train": {"start": "2013-01-01", "end": "2020-12-31"},
            "validation": {"start": "2021-01-01", "end": "2023-12-31"},
            "sealed": {"start": "2024-01-01", "end": "2026-06-30"},
        },
    },
}


def write_strategy(directory: Path, data: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{data['id']}.yaml"
    target.write_text(yaml.safe_dump(data))
    return target


def make_tester(tmp_path: Path, data: dict = STRATEGY) -> Backtester:
    strategy, sha = load_strategy(write_strategy(tmp_path / "strategies", data))
    return Backtester(tmp_path / "lake", strategy, sha, universe_bars())


def test_exec_reads_the_same_strategy_file(tmp_path: Path) -> None:
    write_strategy(tmp_path / "strategies", STRATEGY)
    loaded = load_strategies(tmp_path / "strategies")["synthetic-momentum"]
    assert loaded.research is not None


def test_train_and_walk_forward(tmp_path: Path) -> None:
    runner = make_tester(tmp_path)
    train = runner.train()
    assert len(train.variants) == 3 and train.scores.trials == 3
    for variant in train.variants:
        assert (
            variant.scores.cagr.low
            <= variant.scores.cagr.estimate
            <= variant.scores.cagr.high
        )
        assert variant.scores.costs > 0 and variant.scores.taxes > 0
    validation = runner.validation()
    assert [fold.year for fold in validation.folds] == [2021, 2022, 2023]
    assert validation.scores.trials == 3  # the same variants, counted once
    assert validation.start == date(2021, 1, 1)
    assert validation.scores.days == len(
        trading_days(
            universe_bars(),
            "SPY",
            Window(start=date(2021, 1, 1), end=date(2023, 12, 31)),
        )
    )
    changed = dict(STRATEGY, research={**STRATEGY["research"], "grid": [{"count": 3}]})
    assert make_tester(tmp_path, changed).train().scores.trials == 5


def test_every_report_gives_all_three_costs_and_is_judged_under_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check(report: BacktestReport, level: str) -> None:
        costs = report.by_cost
        assert costs is not None and report.judged_under == level
        assert report.scores == getattr(costs, level)
        assert costs.low.costs < costs.middle.costs < costs.high.costs
        assert costs.low.cagr.estimate > costs.high.cagr.estimate
        assert costs.low.benchmark_cagr.estimate > costs.high.benchmark_cagr.estimate
        assert costs.low.trials == costs.high.trials == 3  # one trial, not three
        assert "ASSUMPTION" in report.method and level in report.method

    runner = make_tester(tmp_path)
    check(runner.train(), "high")
    check(runner.validation(), "high")
    assert len(recorded(runner)) == 6  # three variants on each window's dates
    owner = trading_costs().model_copy(update={"judge_under": "low"})
    monkeypatch.setattr("quantflux_research.backtest.trading_costs", lambda: owner)
    check(make_tester(tmp_path).train(), "low")


def test_the_old_spread_setting_is_named_as_unused(tmp_path: Path) -> None:
    costs = {"slippage_bps": 5, "default_half_spread_bps": 0}
    data = dict(STRATEGY, research={**STRATEGY["research"], "costs": costs})
    old, new = make_tester(tmp_path, data).train(), make_tester(tmp_path).train()
    assert any("default_half_spread_bps" in note for note in old.notes)
    assert old.scores.costs == new.scores.costs


def test_a_benchmark_with_no_known_cost_refuses(tmp_path: Path) -> None:
    runner = make_tester(tmp_path)
    spy = [replace(b, dollar_volume=None) for b in runner.bars.upto("SPY", date.max)]
    others = {s: runner.bars.upto(s, date.max) for s in runner.strategy.universe}
    runner.bars = Bars({**others, "SPY": spy})
    with pytest.raises(ValueError, match="cost is not known"):
        runner.train()


def test_walk_forward_within_one_year(tmp_path: Path) -> None:
    split = {
        "train": {"start": "2021-01-04", "end": "2021-06-30"},
        "validation": {"start": "2021-07-01", "end": "2021-12-31"},
        "sealed": {"start": "2022-01-03", "end": "2022-06-30"},
    }
    data = dict(STRATEGY, research={**STRATEGY["research"], "split": split})
    validation = make_tester(tmp_path, data).validation()
    assert [fold.year for fold in validation.folds] == [2021]
    assert validation.start == date(2021, 7, 1)


def test_sealed_is_frozen_then_scored_once(tmp_path: Path) -> None:
    runner = make_tester(tmp_path)
    with pytest.raises(ValueError, match="not frozen"):
        runner.sealed()
    freeze(tmp_path / "lake", runner.strategy.id, runner.sha)
    freeze(tmp_path / "lake", runner.strategy.id, runner.sha)
    sums = (tmp_path / "lake" / "eval" / "sealed" / "SHA256SUMS").read_text()
    assert sums.count(runner.sha) == 1
    edited = dict(STRATEGY, research={**STRATEGY["research"], "trials_before": 4})
    with pytest.raises(ValueError, match="not frozen"):
        make_tester(tmp_path, edited).sealed()
    report = make_tester(tmp_path).sealed()
    assert report.window == "sealed" and report.start == date(2024, 1, 1)
    assert (
        tmp_path / "lake" / "eval" / "sealed" / "scores" / "synthetic-momentum.json"
    ).exists()
    with pytest.raises(ValueError, match="already scored"):
        make_tester(tmp_path).sealed()


# Three short splits, so a test can score several strategies. LATER's sealed
# window starts the day after SPENT's ends; EARLIER shares no day with either.
SPENT = {
    "train": {"start": "2021-01-04", "end": "2021-06-30"},
    "validation": {"start": "2021-07-01", "end": "2021-12-31"},
    "sealed": {"start": "2022-01-03", "end": "2022-06-30"},
}
LATER = {**SPENT, "sealed": {"start": "2022-07-01", "end": "2022-12-30"}}
EARLIER = {
    "train": {"start": "2018-01-02", "end": "2018-06-29"},
    "validation": {"start": "2018-07-02", "end": "2018-12-31"},
    "sealed": {"start": "2019-01-02", "end": "2019-06-28"},
}


def named(tmp_path: Path, name: str, split: dict = SPENT, **fields) -> Backtester:
    """The same strategy under another name: STRATEGY's three variants, frozen."""
    research = {**STRATEGY["research"], "split": split}
    runner = make_tester(
        tmp_path, {**STRATEGY, "id": name, **fields} | {"research": research}
    )
    freeze(runner.lake, runner.strategy.id, runner.sha)
    return runner


def recorded(runner: Backtester) -> list[Path]:
    return sorted(p for p in runner.eval.rglob("*") if p.is_file())


def test_a_new_name_does_not_unseal_scored_data(tmp_path: Path) -> None:
    first = named(tmp_path, "first")
    first.sealed()
    one_day = {**SPENT, "sealed": {"start": "2022-06-30", "end": "2022-12-30"}}
    for runner in (
        named(tmp_path, "renamed"),
        named(tmp_path, "one-shared-symbol", universe=["AAA", "SPY"]),
        named(tmp_path, "one-shared-day", one_day),
    ):
        before = recorded(runner)
        with pytest.raises(ValueError, match="already scored") as refusal:
            runner.sealed()
        # It names the earlier score and what to do instead.
        assert "first (2022-01-03..2022-06-30)" in str(refusal.value)
        assert "wait for data after 2022-06-30" in str(refusal.value)
        assert "does not overlap" in str(refusal.value)
        assert recorded(runner) == before  # refused before anything ran
    scores = first.eval / "sealed" / "scores"
    record = json.loads((scores / "first.json").read_text())
    assert (record["start"], record["end"]) == ("2022-01-03", "2022-06-30")
    assert record["universe"] == ["AAA", "BBB", "CCC", "DDD", "EEE"]


def test_sealed_data_nobody_scored_is_allowed(tmp_path: Path) -> None:
    named(tmp_path, "first", universe=["AAA", "BBB", "CCC"]).sealed()
    # The day after the scored window, on the same symbols.
    later = named(tmp_path, "later", LATER, universe=["AAA", "BBB", "CCC"]).sealed()
    assert later.start == date(2022, 7, 1)
    # The scored window, on symbols that were not in it.
    others = named(tmp_path, "others", universe=["DDD", "EEE"]).sealed()
    assert others.start == date(2022, 1, 3)
    # Both chose their variant on dates the first had already searched.
    assert (later.scores.trials, others.scores.trials) == (6, 9)
    # The one-score rule still holds for a strategy whose window moves on.
    with pytest.raises(ValueError, match="failed strategy is retired"):
        named(tmp_path, "first", EARLIER).sealed()


def test_trials_add_up_across_strategies(tmp_path: Path) -> None:
    first = named(tmp_path, "first").train()
    renamed = named(tmp_path, "renamed").train()
    assert (first.scores.trials, renamed.scores.trials) == (3, 6)
    # The same returns, deflated for the tries the old name had already made.
    assert renamed.scores.sharpe == first.scores.sharpe
    assert renamed.scores.deflated_sharpe < first.scores.deflated_sharpe
    # Each variant is counted once, whichever window it runs on.
    assert named(tmp_path, "first").validation().scores.trials == 6
    # Trials on dates that share no day are not counted, either way.
    assert named(tmp_path, "earlier", EARLIER).train().scores.trials == 3
    assert named(tmp_path, "renamed").train().scores.trials == 6


def test_records_from_the_older_layout_still_count(tmp_path: Path) -> None:
    # A trial was a file named by its key and holding only the signal; a sealed
    # score was the report without its universe.
    runner = named(tmp_path, "older")
    trials = runner.eval / "trials" / "older"
    trials.mkdir(parents=True)
    for signal in runner.research.variants():
        body = signal.model_dump_json()
        key = hashlib.sha256((runner.sha + body).encode()).hexdigest()
        (trials / key).write_text(body)
    older = {path: path.read_bytes() for path in trials.iterdir()}

    # Without dates they count for every window, and the report says so.
    report = named(tmp_path, "earlier", EARLIER).train()
    assert report.scores.trials == 6
    assert [n for n in report.notes if "whatever dates they ran on: 3" in n]
    # The same file run again is the same three trials, not three more.
    report = runner.sealed()
    assert report.scores.trials == 3
    assert not [n for n in report.notes if "whatever dates" in n]

    # A score that names no universe is taken to cover every symbol.
    score = runner.eval / "sealed" / "scores" / "older.json"
    record = json.loads(score.read_text())
    del record["universe"]
    score.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="names no universe"):
        named(tmp_path, "other-symbols", universe=["SPY"]).sealed()
    assert named(tmp_path, "later", LATER).sealed().scores.trials == 6
    assert {path: path.read_bytes() for path in older} == older  # never rewritten


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"asset_classes": ["stock", "crypto"]}, "refuse"),
        ({"asset_classes": ["option"]}, "refuse"),
    ],
)
def test_unmodelled_costs_refuse(tmp_path: Path, change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_strategy(write_strategy(tmp_path, {**STRATEGY, **change}))


@pytest.mark.parametrize(
    "research",
    [
        {"costs": {"slippage_bps": 1}},
        {"signal": {"feature": "astrology", "count": 1}},
        {
            "split": {
                **STRATEGY["research"]["split"],
                "sealed": {"start": "2023-06-01", "end": "2026-06-30"},
            }
        },
        {"grid": [{"count": 0}]},
    ],
)
def test_research_section_is_checked(tmp_path: Path, research: dict) -> None:
    data = {**STRATEGY, "research": {**STRATEGY["research"], **research}}
    with pytest.raises(ValueError):
        load_strategy(write_strategy(tmp_path, data))


def test_a_feature_that_reads_the_future_is_refused(monkeypatch) -> None:
    from quantflux_research import features
    from quantflux_research.backtest import Signal, check_lookahead

    def peeking(context, params):
        def value(symbol, day):
            bars = context.bars.upto(symbol, date(2100, 1, 1))
            return bars[-1].close if bars else None

        return value

    monkeypatch.setitem(features.FEATURES, "peeking", peeking)
    days = weekdays(date(2020, 1, 1), date(2020, 6, 30))
    bars = Bars({"AAA": path(days, [100 + i for i in range(len(days))])})
    context = FeatureContext(bars=bars)
    universe = frozenset({"AAA"})
    with pytest.raises(ValueError, match="look-ahead"):
        check_lookahead(
            bars, universe, Signal(feature="peeking", count=1), context, days
        )
    honest = Signal(feature="momentum", params={"lookback_days": 20}, count=1)
    check_lookahead(bars, universe, honest, context, days)


def embargoed(tmp_path: Path, days: int | None) -> Backtester:
    split = dict(STRATEGY["research"]["split"])
    if days is not None:
        split["embargo_days"] = days
    return make_tester(
        tmp_path, dict(STRATEGY, research={**STRATEGY["research"], "split": split})
    )


def test_embargo_ends_the_selection_history_early(tmp_path: Path, monkeypatch) -> None:
    start = date(2013, 1, 1)
    eve = date(2020, 12, 31)  # a Thursday, the last trading day before the fold
    for days in (None, 0):
        runner = embargoed(tmp_path, days)
        # No embargo: the history is the window it always was, trading day or not.
        assert runner.history(eve) == Window(start=start, end=eve)
        saturday = date(2021, 1, 2)
        assert runner.history(saturday) == Window(start=start, end=saturday)
        assert "Embargo" not in runner.train().method
    # One trading day dropped: Wednesday. Five: the Thursday a week before,
    # the weekend not counting. From a Saturday the count starts at Friday.
    assert embargoed(tmp_path, 1).history(eve).end == date(2020, 12, 30)
    assert embargoed(tmp_path, 5).history(eve).end == date(2020, 12, 24)
    assert embargoed(tmp_path, 1).history(date(2021, 1, 2)).end == date(2020, 12, 31)
    with pytest.raises(ValueError, match="embargo leaves no history"):
        embargoed(tmp_path, 5).history(date(2012, 1, 5))
    with pytest.raises(ValueError):
        embargoed(tmp_path, -1)

    runner = embargoed(tmp_path, 5)
    windows: list[Window] = []
    run = Backtester._run

    def spy(self, signal, window, *costs, **start):
        windows.append(window)
        return run(self, signal, window, *costs, **start)

    monkeypatch.setattr(Backtester, "_run", spy)
    report = runner.validation()
    assert "ends 5 trading days before" in report.method
    histories = sorted({w.end for w in windows if w.start == start})
    # Each validation year's variant is chosen on bars up to five trading days
    # before that year's first day; the scored folds themselves are whole.
    assert histories == [date(2020, 12, 24), date(2021, 12, 24), date(2022, 12, 23)]
    scored = sorted({(w.start, w.end) for w in windows if w.start != start})
    assert scored == [
        (date(year, 1, 1), date(year, 12, 31)) for year in (2021, 2022, 2023)
    ]
    windows.clear()
    freeze(tmp_path / "lake", runner.strategy.id, runner.sha)
    runner.sealed()
    # Validation's last trading day is Friday 2023-12-29; dropping it and the
    # four before it (every weekday trades here, Christmas included) leaves
    # the 22nd.
    assert {w.end for w in windows if w.start == start} == {date(2023, 12, 22)}
