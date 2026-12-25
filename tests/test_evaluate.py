"""The signal evaluator on synthetic bars: known answers, noise, a planted
signal, point-in-time universe, look-ahead and sealed refusals, delistings."""

import asyncio
import json
import math
import random
import statistics
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
import yaml
from eval_fixtures import Row, market_rows, path, weekdays, write_mart
from mcp.shared.memory import create_connected_server_and_client_session

from quantflux_research import evaluate as ev
from quantflux_research import features
from quantflux_research.backtest import (
    Window,
    check_feature_lookahead,
    load_strategy,
)
from quantflux_research.features import Bar, Bars, FeatureContext, close_of
from quantflux_research.server import create_server

DAYS = weekdays(date(2020, 1, 1), date(2021, 6, 30))


def test_ranks_correlation_and_quantiles() -> None:
    assert ev.ranks([10.0, 30.0, 20.0, 30.0]) == [1.0, 3.5, 2.0, 3.5]
    assert ev.spearman([1.0, 2.0, 3.0, 4.0], [4.0, 3.0, 2.0, 1.0]) == pytest.approx(-1)
    # Ranks 1,2,3,4 against 2,1,3,4: 1 - 6 x 2 / (4 x 15) = 0.8.
    assert ev.spearman([1.0, 2.0, 3.0, 4.0], [0.2, 0.1, 0.3, 0.4]) == pytest.approx(0.8)
    assert ev.spearman([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
    assert ev.spearman([1.0], [1.0]) is None
    assert ev.buckets([float(v) for v in range(10)], 5) == [
        0,
        0,
        1,
        1,
        2,
        2,
        3,
        3,
        4,
        4,
    ]
    assert ev.buckets([5.0, 5.0, 5.0, 9.0], 2) == [0, 0, 0, 1]  # ties stay together


def known_market() -> ev.Market:
    """Four names, eight days, two decision days, all computable by hand.

    Day 2: momentum over two days is 10, 20, 30, 40% for A to D. Bought at day
    3's close and held two days they return 4, 3, 2, 1%: IC -1. The bottom half
    (A, B) averages 3.5%, the top 1.5%, the universe 2.5%: spread -2%.
    Day 3: momentum is 0, 1/99, 2/98, 3/97, rising A to D. From day 4 to day 6
    they return 2, 1, 3, 4%: IC 0.8, bottom half 1.5%, top 3.5%, spread +2%.
    """
    days = weekdays(date(2020, 1, 6), date(2020, 1, 15))
    prices = {
        "A": [100, 100, 110, 100, 100, 104, 102, 100],
        "B": [100, 99, 120, 100, 100, 103, 101, 100],
        "C": [100, 98, 130, 100, 100, 102, 103, 100],
        "D": [100, 97, 140, 100, 100, 101, 104, 100],
    }
    bars = Bars({s: path(days, [float(p) for p in ps]) for s, ps in prices.items()})
    decisions = [days[2], days[3]]
    rule = ev.ListedUniverse(symbols=("A", "B", "C", "D"))
    return ev.Market(days, decisions, ev.listed_members(bars, decisions, rule), bars)


def known_spec(**changes) -> ev.Spec:
    data = {
        "variants": (ev.Variant(feature="momentum", params={"lookback_days": 2}),),
        "universe": ev.ListedUniverse(symbols=("A", "B", "C", "D")),
        "window": Window(start=date(2020, 1, 6), end=date(2020, 1, 15)),
        "rebalance": "daily",
        "horizons": (2,),
        "quantiles": 2,
        **changes,
    }
    return ev.Spec(**data)


def test_known_answer_ic_and_spread(tmp_path: Path, monkeypatch) -> None:
    market = known_market()
    (few,) = ev.evaluate(market, known_spec(), tmp_path).variants[0].horizons
    # Two days pool too few licensed rows to report anything but counts.
    assert few.days == 2 and few.ic is None and not few.quantile_excess_return
    assert few.verdict == "insufficient_data"
    monkeypatch.setattr(ev, "MIN_DAYS", 2)
    context = FeatureContext(bars=market.bars)
    feature = features.momentum(context, {"lookback_days": 2})
    day = market.decisions[0]
    scored = ev.score_day(feature, day, ("A", "B", "C", "D"), 2)
    assert scored.values == pytest.approx((0.1, 0.2, 0.3, 0.4))
    assert scored.buckets == (0, 0, 1, 1)
    returns, stopped = ev.forward_returns(
        market.bars, scored.symbols, market.calendar[3], market.calendar[5]
    )
    assert returns == pytest.approx([0.04, 0.03, 0.02, 0.01]) and stopped == 0
    stats = ev.day_stats(scored, returns, stopped)
    assert stats is not None and stats.ic == pytest.approx(-1)
    assert stats.excess == pytest.approx((0.01, -0.01))
    assert stats.spread == pytest.approx(-0.02)

    report = ev.evaluate(market, known_spec(), tmp_path)
    (variant,) = report.variants
    (result,) = variant.horizons
    assert result.days == 2 and result.days_unscored == 0
    assert result.ic is not None and result.ic.estimate == pytest.approx(-0.1)
    assert result.spread is not None
    assert result.spread.estimate == pytest.approx(0, abs=1e-12)
    assert [q.estimate for q in result.quantile_excess_return] == pytest.approx(
        [0, 0], abs=1e-12
    )
    assert result.ic_by_year == [
        ev.YearIC(year=2020, days=2, mean_ic=result.ic.estimate)
    ]
    assert result.ic_positive_share == 0.5
    # Two days cannot carry an interval, whatever the p-value says.
    assert result.verdict == "insufficient_data"
    assert variant.names_per_day == 4 and variant.coverage == 1
    # The halves keep their names between the two days, in the same order.
    assert variant.persistence.pairs == 1
    assert report.tests_counted == 1 and report.variants_tried == 1
    assert "enter at the next close" in report.method
    assert "a block covers the horizon" in report.method


def test_a_window_running_past_the_end_is_not_scored(tmp_path: Path) -> None:
    market = known_market()
    # Day 3's entry is day 4, and four more days would end on a day that is
    # not in the calendar. Day 2's window ends on the calendar's last day,
    # where every name returned the same, so no rank correlation exists.
    report = ev.evaluate(market, known_spec(horizons=(4,)), tmp_path)
    (result,) = report.variants[0].horizons
    assert result.days == 0 and result.days_window_past_end == 1
    assert result.days_unscored == 1
    assert result.ic is None and result.verdict == "insufficient_data"


def test_a_delisted_name_keeps_its_last_close() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 17))
    bars = Bars(
        {
            "GONE": path(days[:4], [10.0, 10.0, 10.0, 8.0]),
            "STAY": path(days, [10.0] * 9 + [11.0]),
            "LATE": path(days[2:], [10.0] * 8),
        }
    )
    # Bought at day 2's close of 10; its last close, 8, stands in at the exit.
    returns, stopped = ev.forward_returns(bars, ("GONE", "STAY"), days[2], days[9])
    assert returns == pytest.approx([-0.2, 0.1]) and stopped == 1
    # Gone before the entry day: held at its last close, a return of zero.
    returns, stopped = ev.forward_returns(bars, ("GONE",), days[5], days[9])
    assert returns == [0.0] and stopped == 1
    with pytest.raises(ValueError, match="no bar by"):
        ev.forward_returns(bars, ("LATE",), days[0], days[9])
    # The ticker came back as another security: the first one's holder kept 8.
    back = Bar(day=days[8], close=900.0, series=days[8])
    again = Bars({"GONE": [*path(days[:4], [10.0, 10.0, 10.0, 8.0]), back]})
    returns, stopped = ev.forward_returns(again, ("GONE",), days[2], days[9])
    assert returns == pytest.approx([-0.2]) and stopped == 1


