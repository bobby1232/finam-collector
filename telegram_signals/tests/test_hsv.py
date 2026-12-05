from datetime import UTC, datetime, timedelta

from telegram_signals.hsv import outcome, similarity, summarize, wilson_interval


def test_similarity_requires_same_status():
    features = {str(i): 1.0 for i in range(10)}
    profile = dict(
        symbol="SiZ6@RTSX", status="WAIT", side="LONG", methodology="v4", features=features
    )
    assert similarity(profile, profile) == 1
    assert similarity(profile, {**profile, "status": "ENTRY CONFIRMED"}) is None


def test_missing_future_is_not_timeout():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    profile = {"time": now.isoformat(), "side": "LONG", "tp1": 110, "tp2": 120, "stop": 90}
    assert outcome(profile, [], now + timedelta(hours=12)) is None
    assert summarize([])["status"] == "INSUFFICIENT_SAMPLE"
    assert summarize([])["horizons"][0]["tp1"] is None


def test_outcome_starts_at_exact_signal_minute():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    profile = {"time": now.isoformat(), "side": "LONG", "tp1": 110, "tp2": 120, "stop": 90}
    bars = [
        {"timestamp": (now + timedelta(minutes=i)).isoformat(), "high": 105, "low": 95}
        for i in range(600)
    ]
    bars[0]["high"] = 121
    result = outcome(profile, bars, now + timedelta(hours=10))
    assert result == {"tp1": 1, "tp2": 1, "sl": None}
    bars[0]["low"] = 89
    assert outcome(profile, bars, now + timedelta(hours=10)) is None


def test_wilson_interval_and_counts():
    assert wilson_interval(68, 100) == [58.3, 76.3]
    assert wilson_interval(0, 0) is None
    summary = summarize(
        [{"tp1": 10, "tp2": None, "sl": None, "similarity": 0.9} for _ in range(30)]
    )
    assert summary["horizons"][0]["tp1_hits"] == 30
    assert summary["horizons"][0]["tp1_ci"] == [88.6, 100]
