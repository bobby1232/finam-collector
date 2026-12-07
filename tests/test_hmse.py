from datetime import UTC, date, datetime, timedelta

import pytest

from app.analysis import atr, ema, rsi, wilson
from app.hmse_features import DAY, MINUTE, Calendar, build_features, flow_features, indicators
from app.hmse_outcomes import MinutePath
from app.hmse_research import (
    Independent,
    Interval,
    ResearchRequest,
    filter_levels,
    frequency,
    matches,
    similarity,
)

SYMBOL = "SI@CONT"
CONTRACT = "SiZ6@RTSX"
AT = datetime(2026, 12, 7, 9, tzinfo=UTC)


def minute(at=AT, *, price=100, high=None, low=None, contract=CONTRACT, volume=10):
    return {
        "timestamp": at,
        "first_minute": at,
        "last_minute": at,
        "minute_count": 1,
        "valid_ohlc": True,
        "open": price,
        "high": high if high is not None else price + 1,
        "low": low if low is not None else price - 1,
        "close": price,
        "volume": volume,
        "vwap": price if volume else None,
        "contract": contract,
    }


def calendar():
    return Calendar(SYMBOL, date(2026, 11, 25), date(2026, 12, 24))


def test_indicators_match_existing_wilder_and_ema():
    bars = [minute(price=100 + (i % 7) + i / 7) for i in range(207)]
    closes = [row["close"] for row in bars]
    measured_atr, adx, emas, macd, signal = indicators(bars)
    assert measured_atr[-1] == pytest.approx(atr(bars))
    for n in (20, 50, 100, 200):
        assert emas[n][-1] == pytest.approx(ema(closes, n))
    assert 0 < adx[-1] < 100
    assert macd[-1] == pytest.approx(ema(closes, 12) - ema(closes, 26))
    assert signal[-1] is not None


def test_feature_values_only_use_closed_candles_and_prior_volume():
    left = AT - 115 * MINUTE
    rows = []
    for i in range(25):
        row = minute(left + i * 5 * MINUTE, price=100 + i % 7, volume=2 if i == 22 else 10)
        row.update(minute_count=5, last_minute=row["timestamp"] + 4 * MINUTE)
        rows.append(row)
    before = list(build_features(SYMBOL, {"5m": rows[:23]}, calendar(), left, AT, {}))
    after = list(build_features(SYMBOL, {"5m": rows}, calendar(), left, AT, {}))
    assert before == after
    assert after[-1]["at"] == AT
    actual = after[-1]["features"]
    assert actual["rsi14_5m"] == pytest.approx(rsi([b["close"] for b in rows[:23]]))
    assert actual["relative_volume_7"] == pytest.approx(0.2)
    assert "relative_volume_50" not in actual


def test_missing_flow_does_not_contribute_and_adaptive_bounds_are_visible():
    assert flow_features({}, 100, 1) == {}
    flow = {
        "trades": {"count": 2, "sided": 2, "buy_size": 5, "sell_size": None},
        "open_interest": {"status": "observed", "delta_ratio": -0.02},
    }
    out = flow_features(flow, 100, 1)
    assert out["delta"] == 5
    assert out["oi_divergence"] == 1
    assert "book_imbalance" not in out
    target = {"rsi14_5m": 50, "rsi14_15m": 60}
    score, coverage, absolute = similarity(target, {"rsi14_5m": 50}, {"momentum": 25})
    assert score == 100
    assert coverage == pytest.approx(0.5)
    assert 0 < absolute < coverage
    assert similarity(target, {}, {"momentum": 25}) == (None, 0, 0)
    strict, weak, *_ = filter_levels({"rsi14_5m": Interval(min=50, max=65)})
    assert not matches({"rsi14_5m": 48}, strict)
    assert matches({"rsi14_5m": 48}, weak)
    assert weak["rsi14_5m"] == {"min": 47.0, "max": 68.0}
    assert not matches({}, weak)


def test_minute_outcomes_gaps_rollovers_cutoff_and_same_candle_order():
    bars = [
        minute(
            AT + i * MINUTE, price=100 + i, high=130 if i == 1 else None, low=70 if i == 1 else None
        )
        for i in range(10)
    ]
    result = dict(
        MinutePath(SYMBOL, bars, calendar(), AT + 5 * MINUTE).outcomes(
            AT,
            CONTRACT,
            101,
            ("5m", "15m"),
            (10,),
        )
    )
    assert result["5m"]["change"] == 3
    assert result["5m"]["mfe"] == 29
    assert result["5m"]["mae"] == -31
    assert result["5m"]["barriers"]["10.0"] == ["AMBIGUOUS", 1, 1]
    assert result["15m"]["status"] == "INCOMPLETE"
    for broken, code in (
        ([bars[0], *bars[2:]], "DATA_GAP"),
        (
            [
                *bars[:2],
                {**bars[2], "contract": "SiH7@RTSX"},
                *[{**bar, "contract": "SiH7@RTSX"} for bar in bars[3:]],
            ],
            "CONTRACT_BOUNDARY",
        ),
    ):
        result = dict(
            MinutePath(SYMBOL, broken, calendar(), AT + 5 * MINUTE).outcomes(
                AT,
                CONTRACT,
                101,
                ("5m",),
                (10,),
            )
        )
        assert result["5m"]["status"] == code


def test_independence_wilson_and_sample_quality():
    sample = Independent(baseline=True)
    outcome = {
        "status": "COMPLETE",
        "end_at": (AT + 5 * MINUTE).isoformat(),
        "change": 0,
        "barriers": {},
    }
    sample.add({"observed_at": AT}, outcome, AT + 10 * MINUTE, None)
    sample.add({"observed_at": AT + MINUTE}, outcome, AT + 10 * MINUTE, None)
    sample.add(
        {"observed_at": AT + 5 * MINUTE},
        {**outcome, "end_at": (AT + 10 * MINUTE).isoformat()},
        AT + 11 * MINUTE,
        AT + 9 * MINUTE,
    )
    assert sample.n == 1
    assert sample.excluded == {"OVERLAP": 1, "CURRENT_EPISODE_OR_CUTOFF": 1}
    assert frequency(10, 29)["frequency"] is None
    assert frequency(15, 30)["wilson95"] == wilson(15, 30)


def test_calendar_trading_day_horizon_and_request_validation():
    aware = calendar()
    assert aware.horizon_end(AT, "1d") == datetime(2026, 12, 8, 20, 50, tzinfo=UTC)
    assert aware.horizon_end(AT, "60m") == AT + timedelta(hours=1)
    assert aware.count(AT - DAY, AT - DAY + MINUTE) == 0
    assert ResearchRequest(start_date="2026-10-01").start_date.utcoffset() == timedelta(hours=3)
    assert ResearchRequest(horizons=["1h"]).horizons == ["60m"]
    with pytest.raises(ValueError, match="horizons"):
        ResearchRequest(horizons=["25h"])
    with pytest.raises(ValueError, match="require feature_filters"):
        ResearchRequest(mode="EXACT")
