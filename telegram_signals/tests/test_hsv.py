from datetime import UTC, datetime, timedelta

from telegram_signals.hsv import outcome, similarity, summarize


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


def test_full_path_hits_targets_before_stop():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    profile = {"time": now.isoformat(), "side": "LONG", "tp1": 110, "tp2": 120, "stop": 90}
    bars = [
        {"timestamp": (now + timedelta(minutes=i)).isoformat(), "high": 105, "low": 95}
        for i in range(1, 601)
    ]
    bars[9]["high"] = 111
    bars[29]["high"] = 121
    result = outcome(profile, bars, now + timedelta(hours=12))
    assert result == {"tp1": 10, "tp2": 30, "sl": None}
    summary = summarize([{**result, "similarity": 0.9} for _ in range(30)])
    assert summary["status"] == "VALIDATED"
    assert summary["horizons"][0]["tp1"] == 100
    assert summary["horizons"][0]["tp2"] == 0
    assert summary["distribution"]["TP2"] == 30
    bars[9]["low"] = 89
    assert outcome(profile, bars, now + timedelta(hours=12)) is None