def test_delisted_names_are_counted_not_dropped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ev, "MIN_DAYS", 2)
    market = known_market()
    days = market.calendar
    series = {s: market.bars.upto(s, days[-1]) for s in "ABC"}
    series["D"] = market.bars.upto("D", days[4])  # stops inside both windows
    cut = ev.Market(days, market.decisions, market.universe, Bars(series))
    report = ev.evaluate(cut, known_spec(), tmp_path)
    (result,) = report.variants[0].horizons
    assert result.days == 2 and result.priced_at_last_close == 2
    assert report.variants[0].names_per_day == 4


def test_days_with_too_few_names_or_one_value_are_unscored(tmp_path: Path) -> None:
    market = known_market()
    report = ev.evaluate(market, known_spec(quantiles=3), tmp_path)
    (result,) = report.variants[0].horizons
    assert result.days == 0 and result.days_unscored == 2  # 4 names, 6 needed
    flat = Bars({s: path(market.calendar, [10.0] * 8) for s in "ABCD"})
    same = ev.Market(market.calendar, market.decisions, market.universe, flat)
    scored = ev.score_day(
        features.momentum(FeatureContext(bars=flat), {"lookback_days": 2}),
        market.decisions[0],
        ("A", "B", "C", "D"),
        2,
    )
    assert scored.buckets is None  # every name tied: the bottom half is empty
    result = ev.evaluate_horizon(same, [scored], 2, 1)
    assert result.days == 0 and result.days_unscored == 1


