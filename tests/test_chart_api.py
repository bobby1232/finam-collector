import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import chart_api
from app.db import Database
from app.main import app


def test_chart_validates_instrument_interval_and_cursor(monkeypatch):
    monkeypatch.setattr(
        chart_api, "INSTRUMENTS", [SimpleNamespace(symbol="SI@CONT", timeframe="TIME_FRAME_M1")]
    )
    client = TestClient(app)
    url = "/api/chart/candles"
    assert client.get(url, params={"symbol": "UNKNOWN@CETS"}).status_code == 404
    assert client.get(url, params={"symbol": "SI@CONT", "interval": "1d"}).status_code == 422
    assert client.get(url, params={"symbol": "SI@CONT", "limit": 1001}).status_code == 422
    assert client.get(url, params={"symbol": "SI@CONT", "before": 1}).status_code == 422
    upper_bound = {"symbol": "SI@CONT", "interval": "1D", "before": 253402300799}
    assert client.get(url, params=upper_bound).status_code == 422
    assert client.get(url, params={"symbol": "SI@CONT", "before": 0, "since": 0}).status_code == 422


@pytest.fixture
def chart_db(monkeypatch):
    url = os.getenv("CHART_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set CHART_TEST_DATABASE_URL to an isolated PostgreSQL database")
    database = Database(url)
    database.init_schema()
    symbol = "FIXTURE@TEST"
    monkeypatch.setattr(
        chart_api, "INSTRUMENTS", [SimpleNamespace(symbol=symbol, timeframe="TIME_FRAME_M1")]
    )
    monkeypatch.setattr(chart_api, "DATABASE_URL", url)

    # Moscow midnight. 1,201 dense bars followed by three sparse minutes.
    start = datetime(2024, 1, 1, 21, tzinfo=UTC)
    offsets = [*range(1201), 1439, 1440, 1442]
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO candles (ticker, timeframe, ts, open, high, low, close, volume, source)
                VALUES (%s, 'TIME_FRAME_M1', %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                [
                    (
                        symbol,
                        start + timedelta(minutes=offset),
                        offset + 5,
                        offset + 9,
                        offset + 2,
                        offset + 6,
                        None if offset == 1442 else 3,
                        "moex" if offset == 1440 else "finam",
                    )
                    for offset in offsets
                ],
            )
    return symbol, start


