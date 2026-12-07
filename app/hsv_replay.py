"""Independent historical Premium reconstruction, persisted by UTC day."""

import asyncio
import json
import logging
from bisect import bisect_left
from collections import Counter
from datetime import UTC, datetime, time, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finam_mcp.analytics import INTERVAL_SECONDS
from telegram_signals.hsv import (
    HORIZONS,
    MINUTE,
    VERSION,
    fingerprint_with_reason,
    outcome_with_reason,
)
from telegram_signals.reports.market import build_report
from telegram_signals.reports.schema import Candle, PremiumSnapshot
from telegram_signals.report_config import historical_lookback_days
from telegram_signals.rules import metrics

from .chart_sessions import MOSCOW
from .decision import (
    BIAS_THRESHOLD,
    SCORE_NEUTRAL,
    compute_score,
    evaluate_candle_factors,
    evaluate_order_flow_factors,
)
from .hmse_features import Calendar, finite_bar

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
ALTER TABLE historical_validation.signals ADD COLUMN IF NOT EXISTS outcome_reason text;
ALTER TABLE historical_validation.replay_days ADD COLUMN IF NOT EXISTS diagnostics jsonb;
"""
def lookback() -> timedelta:
    return timedelta(days=historical_lookback_days())


WARMUP = timedelta(days=60)
FORWARD_BUFFER = timedelta(days=14)


def midnight(day):
    return datetime.combine(day, time(), tzinfo=UTC)


def frames_at(frames, stamps, now, contract=None):
    result = {}
    for frame, rows in frames.items():
        width = timedelta(seconds=INTERVAL_SECONDS[frame])
        end = bisect_left(stamps[frame], now - width + timedelta(microseconds=1))
        window = rows[max(0, end - 500) : end]
        if contract is not None:
            first = len(window)
            while (
                first
                and window[first - 1]["contract"] == contract
                and window[first - 1]["valid_ohlc"]
            ):
                first -= 1
            window = window[first:]
        result[frame] = window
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
        symbol,
        now,
        minute["timestamp"],
        minute["close"],
        candles,
        values,
        tick_size=1,
        rub_per_point=1,
        engine_action=action,
        symbol_error=False,
        quote_source=minute.get("source"),
    )


def trading_minutes(symbol, start, end):
    calendar = Calendar(symbol, start.astimezone(MOSCOW).date(), end.astimezone(MOSCOW).date())
    return [
        left + offset * MINUTE
        for left, right in zip(calendar.starts, calendar.ends, strict=True)
        for offset in range((right - left) // MINUTE)
        if start <= left + offset * MINUTE < end
    ]


def mature_day(symbol, now):
    # Only checkpoint days whose last possible observation has 600 closed market minutes.
    closed = trading_minutes(symbol, now - FORWARD_BUFFER, now.replace(second=0, microsecond=0))
    return (
        closed[-HORIZONS[-1]].astimezone(UTC).date() - timedelta(days=1)
        if len(closed) >= HORIZONS[-1]
        else None
    )


def replay_day(symbol, day, frames, minutes, as_of):
    """Fixed 15-minute observation cadence; no published reports are used."""
    start = midnight(day)
    stop = start + timedelta(days=1)
    stamps = {frame: [bar["timestamp"] for bar in rows] for frame, rows in frames.items()}
    minute_times = [bar["timestamp"] for bar in minutes]
    schedule = trading_minutes(symbol, start - timedelta(minutes=15), stop + FORWARD_BUFFER)
    scheduled = set(schedule)
    previous = None
    result = []
    counts = Counter()
    exclusions = Counter()
    last_key = None
    # Include prior observation for scenarios crossing midnight.
    for minute in minutes:
        now = minute["timestamp"] + timedelta(minutes=1)
        if not start - timedelta(minutes=15) <= now < stop or now.minute % 15 != 1:
            continue
        inside = now >= start
        if inside:
            counts["cadence"] += 1
        contract = minute.get("contract")
        if not contract or not minute["valid_ohlc"] or minute["timestamp"] not in scheduled:
            if inside:
                reason = (
                    "UNKNOWN_CONTRACT"
                    if not contract
                    else "INVALID_SOURCE_CANDLE"
                    if not minute["valid_ohlc"]
                    else "OUTSIDE_CALENDAR"
                )
                exclusions[reason] += 1
            previous = last_key = None
            continue
        rows = frames_at(frames, stamps, now, contract)
        if last_key is not None and last_key[0] != contract:
            previous = last_key = None
        current = reconstruct(symbol, now, rows, minute)
        if current is None:
            if inside:
                exclusions["INSUFFICIENT_WARMUP"] += 1
            previous = None
            last_key = None
            continue
        report = build_report(current, previous)
        previous = current
        if inside:
            counts["features"] += 1
        profile, reason = fingerprint_with_reason(current, report)
        if profile is None:
            if inside:
                exclusions[reason] += 1
            last_key = None
            continue
        key = (
            contract,
            report.status,
            report.side,
            profile["zone_low"],
            profile["zone_high"],
            profile["entry"],
            profile["stop"],
            profile["tp1"],
            profile["tp2"],
        )
        if key == last_key:
            if inside:
                exclusions["DUPLICATE_SCENARIO"] += 1
            continue
        last_key = key
        if now < start:
            continue
        index = bisect_left(schedule, now)
        expected = schedule[index : index + HORIZONS[-1]]
        if len(expected) < HORIZONS[-1]:
            exclusions["IMMATURE_OUTCOME_WINDOW"] += 1
            continue
        end = expected[-1] + MINUTE
        left = bisect_left(minute_times, now)
        right = bisect_left(minute_times, end)
        profile["actual_contract"] = contract
        observed, reason = outcome_with_reason(profile, minutes[left:right], as_of, expected)
        result.append((now, profile, observed, end, reason))
    return result, {**counts, "excluded": dict(exclusions)}


def replay_error_code(error):
    # SQLSTATE is stable and carries no SQL, DSN, role or bound parameters.
    state = getattr(error, "sqlstate", None)
    if state in {"42P01", "3F000"}:
        return "HSV_TABLE_MISSING"
    if state in {"42703", "42804", "42883", "42809"}:
        return "HSV_SCHEMA_INCOMPATIBLE"
    if state == "57014":
        return "HSV_DATABASE_TIMEOUT"
    if isinstance(error, psycopg.OperationalError):
        return "HSV_DATABASE_UNAVAILABLE"
    if isinstance(error, psycopg.Error):
        return "HSV_SQL_ERROR"
    return "HSV_INTERNAL_ERROR"


class ReplayRepository:
    def __init__(self, db):
        self.db = db

    def init(self):
        with psycopg.connect(self.db.url, connect_timeout=5) as conn:
            conn.execute("SET LOCAL lock_timeout = '2s'")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('hsv:migrate'))")
            conn.execute(SCHEMA)

    def advance(self, symbol, now):
        """One day per pass; atomic replacement, restart-safe checkpoint."""
        earliest = (now - lookback()).date()
        latest = mature_day(symbol, now)
        if latest is None or latest < earliest:
            return False
        with psycopg.connect(self.db.url, row_factory=dict_row, connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute("SET LOCAL statement_timeout = '60s'")
            first = conn.execute(
                """SELECT min(ts) AS first FROM candles
                   WHERE ticker=%s AND timeframe='TIME_FRAME_M1' AND ts < %s""",
                (symbol, now),
            ).fetchone()["first"]
            if first is None:
                return False
            earliest = max(earliest, first.astimezone(UTC).date())
            row = conn.execute(
                """
                SELECT d::date AS day
                FROM generate_series(%s::date, %s::date, interval '1 day') AS d
                LEFT JOIN historical_validation.replay_days r
                  ON r.day = d::date AND r.symbol = %s AND r.version = %s
                WHERE r.day IS NULL OR r.diagnostics IS NULL OR (
                    r.processed_at < now() - interval '1 day' AND EXISTS (
                        SELECT 1 FROM candles c
                        WHERE c.ticker = %s AND c.timeframe = 'TIME_FRAME_M1'
                          AND c.ts >= d::date::timestamp AT TIME ZONE 'UTC'
                              - interval '60 days'
                          AND c.ts < d::date::timestamp AT TIME ZONE 'UTC'
                              + interval '15 days'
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
                    finite_bar(bar)
                    for bar in self.db.analytics_bars(
                        symbol, frame, start - WARMUP, stop, 20000, connection=conn
                    )
                ]
                for frame in ("5m", "15m", "1h")
            }
            minutes = [
                finite_bar(bar)
                for bar in self.db.analytics_bars(
                    symbol,
                    "1m",
                    start - timedelta(minutes=30),
                    min(stop + FORWARD_BUFFER, now),
                    16 * 1440,
                    connection=conn,
                )
            ]
            rows, diagnostics = replay_day(symbol, day, frames, minutes, now)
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
                      (symbol,version,signal_at,profile,outcome,outcome_available_at,outcome_reason)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            symbol,
                            VERSION,
                            at,
                            Jsonb(profile),
                            Jsonb(result) if result is not None else None,
                            end,
                            reason,
                        )
                        for at, profile, result, end, reason in rows
                    ],
                )
            conn.execute(
                """
                INSERT INTO historical_validation.replay_days
                    (symbol,version,day,minute_count,signal_count,eligible_count,diagnostics,processed_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,now())
                ON CONFLICT (symbol,version,day) DO UPDATE SET
                    minute_count=excluded.minute_count,
                    signal_count=excluded.signal_count,
                    eligible_count=excluded.eligible_count,
                    diagnostics=excluded.diagnostics,
                    processed_at=excluded.processed_at
                """,
                (
                    symbol,
                    VERSION,
                    day,
                    sum(start <= bar["timestamp"] < stop for bar in minutes),
                    len(rows),
                    sum(result is not None for _, _, result, _, _ in rows),
                    Jsonb(diagnostics),
                ),
            )
        return True

    def candidates(self, symbol, side, status, as_of):
        with psycopg.connect(self.db.url, row_factory=dict_row, connect_timeout=3) as conn:
            conn.read_only = True
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute("SET LOCAL statement_timeout = '8s'")
            coverage = conn.execute(
                """
                SELECT count(*) AS days, min(day) AS first_day, max(day) AS last_day,
                       count(*) FILTER (WHERE minute_count > 0) AS days_with_candles,
                       coalesce(sum(minute_count),0) AS minutes
                FROM historical_validation.replay_days
                WHERE symbol=%s AND version=%s AND day >= %s AND day <= %s
                """,
                (
                    symbol,
                    VERSION,
                    (as_of - lookback()).astimezone(UTC).date(),
                    as_of.astimezone(UTC).date(),
                ),
            ).fetchone()
            day_rows = conn.execute(
                """
                SELECT diagnostics
                FROM historical_validation.replay_days
                WHERE symbol=%s AND version=%s AND day BETWEEN %s AND %s
                """,
                (
                    symbol,
                    VERSION,
                    (as_of - lookback()).astimezone(UTC).date(),
                    as_of.astimezone(UTC).date(),
                ),
            ).fetchall()
            replay_exclusions = Counter()
            calculated = cadence = 0
            for record in day_rows:
                diagnostics = record["diagnostics"] or {}
                replay_exclusions.update(diagnostics.get("excluded", {}))
                calculated += diagnostics.get("features", 0)
                cadence += diagnostics.get("cadence", 0)
            inventory = conn.execute(
                """
                SELECT count(*) AS n, count(*) FILTER (WHERE contract IS NULL) AS unlabelled,
                       min(ts) AS first_at, max(ts) AS last_at
                FROM candles WHERE ticker=%s AND timeframe='TIME_FRAME_M1'
                    AND ts >= %s AND ts < %s
                """,
                (symbol, as_of - lookback(), as_of.replace(second=0, microsecond=0)),
            ).fetchone()
            scenarios = conn.execute(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE outcome IS NOT NULL) AS with_outcome,
                       count(*) FILTER (WHERE outcome_available_at > %s) AS immature
                FROM historical_validation.signals
                WHERE symbol=%s AND version=%s AND signal_at >= %s AND signal_at < %s
                """,
                (as_of, symbol, VERSION, as_of - lookback(), as_of),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT profile,outcome,outcome_available_at,outcome_reason
                FROM historical_validation.signals
                WHERE symbol=%s AND version=%s AND signal_at >= %s
                  AND signal_at < %s AND outcome_available_at <= %s
                  AND profile->>'side'=%s AND profile->>'status'=%s
                ORDER BY signal_at
                """,
                (symbol, VERSION, as_of - lookback(), as_of, as_of, side, status),
            ).fetchall()
            reason = None
            if not rows and not coverage["minutes"]:
                versions = conn.execute(
                    """
                    SELECT
                        EXISTS (SELECT 1 FROM historical_validation.replay_days
                                WHERE symbol=%s AND version=%s)
                        OR EXISTS (SELECT 1 FROM historical_validation.signals
                                   WHERE symbol=%s AND version=%s) AS current,
                        EXISTS (SELECT 1 FROM historical_validation.replay_days
                                WHERE symbol=%s)
                        OR EXISTS (SELECT 1 FROM historical_validation.signals
                                   WHERE symbol=%s) AS any_version
                    """,
                    (symbol, VERSION, symbol, VERSION, symbol, symbol),
                ).fetchone()
                if not versions["any_version"]:
                    reason = "HSV_EMPTY_STORE"
                elif not versions["current"]:
                    reason = "INCOMPATIBLE_REPLAY"
                else:
                    reason = "NO_REPLAY_COVERAGE"
            elif not rows and side is not None:
                reason = "NO_HISTORICAL_SCENARIOS"
        return {
            "version": VERSION,
            "symbol": symbol,
            "coverage": coverage,
            "rows": rows,
            "reason_code": reason,
            "diagnostics": {
                "requested_period_days": historical_lookback_days(),
                "actual_first_day": coverage["first_day"].isoformat()
                if coverage["first_day"]
                else None,
                "actual_last_day": coverage["last_day"].isoformat()
                if coverage["last_day"]
                else None,
                "days_with_quotes": coverage["days_with_candles"],
                "readiness_percent": round(
                    min(
                        100.0,
                        100.0
                        * coverage["days"]
                        / max(1, historical_lookback_days()),
                    ),
                    1,
                ),
                "source": inventory,
                "cadence": cadence,
                "features": calculated
                if all(row["diagnostics"] is not None for row in day_rows)
                else None,
                "scenarios": scenarios["total"],
                "outcomes_computed": scenarios["with_outcome"],
                "scope_candidates": len(rows),
                "excluded_during_replay": dict(replay_exclusions),
                "excluded_before_matching": {
                    "OUTCOME_NOT_AVAILABLE_AS_OF": scenarios["immature"],
                    **(
                        {
                            "OTHER_SIDE_OR_STATUS": scenarios["total"]
                            - scenarios["immature"]
                            - len(rows)
                        }
                        if side is not None
                        else {}
                    ),
                },
            },
        }


async def replay_loop(db, symbols, runtime):
    repository = ReplayRepository(db)
    while True:
        try:
            runtime.update(status="STARTING", reason_code=None)
            await asyncio.to_thread(repository.init)
            while True:
                runtime["status"] = "RUNNING"
                worked = False
                for symbol in symbols:
                    worked |= await asyncio.to_thread(repository.advance, symbol, datetime.now(UTC))
                runtime.update(
                    status="BACKFILLING" if worked else "IDLE", last_run=datetime.now(UTC)
                )
                await asyncio.sleep(2 if worked else 300)
        except Exception as error:
            runtime.update(status="ERROR", reason_code=replay_error_code(error))
            LOG.error(
                "%s",
                json.dumps(
                    {
                        "event": "hsv_replay_failed",
                        "reason_code": replay_error_code(error),
                        "error_class": type(error).__name__,
                        "sqlstate": getattr(error, "sqlstate", None),
                    }
                ),
            )
            await asyncio.sleep(60)
