import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import Database
from app.hsv_replay import VERSION, ReplayRepository, frames_at
from tests.test_hmse_postgres import seed


def test_replay_does_not_read_future_buckets():
    now = datetime(2026, 12, 1, 10, 1, tzinfo=UTC)
    times = [now - timedelta(minutes=16), now - timedelta(minutes=1)]
    bars = [{"timestamp": stamp} for stamp in times]
    assert frames_at({"15m": bars}, {"15m": times}, now) == {"15m": bars[:1]}


def test_600_exchange_minutes_skip_clearing_break_and_do_not_fill_missing_quotes():
    from app.hsv_replay import trading_minutes
    from telegram_signals.hsv import outcome

    start = datetime(2026, 3, 20, 10, 58, tzinfo=UTC)  # 13:58 Moscow, before legacy clearing.
    schedule = trading_minutes("SI@CONT", start, start + timedelta(days=4))[:600]
    assert len(schedule) == 600
    assert schedule[2] == start + timedelta(minutes=7)
    assert schedule[-1] + timedelta(minutes=1) > start + timedelta(minutes=600)
    profile = {
        "side": "LONG",
        "conditional": False,
        "tp1": 110,
        "tp2": 120,
        "stop": 90,
        "actual_contract": "SiH6@RTSX",
    }
    bars = [
        {
            "timestamp": at,
            "open": 100,
            "close": 100,
            "high": 101,
            "low": 99,
            "contract": "SiH6@RTSX",
        }
        for at in schedule
    ]
    as_of = schedule[-1] + timedelta(minutes=1)
    assert outcome(profile, bars, as_of, schedule)["activation"] == "ENTERED"
    assert outcome(profile, bars[1:], as_of, schedule) is None
    assert outcome(profile, bars, as_of - timedelta(seconds=1), schedule) is None
    assert outcome(profile, bars, as_of, schedule[:-1]) is None


def test_replay_frames_stop_at_previous_contract():
    now = datetime(2026, 12, 18, 12, tzinfo=UTC)
    stamps = [now - timedelta(hours=i) for i in (3, 2, 1)]
    bars = [
        {"timestamp": stamp, "contract": contract, "valid_ohlc": True}
        for stamp, contract in zip(stamps, ("SiZ6@RTSX", "SiH7@RTSX", "SiH7@RTSX"), strict=True)
    ]
    assert frames_at({"1h": bars}, {"1h": stamps}, now, "SiH7@RTSX") == {"1h": bars[1:]}