@pytest.mark.parametrize("interval", chart_api.MINUTES)
def test_chart_aggregates_and_pages_without_omitting_minutes(chart_db, interval):
    symbol, start = chart_db
    client = TestClient(app)
    url = "/api/chart/candles"
    params = {"symbol": symbol, "interval": interval, "limit": 2}
    response = client.get(url, params=params)
    assert response.status_code == 200
    latest = response.json()
    width = chart_api.MINUTES[interval]
    last_time = int(start.timestamp()) + (1442 // width) * width * 60
    final = latest["bars"][-1]
    assert final["time"] == last_time
    assert final["high"] == 1451
    assert final["close"] == 1448
    assert final["volume"] is None
    if width >= 3:
        assert final["minute_count"] == 2  # 00:01 is absent.
        assert final["source"] == "mixed"
        assert final["open"] == 1445
        assert final["low"] == 1442
    else:
        assert final["minute_count"] == 1
        assert final["source"] == "finam"
        assert final["open"] == 1447
        assert final["low"] == 1444
    assert latest["next_before"] == latest["bars"][0]["time"]

    older = client.get(url, params={**params, "before": latest["next_before"]}).json()
    assert len(older["bars"]) == 2
    assert older["bars"][-1]["time"] < latest["bars"][0]["time"]
    dense = older["bars"][0]
    assert dense["minute_count"] == width
    assert dense["volume"] == 3 * width
    assert dense["close"] - dense["open"] == width

    tail = client.get(url, params={**params, "since": last_time}).json()
    assert tail["bars"] == [final]
    assert tail["next_before"] is None

    earliest = client.get(url, params={**params, "before": int(start.timestamp())}).json()
    assert earliest["bars"] == []
    assert earliest["next_before"] is None


@pytest.mark.parametrize(("interval", "count"), [("1D", 2), ("1W", 1204), ("1M", 1204)])
def test_chart_calendar_periods(chart_db, interval, count):
    symbol, start = chart_db
    client = TestClient(app)
    url = "/api/chart/candles"
    params = {"symbol": symbol, "interval": interval, "limit": 1}
    latest = client.get(url, params=params).json()
    final = latest["bars"][-1]
    expected = start + timedelta(days=1 if interval == "1D" else -1)
    assert final["time"] == int(expected.timestamp())
    assert final["minute_count"] == count
    assert final["volume"] is None
    assert final["complete"]
    assert final["trading_date"] is None
    assert final["end_time"] > final["time"]
    assert latest["session_basis"] == "calendar_fallback"
    if interval == "1D":
        previous = client.get(url, params={**params, "before": latest["next_before"]}).json()
        assert previous["bars"][0]["time"] == int(start.timestamp())
        assert previous["next_before"] is None


def test_chart_date_jump_and_metadata(chart_db):
    symbol, start = chart_db
    client = TestClient(app)
    response = client.get(
        "/api/chart/candles",
        params={
            "symbol": symbol,
            "interval": "1m",
            "around": int(start.timestamp()) + 600,
            "limit": 3,
        },
    )
    stamps = [bar["time"] for bar in response.json()["bars"]]
    assert stamps == [int(start.timestamp()) + minute * 60 for minute in [8, 9, 10]]
    info = client.get(f"/api/chart/instruments/{symbol}").json()
    assert info["symbol"] == symbol
    assert info["earliest_available_candle"] == int(start.timestamp())
    assert info["latest_available_candle"] == int(start.timestamp()) + 1442 * 60
    assert info["tick_size"] is None  # Unknown exchange: do not infer tick size from prices.
    assert "1M" in info["available_timeframes"]
    assert [
        row["symbol"] for row in client.get("/api/chart/instruments").json()["instruments"]
    ] == [symbol]
    status = client.get("/api/chart/market-status", params={"symbol": symbol}).json()
    assert status["session_status"] == "unknown"
    assert status["data_source"] == "finam"
    assert status["data_freshness_seconds"] > 0


def test_futures_evening_and_weekend_trade_date_rules(chart_db, monkeypatch):
    symbol = "SESSION@RTSX"
    monkeypatch.setattr(
        chart_api, "INSTRUMENTS", [SimpleNamespace(symbol=symbol, timeframe="TIME_FRAME_M1")]
    )
    # Friday before ETS, Monday after ETS, then a weekend session after ETS.
    minutes = [
        ("2026-03-20T15:40:00Z", 5),
        ("2026-03-20T16:00:00Z", 10),
        ("2026-03-23T06:00:00Z", 20),
        ("2026-03-23T16:00:00Z", 30),
        ("2026-03-28T07:01:00Z", 40),
        ("2026-03-30T06:00:00Z", 50),
    ]
    with psycopg.connect(chart_api.DATABASE_URL) as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO candles (
                ticker, timeframe, ts, open, high, low, close, volume, source, contract
            )
            VALUES (%s, 'TIME_FRAME_M1', %s, %s, %s, %s, %s, 1, 'finam', %s)
            ON CONFLICT DO NOTHING
            """,
            [(symbol, ts, price, price, price, price, "FixtureZ6@RTSX") for ts, price in minutes],
        )
    client = TestClient(app)
    params = {"symbol": symbol, "interval": "1D"}
    daily = client.get("/api/chart/candles", params=params).json()["bars"]
    assert [bar["trading_date"] for bar in daily] == ["2026-03-20", "2026-03-23", "2026-03-30"]
    assert [(bar["open"], bar["close"], bar["volume"]) for bar in daily] == [
        (5, 5, 1),
        (10, 30, 3),
        (40, 50, 2),
    ]
    assert [bar["contract"] for bar in daily] == ["FixtureZ6@RTSX"] * 3

    intraday = client.get("/api/chart/candles", params={**params, "interval": "4h"}).json()["bars"]
    assert intraday[0]["end_time"] == int(
        datetime.fromisoformat("2026-03-20T18:45+03:00").timestamp()
    )
    assert intraday[1]["time"] == int(datetime.fromisoformat("2026-03-20T19:00+03:00").timestamp())
    assert intraday[1]["trading_date"] == "2026-03-23"


def test_session_has_explicit_break_and_closure():
    from app.chart_sessions import session_status

    assert session_status("futures", datetime.fromisoformat("2025-12-01T14:02+03:00"))[0] == "break"
    assert (
        session_status("futures", datetime.fromisoformat("2026-12-05T13:02+03:00"))[0] == "closed"
    )
    assert session_status("futures", datetime.fromisoformat("2026-12-01T14:02+03:00"))[0] == "open"


def test_market_stream_sends_tail_and_explicit_recovery_cursor(chart_db):
    symbol, start = chart_db
    since = int(start.timestamp()) + 1440 * 60
    with TestClient(app).websocket_connect(
        f"/ws/market-data?symbol={symbol}&interval=1m&since={since}",
        headers={"origin": "http://testserver"},
    ) as stream:
        recovered = stream.receive_json()
        assert recovered["type"] == "candles"
        assert recovered["sequence"] == 0
        assert [bar["time"] for bar in recovered["bars"]] == [since, since + 120]
        tail = stream.receive_json()
        assert tail["type"] == "candles"
        assert tail["sequence"] == 1
        assert tail["next_before"] is None
        assert tail["bars"][-1]["time"] == since + 120


def test_market_stream_refuses_cross_origin(monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    monkeypatch.setattr(
        chart_api, "INSTRUMENTS", [SimpleNamespace(symbol="SI@CONT", timeframe="TIME_FRAME_M1")]
    )
    with (
        pytest.raises(WebSocketDisconnect) as error,
        TestClient(app).websocket_connect(
            "/ws/market-data?symbol=SI@CONT&interval=1m",
            headers={"origin": "https://example.com"},
        ),
    ):
        pytest.fail("Cross-origin WebSocket connection was accepted")
    assert error.value.code == 1008


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2023-12-01T06:59+03:00", "auction"),
        ("2025-11-25T09:59+03:00", "auction"),
        ("2026-11-30T08:59+03:00", "auction"),
        ("2026-11-30T09:00+03:00", "main"),
    ],
)
def test_currency_schedule_revisions(timestamp, expected):
    from app.chart_sessions import sessions

    stamp = datetime.fromisoformat(timestamp)
    minute = stamp.hour * 60 + stamp.minute
    [period] = [
        item for item in sessions("currency", stamp.date()) if item.start <= minute < item.end
    ]
    assert period.name == expected
    assert period.trading_date == stamp.date()


def test_market_stream_revises_older_candle_and_completes_previous_bucket(chart_db, monkeypatch):
    symbol = "LIVE@FIXTURE"
    monkeypatch.setattr(
        chart_api, "INSTRUMENTS", [SimpleNamespace(symbol=symbol, timeframe="TIME_FRAME_M1")]
    )
    monkeypatch.setattr(chart_api, "_poll_seconds", lambda _: 0.02)

    class Clock(datetime):
        value = datetime(2026, 12, 1, 16, 0, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    monkeypatch.setattr(chart_api, "datetime", Clock)
    start = Clock.value.replace(second=0)
    previous = start - timedelta(minutes=1)
    with psycopg.connect(chart_api.DATABASE_URL) as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO candles (ticker, timeframe, ts, open, high, low, close, volume, source)
            VALUES (%s, 'TIME_FRAME_M1', %s, 2, 4, 2, 3, 5, 'finam')
            ON CONFLICT (ticker,timeframe,ts) DO UPDATE SET close = 3
            """,
            [(symbol, previous), (symbol, start)],
        )
    with TestClient(app).websocket_connect(
        f"/ws/market-data?symbol={symbol}&interval=1m"
    ) as stream:
        first = stream.receive_json()
        assert [bar["complete"] for bar in first["bars"]] == [True, False]
        assert [bar["close"] for bar in first["bars"]] == [3, 3]
        with psycopg.connect(chart_api.DATABASE_URL) as conn:
            conn.execute(
                "UPDATE candles SET close=4, updated_at=clock_timestamp() "
                "WHERE ticker=%s AND ts=%s",
                (symbol, previous),
            )
        revised = stream.receive_json()
        assert revised["sequence"] == first["sequence"] + 1
        assert [bar["close"] for bar in revised["bars"]] == [4, 3]
        assert len({bar["time"] for bar in revised["bars"]}) == 2

        # No new ingestion is needed for the previous period to become complete.
        Clock.value += timedelta(minutes=1)
        completed = stream.receive_json()
        assert [bar["complete"] for bar in completed["bars"]] == [True, True]