def test_blocks_cover_the_horizon() -> None:
    assert ev.block_periods(63, 5) == 13  # weekly: 13 weeks cover 63 days
    assert ev.block_periods(5, 5) == 5  # never under 21 trading days
    assert ev.block_periods(5, 1) == 21
    assert ev.block_periods(63, 21) == 3
    assert ev.block_periods(5, 300) == 1
    days = weekdays(date(2020, 1, 1), date(2020, 3, 31))
    assert ev.spacing(days, days[4::5]) == 5
    assert ev.spacing(days, days[:1]) == 1
    means = ev.bootstrap_means([[1.0, 2.0, 3.0, 4.0, 5.0], [2.0] * 5], 2)
    assert all(1 <= m <= 5 for m in means[0]) and set(means[1]) == {2.0}
    assert ev.p_value(0.0, [0.0, 0.0], 5) == 1 and ev.p_value(0.1, [0.1] * 2, 5) == 0
    # Student's t: 2.228 is the two-sided 5% point at 10 degrees of freedom,
    # 12.706 at one, and with many it is the normal's 1.96.
    assert ev.p_value(2.228, [-1.0, 1.0], 10) == pytest.approx(0.05, abs=1e-4)
    assert ev.p_value(-12.706, [-1.0, 1.0], 1) == pytest.approx(0.05, abs=1e-4)
    assert ev.p_value(1.96, [-1.0, 1.0], 100_000) == pytest.approx(0.05, abs=1e-4)
    assert ev.p_value(0.5, [-1.0, 1.0], 3) == pytest.approx(0.6514, abs=1e-3)
    assert ev.incomplete_beta(2, 3, 0) == 0 and ev.incomplete_beta(2, 3, 1) == 1
    assert ev.incomplete_beta(2, 3, 0.5) == pytest.approx(0.6875)


# --- The liquidity universe -------------------------------------------------


def universe_rows(days: list[date]) -> list[Row]:
    rows = []
    for day in days:
        rows += [
            Row("BIG", day, 10.0, raw_close=50.0, volume=9000.0),
            Row("MID", day, 10.0, raw_close=50.0, volume=5000.0),
            Row("LOW", day, 10.0, raw_close=50.0, volume=1000.0),
            Row("PENNY", day, 10.0, raw_close=2.0, volume=1e9),
        ]
    rows += [Row("NEW", day, 10.0, raw_close=50.0, volume=1e8) for day in days[-3:]]
    # Trades heavily, then stops after the tenth day: delisted.
    rows += [Row("GONE", day, 10.0, raw_close=50.0, volume=8000.0) for day in days[:10]]
    return rows


def members(warehouse: Path, days: list[date], **rule) -> dict[date, ev.DayUniverse]:
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        return ev.liquid_members(
            connection, days, ev.LiquidUniverse(lookback_bars=5, **rule)
        )


def test_liquid_universe_ranks_what_was_known(tmp_path: Path) -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 31))
    warehouse = write_mart(tmp_path, universe_rows(days))
    found = members(warehouse, [days[2], days[9], days[-1]], top=2, min_price=5)
    early = found[days[2]]
    # Nobody has five bars on the third day; everyone is counted as left out.
    assert early.members == () and early.traded == 5 and early.short_history == 5
    middle = found[days[9]]
    assert middle.members == ("BIG", "GONE")  # the delisted name while it traded
    assert middle.traded == 5 and middle.below_min_price == 1
    assert middle.short_history == 0 and middle.eligible == 4
    last = found[days[-1]]
    assert last.members == ("BIG", "MID")  # GONE left; NEW has three bars
    assert last.traded == 5 and last.short_history == 1 and last.below_min_price == 1
    assert members(warehouse, [days[-1]], top=9, min_price=0)[days[-1]].members == (
        "BIG",
        "LOW",
        "MID",
        "PENNY",
    )
    assert members(warehouse, [], top=2) == {}
    weekend = date(2020, 1, 11)
    assert members(warehouse, [weekend], top=2)[weekend].traded == 0


