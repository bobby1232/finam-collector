from datetime import UTC, datetime, timedelta

from finam_mcp.market import changes, closed_rows, correlation, quality, rebound_research, snapshot

START = datetime(2026, 11, 30, 7, tzinfo=UTC)


def bar(timestamp, close, minutes=1, volume=10, contract=None):
    return {
        "timestamp": timestamp.isoformat(),
        "first_minute": timestamp.isoformat(),
        "last_minute": (timestamp + timedelta(minutes=minutes - 1)).isoformat(),
        "updated_at": timestamp.isoformat(),
        "open": close,
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "minute_count": minutes,
        "minutes_with_volume": minutes if volume is not None else 0,
        "volume": volume,
        "contract": contract,
        "contract_count": int(contract is not None),
    }


def test_changes_use_exact_minute_and_previous_observed_session():
    bars = [bar(START + timedelta(minutes=i), 100 + i) for i in range(241) if i != 225]
    prev = bar(START - timedelta(days=3), 80)
    daily_now = bar(START, 999)
    result = changes(bars, [prev, daily_now])
    assert result["15m"] is None
    assert result["1h"]["absolute"] == 60
    assert result["4h"]["absolute"] == 240
    assert result["trading_day"]["absolute"] == 260
    coverage = quality(bars, START + timedelta(minutes=241), 180)
    assert coverage["unobserved_minutes_within_date"] == 1
    assert coverage["is_fresh"]


def test_correlation_uses_common_complete_consecutive_returns_and_skips_rollover():
    closes = [100, 103, 101, 105, 106, 101, 103]
    left = [
        bar(START + timedelta(minutes=i * 15), close, 15, contract="A" if i < 6 else "B")
        for i, close in enumerate(closes)
    ]
    right = [
        bar(START + timedelta(minutes=i * 15), close * 3, 15)
        for i, close in enumerate(closes)
        if i != 4
    ]
    rows = closed_rows(left, "15m", START + timedelta(minutes=95))
    assert len(rows) == 6
    result = correlation(left, right, "15m")
    assert result["paired_returns"] == 3
    assert result["excluded_return_intervals"] == 2
    assert result["pearson"] == 1.0


def test_ema200_requires_observed_candles():
    bars = [bar(START + timedelta(minutes=i), 100 + i) for i in range(200)]
    assert snapshot(bars[:-1], "1m")["ema200"] is None
    assert snapshot(bars, "1m")["ema200"] == 199.5


def test_rebound_reports_missing_volume_and_excludes_gapped_outcomes():
    bars = [bar(START + timedelta(minutes=i * 15), 100, 15) for i in range(22)]
    event = bar(START + timedelta(minutes=22 * 15), 90, 15, volume=20)
    future = bar(START + timedelta(minutes=23 * 15), 95, 15)
    result = rebound_research([*bars, event, future], "15m", 1.5, 30, 1.5, 1, 1)
    assert result["cohorts"]["elevated"] == {"events": 1, "rebounds": 1, "probability": 1}
    missing = rebound_research(
        [*bars, {**event, "volume": None}, future], "15m", 1.5, 30, 1.5, 1, 1
    )
    assert missing["excluded_without_volume"] == 1
    assert missing["cohorts"]["elevated"]["probability"] is None
    gapped = rebound_research(
        [*bars, event, bar(START + timedelta(minutes=24 * 15), 95, 15)],
        "15m",
        1.5,
        30,
        1.5,
        1,
        1,
    )
    assert gapped["eligible_before_volume_filter"] == 0
