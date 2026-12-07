"""Integration with an isolated PostgreSQL test database."""

import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from app import flow_history
from app.db import Database
from app.hmse_features import Calendar
from app.hmse_research import ResearchRequest, research
from app.hmse_store import Repository

SYMBOL = "SI@CONT"
CONTRACT = "SiZ6@RTSX"


def seed(db, first, last):
    calendar = Calendar(SYMBOL, first, last)
    with psycopg.connect(db.url) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO candles
                (ticker,timeframe,ts,open,high,low,close,volume,source,contract)
            SELECT %s,'TIME_FRAME_M1',t,price,price+60,price-55,price+3,volume,'moex',%s
            FROM unnest(%s::timestamptz[],%s::timestamptz[]) AS windows(a,b)
            CROSS JOIN LATERAL generate_series(a,b-interval '1 minute',interval '1 minute') t
            CROSS JOIN LATERAL (
                SELECT 83200+120*sin(extract(epoch FROM t)/1800)+50*sin(extract(epoch FROM t)/360)
                       AS price, 30+20*sin(extract(epoch FROM t)/3000) AS volume
            ) p ON CONFLICT DO NOTHING
            """,
            (SYMBOL, CONTRACT, calendar.starts, calendar.ends),
        )
        return cur.rowcount


def test_real_postgres_replay_and_90_days():
    url = os.environ.get("HMSE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set HMSE_TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Database(url)
    db.init_schema()
    repository = Repository(db)
    repository.migrate()
    repository.migrate()
    old = date(2026, 9, 15)
    for start in (old, date(2026, 11, 25), date(2026, 12, 7)):
        seed(db, start - timedelta(days=1), start + timedelta(days=1))
    now = datetime(2026, 12, 8, 17, tzinfo=UTC)
    cut = datetime(2026, 12, 7, 10, 15, tzinfo=UTC)
    # The existing flow worker materializes only minutes with candles of
    # the actual contract, and ignores events after the feature cutoff.
    with psycopg.connect(url) as conn:
        conn.execute(
            """
            INSERT INTO candles (ticker,timeframe,ts,open,high,low,close,volume)
            SELECT %s,timeframe,ts,open,high,low,close,volume FROM candles
            WHERE ticker=%s AND ts >= %s AND ts < %s ON CONFLICT DO NOTHING
            """,
            (CONTRACT, SYMBOL, cut - timedelta(hours=2), cut + timedelta(minutes=1)),
        )
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO market_trades (ticker,trade_id,ts,price,size,side)
                VALUES (%s,%s,%s,83200,%s,%s) ON CONFLICT DO NOTHING
                """,
                [
                    (CONTRACT, "hmse-1", cut - timedelta(minutes=2), 8, "buy"),
                    (CONTRACT, "hmse-2", cut - timedelta(seconds=7), 3, "sell"),
                    (CONTRACT, "hmse-future", cut + timedelta(seconds=1), 200, "sell"),
                ],
            )
            cur.executemany(
                """
                INSERT INTO open_interest_samples (ticker,ts,open_interest)
                VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
                """,
                [
                    (CONTRACT, cut - timedelta(minutes=3), 100),
                    (CONTRACT, cut - timedelta(minutes=1), 102),
                ],
            )
    assert flow_history.materialize(db, CONTRACT, cut, cut + timedelta(minutes=1))
    for day in (old, date(2026, 11, 24), date(2026, 11, 25), date(2026, 12, 7), date(2026, 12, 8)):
        assert repository.materialize(SYMBOL, day, now)
    with repository.connection(read_only=True) as conn:
        initial = repository.status(conn, SYMBOL)
    assert repository.materialize(SYMBOL, old, now)
    with repository.connection(read_only=True) as conn:
        repeated = repository.status(conn, SYMBOL)
    assert initial["observations"] == repeated["observations"]
    assert initial["complete_outcomes"] == repeated["complete_outcomes"]
    result = research(
        repository,
        ResearchRequest(
            symbol=SYMBOL,
            mode="EXACT",
            feature_filters={"rsi14_5m": {"min": 0}},
            as_of="2026-12-07T13:18:00+03:00",
            horizons=["5m", "60m", "1d"],
            top_n=5,
        ),
        now,
    )
    assert result["observations"] > 500
    assert result["coverage"]["candles"]["observed_minutes"] > 500
    diagnostic = result["diagnostics"]
    assert diagnostic["features"] == result["observations"]
    assert diagnostic["candidates"] == diagnostic["features"] - 1
    assert diagnostic["filtered"] == result["levels"][0]["matches"] > 0
    assert result["coverage"]["days_with_feature_diagnostics"] > 0
    assert result["actual_depth_days"] > 80
    assert result["reference"]["closed_at"].minute == 15
    reference = result["reference"]["features"]
    for key in ("rsi14_5m", "ema20", "ema50", "atr14", "volume", "relative_volume_20"):
        assert reference[key] > 0
    assert reference["delta"] == 5
    assert reference["cumulative_delta"] == 5
    assert reference["oi_delta_pct"] == pytest.approx(2)

    level = result["levels"][0]
    assert level["horizons"]["5m"]["independent_episodes"] > 30
    assert (
        level["horizons"]["60m"]["independent_episodes"]
        < level["horizons"]["5m"]["independent_episodes"]
    )
    assert all(x["observed_at"] < result["reference"]["closed_at"] for x in level["episodes"])
    custom = research(
        repository,
        ResearchRequest(
            symbol=SYMBOL,
            mode="ADAPTIVE",
            feature_filters={"rsi14_5m": {"min": 80, "max": 81}},
            lookback_days=30,
            horizons=["7m"],
            price_barriers=[19],
            top_n=1,
        ),
        now,
    )
    assert custom["levels"][0]["level"] == "EXACT"
    assert "19.0" in custom["levels"][0]["horizons"]["7m"]["barriers"]