def test_a_ticker_that_comes_back_starts_its_history_again(tmp_path: Path) -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 3, 31))
    rows = [Row("STAY", day, 1.0) for day in days]
    rows += [Row("BACK", day, 1.0, volume=9e9) for day in days[:10]]
    rows += [Row("BACK", day, 1.0, volume=9e9, series=days[40]) for day in days[40:]]
    warehouse = write_mart(tmp_path, rows)
    rule = ev.LiquidUniverse(top=5, lookback_bars=5)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        found = ev.liquid_members(connection, [days[9], days[42], days[44]], rule)
        bars = ev.read_bars(connection, {"BACK"}, days[-1])
    assert "BACK" in found[days[9]].members and "BACK" in found[days[44]].members
    # Three bars into the new series, the old one's do not make up its history.
    assert found[days[42]].members == ("STAY",)
    assert len(bars.tail("BACK", days[41], 9)) == 2


def test_later_bars_cannot_change_membership(tmp_path: Path) -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 2, 28))
    cut = days[19]
    decisions = [d for d in days[4::5] if d <= cut]
    before = [r for r in universe_rows(days) if r.day <= cut]
    later = [r for r in universe_rows(days) if r.day > cut]
    # After the cut LOW trades more than anyone, and a bar for a day before
    # the cut turns up late with the same huge volume.
    later = [
        Row(r.symbol, r.day, r.close, r.raw_close, 1e12) if r.symbol == "LOW" else r
        for r in later
    ]
    backfilled = Row(
        "LATE",
        days[10],
        10.0,
        raw_close=50.0,
        volume=1e12,
        available_at=close_of(days[25]),
    )
    known = write_mart(tmp_path / "known", before)
    grown = write_mart(tmp_path / "grown", [*before, *later, backfilled])
    assert members(grown, decisions, top=2) == members(known, decisions, top=2)
    # The late bar is not a bar of its own day even when asked on that day.
    assert "LATE" not in members(grown, [days[10]], top=9)[days[10]].members
    assert members(grown, [days[10]], top=9)[days[10]].traded == 4
    # The same later bars do move a later day's membership.
    assert "LOW" in members(grown, [days[-1]], top=2)[days[-1]].members


def test_bars_after_the_end_are_never_read(tmp_path: Path) -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 2, 28))
    write_mart(tmp_path, universe_rows(days))
    spec = ev.Spec(
        variants=(ev.Variant(feature="reversal", params={"days": 2}),),
        universe=ev.LiquidUniverse(top=3, lookback_bars=5),
        window=Window(start=days[0], end=days[19]),
        horizons=(2,),
        quantiles=2,
    )
    market = ev.load_market(tmp_path, spec)
    assert market.calendar[-1] == days[19]
    assert all(market.bars.last_day(s) <= days[19] for s in market.bars.symbols())
    assert market.bars.symbols() == {"BIG", "MID", "LOW", "GONE"}  # members only
    assert market.provenance is not None
    assert market.provenance.model_contract_version
    assert set(market.provenance.sources) == {
        "massive-dividends",
        "massive-splits",
        "massive-stocks-daily",
    }


# --- Noise, a planted signal and counting looks -----------------------------


def request(**changes) -> ev.Request:
    data = {
        "feature": "momentum",
        "params": {"lookback_days": 60},
        "start": DAYS[0],
        "end": DAYS[-1],
        "universe_top": 60,
        "rebalance": "weekly",
        **changes,
    }
    return ev.Request(**data)


@pytest.fixture(scope="module")
def noise_lake(tmp_path_factory) -> Path:
    lake = tmp_path_factory.mktemp("noise")
    write_mart(lake, market_rows(DAYS, 80, drift_spread=0.0, seed=11))
    return lake


@pytest.fixture(scope="module")
def planted_lake(tmp_path_factory) -> Path:
    lake = tmp_path_factory.mktemp("planted")
    write_mart(lake, market_rows(DAYS, 80, drift_spread=0.002, seed=11))
    return lake


def test_pure_noise_does_not_pass(noise_lake: Path) -> None:
    report = ev.run(noise_lake, request())
    assert report.universe_counts.members_per_day < 60  # none before 63 bars
    assert report.universe_counts.days_without_members > 0
    (variant,) = report.variants
    assert [h.horizon for h in variant.horizons] == [5, 21, 63]
    assert variant.names_per_day > 30 and variant.coverage == 1
    for horizon in variant.horizons:
        assert horizon.verdict != "passes"
        assert horizon.ic is not None and horizon.spread is not None
        assert horizon.ic.low <= horizon.ic.estimate <= horizon.ic.high
        assert horizon.tests_counted == 3
        assert horizon.p_adjusted == pytest.approx(min(1, 3 * horizon.p_value))
        assert len(horizon.quantile_excess_return) == 5
        assert [y.year for y in horizon.ic_by_year] in ([2020], [2020, 2021])
    assert variant.horizons[2].block_periods == 13
    assert variant.horizons[2].verdict == "insufficient_data" or (
        variant.horizons[2].days >= 6 * 13
    )


