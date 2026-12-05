from datetime import UTC, datetime, timedelta

from app.hsv_replay import frames_at


def test_replay_does_not_read_future_buckets():
    now = datetime(2026, 12, 1, 10, 1, tzinfo=UTC)
    times = [now - timedelta(minutes=16), now - timedelta(minutes=1)]
    bars = [{"timestamp": stamp} for stamp in times]
    assert frames_at({"15m": bars}, {"15m": times}, now) == {"15m": bars[:1]}