def test_replay_repository_distinguishes_empty_legacy_and_no_coverage():
    url = os.getenv("CHART_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set CHART_TEST_DATABASE_URL to an isolated PostgreSQL database")
    repository = ReplayRepository(Database(url))
    repository.db.init_schema()
    repository.init()
    as_of = datetime(2026, 12, 7, 15, 2, tzinfo=UTC)
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO historical_validation.replay_days
                    (symbol,version,day,minute_count,signal_count,eligible_count)
                VALUES (%s,%s,%s,%s,0,0) ON CONFLICT DO NOTHING
                """,
                [
                    ("HSV_LEGACY_TEST", "hsv-replay-v2", as_of.date(), 99),
                    ("HSV_NO_COVERAGE_TEST", VERSION, as_of.date(), 0),
                    ("HSV_COVERED_TEST", VERSION, as_of.date(), 99),
                ],
            )
    for symbol, reason in (
        ("HSV_EMPTY_TEST", "HSV_EMPTY_STORE"),
        ("HSV_LEGACY_TEST", "INCOMPATIBLE_REPLAY"),
        ("HSV_NO_COVERAGE_TEST", "NO_REPLAY_COVERAGE"),
        ("HSV_COVERED_TEST", "NO_HISTORICAL_SCENARIOS"),
    ):
        result = repository.candidates(symbol, "LONG", "WAIT", as_of)
        assert result["rows"] == []
        assert result["reason_code"] == reason


def test_replay_materializes_from_postgres_and_exposes_funnel(monkeypatch):
    url = os.getenv("CHART_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set CHART_TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Database(url)
    db.init_schema()
    repository = ReplayRepository(db)
    repository.init()
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM historical_validation.replay_days WHERE symbol='SI@CONT'")
        conn.execute("DELETE FROM historical_validation.signals WHERE symbol='SI@CONT'")
    seed(db, date(2025, 11, 3), date(2025, 11, 24))
    as_of = datetime(2025, 11, 25, 16, tzinfo=UTC)
    processed = 0
    while repository.advance("SI@CONT", as_of):
        processed += 1
        assert processed <= 22  # seeded days 2025-11-03..24
    assert processed > 0

    monkeypatch.setattr(main, "DATABASE_URL", url)
    response = TestClient(main.app).get(
        "/api/hsv/candidates",
        params={"symbol": "SiZ6", "as_of": as_of.isoformat(), "side": "LONG", "status": "WAIT"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["symbol"] == "SI@CONT"
    assert data["coverage"]["days"] >= data["coverage"]["days_with_candles"] > 0
    diagnostics = data["diagnostics"]
    assert diagnostics["source"]["n"] > 0
    assert diagnostics["cadence"] > diagnostics["features"] > 0
    assert diagnostics["excluded_during_replay"]["INSUFFICIENT_WARMUP"] > 0
    assert diagnostics["scope_candidates"] == len(data["rows"]) > 0
    assert any(row["outcome"] is not None for row in data["rows"])
    assert diagnostics["scenarios"] == (
        len(data["rows"]) + sum(diagnostics["excluded_before_matching"].values())
    )
    assert diagnostics["requested_period_days"] == 365
    assert diagnostics["actual_first_day"] is not None
    assert diagnostics["days_with_quotes"] == data["coverage"]["days_with_candles"]
    assert 0 < diagnostics["readiness_percent"] <= 100
    assert diagnostics["outcomes_computed"] >= 1


def test_lookback_window_is_configurable(monkeypatch):
    from app.hsv_replay import lookback
    from telegram_signals.report_config import historical_lookback_days

    monkeypatch.delenv("HISTORICAL_LOOKBACK_DAYS", raising=False)
    assert historical_lookback_days() == 365
    assert lookback() == timedelta(days=365)
    monkeypatch.setenv("HISTORICAL_LOOKBACK_DAYS", "180")
    assert historical_lookback_days() == 180
    assert lookback() == timedelta(days=180)
    monkeypatch.setenv("HISTORICAL_LOOKBACK_DAYS", "29")
    with pytest.raises(ValueError):
        historical_lookback_days()
    monkeypatch.setenv("HISTORICAL_LOOKBACK_DAYS", "not-a-number")
    with pytest.raises(ValueError):
        historical_lookback_days()


def test_reconstruct_requires_indicator_warmup():
    from app.hsv_replay import reconstruct

    now = datetime(2026, 12, 1, 10, 1, tzinfo=UTC)
    short = {
        frame: [
            {
                "timestamp": now - timedelta(minutes=5 * i),
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 1.0,
                "minute_count": 5,
                "first_minute": now - timedelta(minutes=5 * i),
            }
            for i in range(199)
        ]
        for frame in ("5m", "15m", "1h")
    }
    minute = {"timestamp": now, "close": 1.0, "valid_ohlc": True, "contract": "SiZ6@RTSX"}
    assert reconstruct("SI@CONT", now, short, minute) is None


def test_contract_for_keeps_continuous_history_labelled():
    from app.hmse_features import contract_for

    assert contract_for("SI@CONT", {"contract": "SiZ6@RTSX"}) == "SiZ6@RTSX"
    assert contract_for("SiZ6@RTSX", {"contract": None}) == "SiZ6@RTSX"
    assert contract_for("SI@CONT", {"contract": None}) is None


def test_replay_day_tolerates_day_without_quotes():
    from app.hsv_replay import replay_day

    day = date(2026, 1, 3)
    rows, diagnostics = replay_day(
        "SI@CONT",
        day,
        {frame: [] for frame in ("5m", "15m", "1h")},
        [],
        datetime(2026, 1, 5, 12, tzinfo=UTC),
    )
    assert rows == []
    assert diagnostics == {"excluded": {}}  # no observations on a day without quotes


def test_replay_resume_is_restart_safe():
    url = os.getenv("CHART_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set CHART_TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Database(url)
    db.init_schema()
    ReplayRepository(db).init()
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM historical_validation.replay_days WHERE symbol='SI@CONT'")
        conn.execute("DELETE FROM historical_validation.signals WHERE symbol='SI@CONT'")
    seed(db, date(2025, 11, 3), date(2025, 11, 24))
    as_of = datetime(2025, 11, 25, 16, tzinfo=UTC)
    partial = ReplayRepository(Database(url))
    processed = 0
    while processed < 3 and partial.advance("SI@CONT", as_of):
        processed += 1
    resumed = ReplayRepository(Database(url))
    while resumed.advance("SI@CONT", as_of):
        processed += 1
    assert processed > 0
    with psycopg.connect(url) as conn:
        days, total = conn.execute(
            "SELECT count(DISTINCT day), count(*) FROM historical_validation.replay_days "
            "WHERE symbol='SI@CONT'"
        ).fetchone()
    assert (days, total) == (processed, processed)
    assert not ReplayRepository(Database(url)).advance("SI@CONT", as_of)