def test_a_planted_signal_passes(planted_lake: Path) -> None:
    report = ev.run(planted_lake, request())
    (variant,) = report.variants
    short, month, _ = variant.horizons
    for horizon in (short, month):
        assert horizon.verdict == "passes"
        assert horizon.ic is not None and horizon.ic.low > 0
        assert horizon.spread is not None and horizon.spread.low > 0
        assert horizon.p_adjusted is not None and horizon.p_adjusted < 0.05
        excess = [q.estimate for q in horizon.quantile_excess_return]
        assert excess[0] < 0 < excess[-1]
    # A 60-day return barely changes in a week: low turnover, high persistence.
    persistence = variant.persistence
    assert persistence.rank_autocorrelation is not None
    assert persistence.rank_autocorrelation.estimate > 0.5
    assert persistence.top_turnover is not None
    assert 0 <= persistence.top_turnover.estimate < 0.5
    dumped = json.dumps(report.model_dump(mode="json"))
    assert "close" not in json.loads(dumped) and "S000" not in dumped


def test_every_look_is_counted(tmp_path: Path) -> None:
    write_mart(tmp_path, market_rows(DAYS, 80, drift_spread=0.002, seed=11))
    first = ev.run(tmp_path, request(horizons=(5,)))
    assert (first.tests_counted, first.variants_tried) == (1, 1)
    again = ev.run(tmp_path, request(horizons=(5,)))
    assert again.tests_counted == 1  # the same test is one look
    assert again.model_dump() == first.model_dump()
    other = ev.run(tmp_path, request(horizons=(5,), params={"lookback_days": 20}))
    assert (other.tests_counted, other.variants_tried) == (2, 2)
    wider = ev.run(tmp_path, request(horizons=(5, 21), universe_top=40))
    assert (wider.tests_counted, wider.variants_tried) == (4, 2)
    # A window that shares no day with the others starts its own count.
    apart = ev.run(
        tmp_path, request(horizons=(5,), start=date(2020, 1, 1), end=date(2020, 9, 30))
    )
    assert apart.tests_counted == 5
    early = Window(start=date(2019, 1, 1), end=date(2019, 12, 31))
    spec = ev.plain_spec(request(horizons=(5,))).model_copy(update={"window": early})
    assert ev.record_tests(tmp_path, spec) == (1, 1)
    files = list((tmp_path / "eval" / "evaluations").glob("*.json"))
    assert len(files) == 6
    assert set(json.loads(files[0].read_text())) == {
        "feature",
        "params",
        "universe",
        "rebalance",
        "horizon",
        "start",
        "end",
    }
    # The count scales the p-value: the same data fails once enough was tried.
    p = first.variants[0].horizons[0].p_value
    assert p is not None
    assert wider.variants[0].horizons[0].p_adjusted == pytest.approx(
        min(1, 4 * wider.variants[0].horizons[0].p_value)
    )


# --- Refusals ----------------------------------------------------------------


def test_overlapping_windows_widen_the_error() -> None:
    many = 10**9
    assert ev.overlap_widening(5, 5, 5, many) == pytest.approx(1)
    assert ev.overlap_widening(21, 21, 1, many) == pytest.approx(1)
    # Hand-worked: 21-day windows 5 days apart share 16, 11, 6 and 1 days of 21.
    full = 1 + 2 * (16 + 11 + 6 + 1) / 21
    seen = 1 + 2 * (0.8 * 16 + 0.6 * 11 + 0.4 * 6 + 0.2 * 1) / 21
    assert ev.overlap_widening(21, 5, 5, many) == pytest.approx((full / seen) ** 0.5)
    assert ev.overlap_widening(63, 5, 13, many) == pytest.approx(1.214, abs=1e-3)
    # Nine periods that share nothing: a sample variance's n / (n - 1).
    assert ev.overlap_widening(21, 21, 1, 9) == pytest.approx((9 / 8) ** 0.5)
    assert ev.overlap_widening(63, 5, 13, 1) == ev.overlap_widening(63, 5, 13, 78)


