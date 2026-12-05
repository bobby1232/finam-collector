from datetime import UTC, datetime, timedelta

from app.flow_history import book_features


def test_book_missing_or_future_is_not_zero():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    assert book_features(None, now)["imbalance"] is None
    future = {"collected_at": now + timedelta(seconds=1), "levels": []}
    assert book_features(future, now)["status"] == "stale"


def test_book_expired():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    old = {"collected_at": now - timedelta(seconds=121), "levels": []}
    assert book_features(old, now)["spread"] is None
