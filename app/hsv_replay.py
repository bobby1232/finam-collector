"""Independent historical Premium reconstruction, persisted by UTC day."""

import asyncio
import logging
from bisect import bisect_left
from datetime import UTC, datetime, time, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finam_mcp.analytics import INTERVAL_SECONDS
from telegram_signals.hsv import HORIZONS, VERSION, fingerprint, outcome
from telegram_signals.reports.market import build_report
from telegram_signals.reports.schema import Candle, PremiumSnapshot
from telegram_signals.rules import metrics

from .decision import (
    BIAS_THRESHOLD,
    SCORE_NEUTRAL,
    compute_score,
    evaluate_candle_factors,
    evaluate_order_flow_factors,
)

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE SCHEMA IF NOT EXISTS historical_validation;
CREATE TABLE IF NOT EXISTS historical_validation.signals (
    symbol text NOT NULL,
    version text NOT NULL,
    signal_at timestamptz NOT NULL,
    profile jsonb NOT NULL,
    outcome jsonb,
    outcome_available_at timestamptz NOT NULL,
    PRIMARY KEY (symbol, version, signal_at)
);
CREATE TABLE IF NOT EXISTS historical_validation.replay_days (
    symbol text NOT NULL,
    version text NOT NULL,
    day date NOT NULL,
    minute_count integer NOT NULL,
    signal_count integer NOT NULL,
    eligible_count integer NOT NULL,
    source_revision timestamptz,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, version, day)
);
"""
LOOKBACK = timedelta(days=90)
WARMUP = timedelta(days=60)
HORIZON = timedelta(minutes=HORIZONS[-1] + 1)


def midnight(day):
    return datetime.combine(day, time(), tzinfo=UTC)


def clean(row):
    return {
        **row,
        **{
            key: float(row[key]) if row[key] is not None else None
            for key in ("open", "high", "low", "close", "volume")
        },
    }


def frames_at(frames, stamps, now):
    result = {}
    for frame, rows in frames.items():
        width = timedelta(seconds=INTERVAL_SECONDS[frame])
        end = bisect_left(stamps[frame], now - width + timedelta(microseconds=1))
        result[frame] = rows[max(0, end - 500):end]
    return result


def reconstruct(symbol, now, rows, minute):
    if any(len(rows[frame]) < 200 for frame in ("5m", "15m", "1h")):
        return None
    values = {frame: metrics(bars) for frame, bars in rows.items()}
    factors, _ = evaluate_candle_factors(rows["15m"], rows["1h"])
    factors += evaluate_order_flow_factors(rows["15m"], None, None, None, now)
    score = compute_score(factors)["value"]
    action = "WAIT"
    if score >= SCORE_NEUTRAL + BIAS_THRESHOLD:
        action = "LONG_BIAS"
    elif score <= SCORE_NEUTRAL - BIAS_THRESHOLD:
        action = "SHORT_BIAS"
    candles = {
        frame: tuple(
            Candle(
                bar["timestamp"],
                bar["open"],
                bar["high"],
                bar["low"],
                bar["close"],
                bar["volume"],
                True,
                bar["minute_count"] == INTERVAL_SECONDS[frame] // 60
                and bar["first_minute"] == bar["timestamp"],
            )
            for bar in bars[-61:]
        )
        for frame, bars in rows.items()
    }
    return PremiumSnapshot(
        symbol, now, minute["timestamp"], minute["close"], candles, values,
        tick_size=1, rub_per_point=1, engine_action=action, symbol_error=False,
        quote_source=minute.get("source"),
    )


def replay_day(symbol, day, frames, minutes, as_of):
    """Fixed 15-minute observation cadence; no published reports are used."""
    start = midnight(day)
    stop = start + timedelta(days=1)
    stamps = {frame: [bar["timestamp"] for bar in rows] for frame, rows in frames.items()}
    minute_times = [bar["timestamp"] for bar in minutes]
    previous = None
    result = []
    last_key = None
    # Include prior observation for scenarios crossing midnight.
    for minute in minutes:
        now = minute["timestamp"] + timedelta(minutes=1)
        if not start - timedelta(minutes=15) <= now < stop or now.minute % 15 != 1:
            continue
        rows = frames_at(frames, stamps, now)
        current = reconstruct(symbol, now, rows, minute)
        if current is None:
            previous = None
            last_key = None
            continue
        report = build_report(current, previous)
        previous = current
        profile = fingerprint(current, report)
        if profile is None:
            last_key = None
            continue
        key = (report.status, report.side, profile["stop"], profile["tp1"], profile["tp2"])
        if key == last_key:
            continue
        last_key = key
        if now < start:
            continue
        first = now + timedelta(minutes=1)
        end = first + timedelta(minutes=HORIZONS[-1])
        left = bisect_left(minute_times, first)
        right = bisect_left(minute_times, end)
        observed = outcome(profile, minutes[left:right], as_of)
        result.append((now, profile, observed, end))
    return result


class ReplayRepository:
    def __init__(self, db):
        self.db = db

    def init(self):
        with psycopg.connect(self.db.url) as conn:
            conn.execute(SCHEMA)

    def advance(self, symbol, now):
        """One day per pass; atomic replacement, restart-safe checkpoint."""
        earliest = (now - LOOKBACK).date()
        latest = (now - HORIZON - timedelta(days=1)).date()
        if latest < earliest:
            return False
        with psycopg.connect(self.db.url, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT d::date AS day
                FROM generate_series(%s::date, %s::date, interval '1 day') AS d
                LEFT JOIN historical_validation.replay_days r
                  ON r.day = d::date AND r.symbol = %s AND r.version = %s
                WHERE r.day IS NULL OR (
                    r.processed_at < now() - interval '1 day' AND EXISTS (
                        SELECT 1 FROM candles c
                        WHERE c.ticker = %s AND c.timeframe = 'TIME_FRAME_M1'
                          AND c.ts >= d::date::timestamp AT TIME ZONE 'UTC'
                              - interval '60 days'
                          AND c.ts < d::date::timestamp AT TIME ZONE 'UTC'
                              + interval '35 hours'
                          AND c.updated_at > r.processed_at
                    )
                )
                ORDER BY (r.day IS NOT NULL), d LIMIT 1
                """,
                (earliest, latest, symbol, VERSION, symbol),
            ).fetchone()
            if row is None:
                return False
            day = row["day"]
            start = midnight(day)
            stop = start + timedelta(days=1)
            lock = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"hsv:{symbol}:{VERSION}:{day}",),
            ).fetchone()
            if not lock["locked"]:
                return False
            frames = {
                frame: [
                    clean(bar)
                    for bar in self.db.analytics_bars(
                        symbol, frame, start - WARMUP, stop, 20000
                    )
                ]
                for frame in ("5m", "15m", "1h")
            }
            minutes = [
                clean(bar)
                for bar in self.db.analytics_bars(
                    symbol, "1m", start - timedelta(minutes=30), stop + HORIZON, 3000
                )
            ]
            rows = replay_day(symbol, day, frames, minutes, now)
            conn.execute(
                """
                DELETE FROM historical_validation.signals
                WHERE symbol=%s AND version=%s AND signal_at >= %s AND signal_at < %s
                """,
                (symbol, VERSION, start, stop),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO historical_validation.signals
                      (symbol,version,signal_at,profile,outcome,outcome_available_at)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (symbol, VERSION, at, Jsonb(profile),
                         Jsonb(result) if result is not None else None, end)
                        for at, profile, result, end in rows
                    ],
                )
            conn.execute(
                """
                INSERT INTO historical_validation.replay_days
                    (symbol,version,day,minute_count,signal_count,eligible_count,processed_at)
                VALUES (%s,%s,%s,%s,%s,%s,now())
                ON CONFLICT (symbol,version,day) DO UPDATE SET
                    minute_count=excluded.minute_count,
                    signal_count=excluded.signal_count,
                    eligible_count=excluded.eligible_count,
                    processed_at=excluded.processed_at
                """,
                (
                    symbol, VERSION, day,
                    sum(start <= bar["timestamp"] < stop for bar in minutes),
                    len(rows), sum(result is not None for _, _, result, _ in rows),
                ),
            )
        return True

    def candidates(self, symbol, side, status, as_of):
        with psycopg.connect(self.db.url, row_factory=dict_row) as conn:
            coverage = conn.execute(
                """
                SELECT count(*) AS days, min(day) AS first_day, max(day) AS last_day,
                       coalesce(sum(minute_count),0) AS minutes
                FROM historical_validation.replay_days
                WHERE symbol=%s AND version=%s AND day >= %s
                """,
                (symbol, VERSION, (as_of - LOOKBACK).date()),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT profile,outcome,outcome_available_at
                FROM historical_validation.signals
                WHERE symbol=%s AND version=%s AND signal_at >= %s
                  AND signal_at < %s AND outcome_available_at <= %s
                  AND profile->>'side'=%s AND profile->>'status'=%s
                ORDER BY signal_at
                """,
                (symbol, VERSION, as_of - LOOKBACK, as_of, as_of, side, status),
            ).fetchall()
        return {"version": VERSION, "coverage": coverage, "rows": rows}


async def replay_loop(db, symbols):
    repository = ReplayRepository(db)
    while True:
        try:
            await asyncio.to_thread(repository.init)
            worked = False
            for symbol in symbols:
                worked |= await asyncio.to_thread(repository.advance, symbol, datetime.now(UTC))
            await asyncio.sleep(2 if worked else 300)
        except Exception:
            LOG.exception("HSV replay failed")
            await asyncio.sleep(60)