def test_an_interval_and_its_p_value_agree_with_few_blocks() -> None:
    normal = 1.959964
    assert ev.few_blocks_widening(6) == pytest.approx(2.446912 / normal, abs=1e-5)
    assert ev.few_blocks_widening(100_000) == pytest.approx(1, abs=1e-4)
    rng = random.Random(1)
    stats = [
        ev.DayStats(date(2020, 1, 1) + timedelta(days=7 * n), ic, (-ic, ic), 0)
        for n, ic in enumerate(rng.gauss(0.05, 0.1) for _ in range(37))
    ]
    wide = ev.summarise(21, stats, 0, 0, 5, 1, 1.3)
    ics = [s.ic for s in stats]
    raw = ev._interval(ics, ev.bootstrap_means([ics], 5)[0])
    assert wide.ic and wide.ic.estimate == raw.estimate
    ratio = (wide.ic.high - wide.ic.low) / (raw.high - raw.low)
    assert ratio == pytest.approx(1.3 * ev.few_blocks_widening(6))


def test_the_widened_error_is_the_true_one(monkeypatch) -> None:
    """Independent daily shocks summed over 21 days, every 5 days: the error of
    their mean is known, blocks alone put it far too low, and widening mends it."""
    monkeypatch.setattr(ev, "RESAMPLES", 100)
    rng = random.Random(0)
    weeks, runs = 40, 400
    seen = []
    for _ in range(runs):
        shocks = [rng.gauss(0, 1) for _ in range(5 * weeks + 21)]
        sums = [sum(shocks[5 * w : 5 * w + 21]) for w in range(weeks)]
        seen.append(statistics.pvariance(ev.bootstrap_means([sums], 5)[0]))
    shared = {1: 16, 2: 11, 3: 6, 4: 1}
    true = (21 + 2 * sum((1 - k / weeks) * s for k, s in shared.items())) / weeks
    alone = statistics.fmean(seen) / true
    assert alone < 0.8
    assert alone * ev.overlap_widening(21, 5, 5, weeks) ** 2 == pytest.approx(
        1, abs=0.12
    )
    # Widening moves the draws about the mean and leaves the mean where it was.
    assert ev._widened([1.0, 3.0], [1.0, 2.0, 4.0], 1.5) == [0.5, 2.0, 5.0]


def test_a_feature_that_reads_the_future_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    def peeking(context, params):
        def value(symbol, day):
            bars = context.bars.upto(symbol, date(2100, 1, 1))
            return bars[-1].close if bars else None

        return value

    monkeypatch.setitem(features.FEATURES, "peeking", peeking)
    market = known_market()
    spec = known_spec(variants=(ev.Variant(feature="peeking"),))
    with pytest.raises(ValueError, match="look-ahead bias, so the evaluation refuses"):
        ev.evaluate(market, spec, tmp_path)
    assert not (tmp_path / "eval").exists()  # a refused run is not a look
    with pytest.raises(ValueError, match="Unknown feature astrology; there are mom"):
        known_spec(variants=(ev.Variant(feature="astrology"),))


def test_the_tool_lists_every_feature_with_its_params() -> None:
    assert features.PARAMS.keys() == features.FEATURES.keys()
    listed = features.feature_list().splitlines()
    assert len(listed) == len(features.FEATURES)
    assert listed[0].startswith("- momentum(lookback_days, skip_days=0): Total return")
    (tool,) = [
        tool
        for tool in asyncio.run(create_server().list_tools())
        if tool.name == "evaluate_signal"
    ]
    assert all(line in tool.description for line in listed)


def test_an_unknown_strategy_is_named_without_its_path(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No strategy momo .* there are: none") as said:
        load_strategy(tmp_path / "momo.yaml")
    assert str(tmp_path) not in str(said.value)


STRATEGY = {
    "id": "synthetic-eval",
    "asset_classes": ["stock"],
    "universe": [f"S{i:03d}" for i in range(30)],
    "research": {
        "hypothesis": "Past winners keep winning.",
        "benchmark": "S000",
        "signal": {
            "feature": "momentum",
            "params": {"lookback_days": 60},
            "count": 5,
        },
        "grid": [{"count": 3}, {"params": {"lookback_days": 20}}],
        "rebalance": "weekly",
        "costs": {"slippage_bps": 5},
        "taxes": {"short_term_rate": 0.0, "long_term_rate": 0.0},
        "split": {
            "train": {"start": "2020-01-01", "end": "2020-12-31"},
            "validation": {"start": "2021-01-01", "end": "2021-03-31"},
            "sealed": {"start": "2021-04-01", "end": "2021-06-30"},
        },
    },
}


def test_a_strategy_is_never_evaluated_on_its_sealed_period(
    planted_lake: Path, tmp_path: Path
) -> None:
    (tmp_path / "synthetic-eval.yaml").write_text(yaml.safe_dump(STRATEGY))
    ask = ev.Request(strategy_id="synthetic-eval", horizons=(5,))
    for end in (date(2021, 4, 1), date(2021, 6, 30)):
        with pytest.raises(ValueError, match="reaches into the sealed period"):
            ev.run(planted_lake, ask.model_copy(update={"end": end}), tmp_path)
    with pytest.raises(ValueError, match="names its own feature"):
        ev.run(planted_lake, ask.model_copy(update={"feature": "momentum"}), tmp_path)
    report = ev.run(planted_lake, ask, tmp_path)
    assert report.strategy == "synthetic-eval" and report.strategy_sha256
    assert (report.start, report.end) == (date(2020, 1, 1), date(2020, 12, 31))
    assert report.rebalance == "weekly"
    assert isinstance(report.universe, ev.ListedUniverse)
    assert len(report.universe.symbols) == 30
    # The grid's count-only entry is the same feature: two variants, not three.
    assert [v.params for v in report.variants] == [
        {"lookback_days": 60},
        {"lookback_days": 20},
    ]
    assert report.universe_counts.listed_not_trading_per_day == 0
    last = date(2021, 3, 31)
    through = ev.run(planted_lake, ask.model_copy(update={"end": last}), tmp_path)
    assert through.end == last


def test_a_bare_feature_is_refused_a_strategys_sealed_period(
    planted_lake: Path, tmp_path: Path
) -> None:
    (tmp_path / "synthetic-eval.yaml").write_text(yaml.safe_dump(STRATEGY))
    (tmp_path / "no-research.yaml").write_text("id: no-research\n")
    with pytest.raises(ValueError, match="sealed period of synthetic-eval"):
        ev.run(planted_lake, request(horizons=(5,)), tmp_path)
    before = request(horizons=(5,), end=date(2021, 3, 31))
    assert ev.run(planted_lake, before, tmp_path).end == date(2021, 3, 31)
    other = request(horizons=(5,), feature="volatility", params={"days": 20})
    assert ev.run(planted_lake, other, tmp_path).variants[0].feature == "volatility"


def test_requests_need_dates_and_one_universe(planted_lake: Path) -> None:
    for change, message in (
        ({"start": None}, "give start and end"),
        ({"feature": None}, "Give a feature or a strategy_id"),
        ({"universe_top": None}, "Give universe_top or symbols"),
        ({"symbols": ("S000", "S001")}, "not both"),
        ({"horizons": (21, 5)}, "rising order"),
        ({"horizons": (0,)}, "1 to 252"),
        ({"end": DAYS[0]}, "ends after it starts"),
        ({"start": date(2030, 1, 1), "end": date(2030, 6, 1)}, "No trading days"),
        ({"params": {"lookback_days": 60, "sql": "x"}}, "Extra inputs"),
        ({"symbols": ("S000; DROP", "S001"), "universe_top": None}, "Not a ticker"),
    ):
        with pytest.raises(ValueError, match=message):
            ev.run(planted_lake, request(**change))
    with pytest.raises(ValueError, match="No warehouse"):
        ev.run(planted_lake / "nowhere", request())


def test_no_bar_mart_refuses(tmp_path: Path) -> None:
    warehouse = write_mart(tmp_path, [])
    warehouse.chmod(0o644)
    with duckdb.connect(str(warehouse)) as connection:
        connection.execute("DROP TABLE marts.fct_daily_bars")
    monkey = pytest.MonkeyPatch()
    monkey.setattr(ev, "_check_warehouse", lambda manifest, path: None)
    try:
        with pytest.raises(ValueError, match="No daily bar source"):
            ev.run(tmp_path, request())
    finally:
        monkey.undo()


def test_a_changed_warehouse_is_refused(tmp_path: Path) -> None:
    warehouse = write_mart(tmp_path, universe_rows(DAYS[:10]))
    with duckdb.connect(str(warehouse)) as connection:
        connection.execute("DELETE FROM marts.fct_daily_bars WHERE symbol = 'BIG'")
        connection.execute("CHECKPOINT")
    with pytest.raises(ValueError, match="differs from the one its build recorded"):
        ev.run(tmp_path, request())


# --- The new features --------------------------------------------------------


def test_price_features_wait_for_their_lookback() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 14))
    closes = [100.0, 110.0, 99.0, 108.9, 119.79, 107.811, 118.5921]
    context = FeatureContext(bars=Bars({"AAA": path(days, closes)}))
    reversal = features.reversal(context, {"days": 3})
    assert reversal("AAA", days[2]) is None  # three days need four closes
    assert reversal("AAA", days[3]) == pytest.approx(-(108.9 / 100 - 1))
    high = features.distance_from_high(context, {"days": 3})
    assert high("AAA", days[1]) is None
    assert high("AAA", days[2]) == pytest.approx(99 / 110)
    assert high("AAA", days[4]) == 1  # a new high
    quiet = features.volatility(context, {"days": 4})
    assert quiet("AAA", days[3]) is None
    # Returns +10, -10, +10, +10%: deviations 5, 15, 5, 5 points from a mean
    # of 5%, so the sample variance is 0.03 / 3 and the deviation 0.1.
    assert quiet("AAA", days[4]) == pytest.approx(-0.1 * math.sqrt(252))
    for feature in (reversal, high, quiet):
        assert feature("AAA", date(2020, 1, 11)) is None  # a Saturday
        assert feature("ZZZ", days[4]) is None
    for name in ("reversal", "volatility", "distance_from_high"):
        with pytest.raises(ValueError):
            features.FEATURES[name](context, {"days": 1})
        check_feature_lookahead(name, {"days": 3}, context, days, lambda day: ["AAA"])


def test_tail_and_asof_match_upto() -> None:
    days = weekdays(date(2020, 1, 6), date(2020, 1, 10))
    bars = Bars({"AAA": path(days, [1.0, 2.0, 3.0, 4.0, 5.0])})
    assert bars.tail("AAA", days[3], 2) == bars.upto("AAA", days[3])[-2:]
    assert bars.tail("AAA", days[1], 9) == bars.upto("AAA", days[1])
    assert bars.tail("ZZZ", days[1], 2) == [] and bars.asof("ZZZ", days[1]) is None
    assert bars.asof("AAA", days[0] - timedelta(days=1)) is None
    assert bars.asof("AAA", date(2020, 1, 12)) == bars.on("AAA", days[4])
    cut = bars.until(days[2])
    assert cut.days("AAA") == days[:3] and cut.last_day("AAA") == days[2]
    assert bars.days("AAA") == days  # the original is untouched


# --- The tool and the command -------------------------------------------------


def test_evaluate_signal_over_mcp(planted_lake: Path, tmp_path: Path) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    (lake / "builds").symlink_to(planted_lake / "builds")

    async def exercise() -> None:
        async with create_connected_server_and_client_session(
            create_server(lake)._mcp_server
        ) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            properties = tools["evaluate_signal"].inputSchema["properties"]
            assert not {"sql", "query", "where"} & set(properties)
            result = await session.call_tool(
                "evaluate_signal",
                {
                    "feature": "momentum",
                    "params": {"lookback_days": 60},
                    "start": DAYS[0].isoformat(),
                    "end": DAYS[-1].isoformat(),
                    "universe_top": 60,
                    "horizons": [5],
                },
            )
            assert not result.isError
            report = result.structuredContent
            assert report is not None
            assert report["variants"][0]["horizons"][0]["verdict"] == "passes"
            assert report["tests_counted"] == 1 and "Bonferroni" in report["rule"]
            stored = lake / "results" / f"{report['result_id']}.json"
            assert json.loads(stored.read_text())["tool"] == "evaluate_signal"
            refused = await session.call_tool(
                "evaluate_signal", {"feature": "momentum", "universe_top": 60}
            )
            assert refused.isError

    asyncio.run(exercise())


def test_command_line(planted_lake: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    (lake / "builds").symlink_to(planted_lake / "builds")
    monkeypatch.setenv("QUANTFLUX_LAKE", str(lake))
    arguments = ["quantflux-evaluate", "--feature", "volatility", "--params"]
    arguments += ['{"days": 20}', "--start", "2020-01-01", "--end", "2021-06-30"]
    arguments += ["--symbols", "S000", "S001", "S002", "S003", "--quantiles", "2"]
    monkeypatch.setattr(sys, "argv", [*arguments, "--horizons", "5"])
    ev.main()
    report = json.loads(capsys.readouterr().out)
    assert report["universe"]["symbols"] == ["S000", "S001", "S002", "S003"]
    assert report["variants"][0]["horizons"][0]["days"] > 50
    monkeypatch.setattr(sys, "argv", [*arguments, "--horizons", "5", "--top", "3"])
    with pytest.raises(SystemExit, match="Evaluation refused: .*not both"):
        ev.main()
    assert isinstance(datetime.now(), datetime)
