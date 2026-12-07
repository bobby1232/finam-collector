"""PostgreSQL materialization and read-only access for market-state research."""

import argparse
import asyncio
import logging
import os
from bisect import bisect_left
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from telegram_signals.report_config import historical_lookback_days

from . import flow_history
from .chart_sessions import MOSCOW, midnight
from .db import Database
from .hmse_features import (
    DAY,
    INTERVAL_SECONDS,
    MINUTE,
    SCALES,
    WARMUP_DAYS,
    Calendar,
    build_features,
)
from .hmse_outcomes import BARRIERS, HORIZONS, MinutePath

LOG = logging.getLogger(__name__)
FEATURE_VERSION = "hmse-features-v1"
OUTCOME_VERSION = "hmse-outcomes-v1"
SCHEMA = Path(__file__).with_name("migrations") / "001_historical_market_similarity.sql"
M1 = "TIME_FRAME_M1"
TARGET_DEPTH = timedelta(days=historical_lookback_days())
PATH_DAYS = 28
VERSIONS = (FEATURE_VERSION, OUTCOME_VERSION)


def feature_coverage(vector):
    return {group: sum(key in vector for key in keys) / len(keys) for group, keys in SCALES.items()}


def calendar_for(symbol, day, last_day):
    return Calendar(symbol, day - timedelta(days=max(WARMUP_DAYS.values())), last_day)


class Repository:
    def __init__(self, db):
        self.db = db

    def connection(self, *, read_only=False):
        conn = psycopg.connect(self.db.url, row_factory=dict_row, connect_timeout=5)
        conn.read_only = read_only
        if read_only:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.execute("SET LOCAL statement_timeout = '30s'")
        conn.execute("SET LOCAL lock_timeout = '2s'")
        return conn

    def migrate(self):
        with self.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('hmse:migrate'))")
            conn.execute(SCHEMA.read_text())

    def bounds(self, conn, symbol, cutoff):
        return conn.execute(
            """
            SELECT min(ts) AS first_at, max(ts) AS last_at FROM candles
            WHERE ticker=%s AND timeframe='TIME_FRAME_M1' AND ts < %s
            """,
            (symbol, cutoff),
        ).fetchone()

    @staticmethod
    def watermark(as_of, last_at):
        # Both a successor minute and the wall-clock boundary must have passed.
        return min(as_of.replace(second=0, microsecond=0), last_at) if last_at else None

    def status(self, conn, symbol):
        source = self.bounds(conn, symbol, datetime.now(UTC))
        if not self.installed(conn):
            return {
                "symbol": symbol,
                "status": "UNINSTALLED",
                "candle_bounds": source,
                "feature_version": FEATURE_VERSION,
                "methodology_version": OUTCOME_VERSION,
                "observations": 0,
                "complete_outcomes": 0,
            }
        row = conn.execute(
            """
            SELECT min(observed_at) AS first_at, max(observed_at) AS last_at,
                count(*) AS observations, max(calculated_at) AS latest_calculation
            FROM market_research.historical_market_features
            WHERE instrument=%s AND feature_version=%s
            """,
            (symbol, FEATURE_VERSION),
        ).fetchone()
        outcomes = conn.execute(
            """
            SELECT count(*) FILTER (WHERE h.value->>'status'='COMPLETE') AS complete_outcomes
            FROM market_research.historical_market_outcomes o
            CROSS JOIN LATERAL jsonb_each(o.horizons) h
            WHERE instrument=%s AND feature_version=%s AND methodology_version=%s
            """,
            (symbol, *VERSIONS),
        ).fetchone()
        worker = conn.execute(
            """
            SELECT count(*) AS processed_days, max(processed_at) AS last_run,
                   min(day) AS first_processed_day, max(day) AS last_processed_day,
                   count(*) FILTER (WHERE next_due IS NOT NULL) AS pending_days
            FROM market_research.hmse_checkpoints
            WHERE instrument=%s AND feature_version=%s AND methodology_version=%s
            """,
            (symbol, *VERSIONS),
        ).fetchone()
        now = datetime.now(UTC)
        return {
            **row,
            **outcomes,
            **worker,
            "symbol": symbol,
            "candle_bounds": source,
            "feature_version": FEATURE_VERSION,
            "methodology_version": OUTCOME_VERSION,
            "status": "AVAILABLE" if row["observations"] else "NO_FEATURES",
            "lag_seconds": (now - row["last_at"]).total_seconds() if row["last_at"] else None,
        }

    @staticmethod
    def installed(conn):
        return (
            conn.execute(
                "SELECT to_regclass('market_research.historical_market_features') AS features"
            ).fetchone()["features"]
            is not None
        )

    def raw_coverage(self, conn, symbol, start, end):
        # Map continuous-series records through the provenance on the same closed minute.
        result = {}
        for name, table, column in (
            ("candles", "candles", "ts"),
            *flow_history.SERIES,
        ):
            if name == "candles" or not symbol.endswith("@CONT"):
                extra = " AND timeframe='TIME_FRAME_M1'" if name == "candles" else ""
                source = f"{table} WHERE ticker=%s AND {column}>=%s AND {column}<%s{extra}"
            else:
                source = f"""
                    {table} e JOIN candles c
                     ON c.ticker=%s AND c.timeframe='TIME_FRAME_M1' AND c.contract=e.ticker
                     AND c.ts=date_trunc('minute',e.{column})
                    WHERE e.{column}>=%s AND e.{column}<%s
                """
                column = f"e.{column}"
            query = sql.SQL("""
                SELECT count(*) AS records,
                    count(DISTINCT date_trunc('minute',{column})) AS observed_minutes,
                    min({column}) AS first_at, max({column}) AS last_at
                FROM {source}
                """).format(column=sql.SQL(column), source=sql.SQL(source))
            result[name] = conn.execute(query, (symbol, start, end)).fetchone()
        calendar = Calendar(symbol, start.astimezone(MOSCOW).date(), end.astimezone(MOSCOW).date())
        expected = calendar.count(start, end)
        observed = conn.execute(
            """
            SELECT count(*) AS scheduled FROM unnest(%s::timestamptz[],%s::timestamptz[]) w(a,b)
            JOIN candles c ON c.ticker=%s AND c.timeframe='TIME_FRAME_M1'
                 AND c.ts>=greatest(w.a,%s) AND c.ts<least(w.b,%s)
            """,
            (calendar.starts, calendar.ends, symbol, start, end),
        ).fetchone()["scheduled"]
        result["candles"]["scheduled_observed_minutes"] = observed
        result["candles"]["calendar_completeness"] = observed / expected if expected else None
        result["candles"]["calendar_expected_minutes"] = expected or None
        result["candles"]["coverage_basis"] = "observed_minutes_vs_chart_calendar"
        for name in ("orderbook", "trades", "open_interest"):
            result[name]["coverage_basis"] = "observed_minutes_event_completeness_unknown"
        return result

    def coverage(self, conn, symbol, start, end):
        source = self.raw_coverage(conn, symbol, start, end)
        if not self.installed(conn):
            empty = {"first_at": None, "last_at": None, "records": 0, "status": "UNINSTALLED"}
            return {**source, "features": empty, "outcomes": empty}
        feature = conn.execute(
            """
            SELECT min(observed_at) AS first_at,max(observed_at) AS last_at,count(*) AS records,
                   count(*) FILTER (WHERE (coverage->>'microstructure')::numeric > 0) AS with_flow
            FROM market_research.historical_market_features
            WHERE instrument=%s AND feature_version=%s
                  AND observed_at >= %s AND observed_at < %s
            """,
            (symbol, FEATURE_VERSION, start, end),
        ).fetchone()
        outcome = conn.execute(
            """
            SELECT min(o.observed_at) FILTER (WHERE h.value->>'status'='COMPLETE') AS first_at,
                   max(o.observed_at) FILTER (WHERE h.value->>'status'='COMPLETE') AS last_at,
                   count(*) FILTER (WHERE h.value->>'status'='COMPLETE') AS records
            FROM market_research.historical_market_outcomes o
            CROSS JOIN LATERAL jsonb_each(o.horizons) h
            WHERE instrument=%s AND feature_version=%s AND methodology_version=%s
                AND observed_at >= %s AND observed_at < %s
                AND (h.value->>'end_at')::timestamptz <= %s
            """,
            (symbol, *VERSIONS, start, end, end),
        ).fetchone()
        diagnostics = conn.execute(
            """
            SELECT feature_exclusions
            FROM market_research.hmse_checkpoints
            WHERE instrument=%s AND feature_version=%s AND methodology_version=%s
                AND day BETWEEN %s AND %s
            """,
            (
                symbol,
                *VERSIONS,
                start.astimezone(MOSCOW).date(),
                (end - MINUTE).astimezone(MOSCOW).date(),
            ),
        ).fetchall()
        excluded = Counter()
        for row in diagnostics:
            excluded.update(row["feature_exclusions"] or {})
        return {
            **source,
            "features": feature,
            "outcomes": outcome,
            "feature_exclusions": dict(excluded),
            "days_with_feature_diagnostics": sum(
                row["feature_exclusions"] is not None for row in diagnostics
            ),
        }

    def flow(self, conn, symbol, start, end):
        if (
            conn.execute("SELECT to_regclass('market_quality.minute_factors') AS name").fetchone()[
                "name"
            ]
            is None
        ):
            return {}
        contract_source = (
            """
            SELECT DISTINCT contract FROM candles
            WHERE ticker=%s AND timeframe='TIME_FRAME_M1' AND ts >= %s AND ts < %s
                AND contract IS NOT NULL
        """
            if symbol.endswith("@CONT")
            else """
            SELECT %s::text WHERE %s::timestamptz < %s::timestamptz
        """
        )
        query = sql.SQL("""
            SELECT ticker, as_of, factors FROM market_quality.minute_factors
            WHERE ticker IN ({}) AND version=%s AND as_of >= %s AND as_of < %s
              AND extract(minute FROM as_of)::int %% 5 = 0
            """).format(sql.SQL(contract_source))
        rows = conn.execute(query, (symbol, start - MINUTE, end, flow_history.VERSION, start, end))
        return {(row["ticker"], row["as_of"]): row["factors"] for row in rows}

    def minute_path(self, conn, symbol, day, cutoff, horizons=HORIZONS):
        start = midnight(day)
        calendar = calendar_for(symbol, day, day + timedelta(days=PATH_DAYS))
        last = midnight(day + DAY)
        slot = bisect_left(calendar.starts, last) - 1
        if slot >= 0 and calendar.starts[slot] >= start:
            final = calendar.ends[slot]
            ends = [calendar.horizon_end(final, horizon) for horizon in horizons]
            last = max([last, *(end for end in ends if end is not None)])
        stop = min(last, cutoff)
        minutes = self.db.analytics_bars(
            symbol,
            "1m",
            start,
            stop,
            (PATH_DAYS + 1) * 1440,
            connection=conn,
        )
        return MinutePath(symbol, minutes, calendar, cutoff)

    def materialize(self, symbol, day, now):
        start, stop = midnight(day), midnight(day + DAY)
        with psycopg.connect(self.db.url, row_factory=dict_row, connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute("SET LOCAL statement_timeout='60s'")
            conn.execute("SET LOCAL lock_timeout='2s'")
            lock = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"hmse:{symbol}:{day}",),
            ).fetchone()
            if not lock["locked"]:
                return False
            bound = self.bounds(conn, symbol, now)
            cutoff = self.watermark(now, bound["last_at"])
            if cutoff is None or start >= cutoff:
                return False
            frame_stop = min(stop, cutoff)
            path = self.minute_path(conn, symbol, day, cutoff)
            frames = {
                frame: self.db.analytics_bars(
                    symbol,
                    frame,
                    start - timedelta(days=warmup),
                    frame_stop,
                    (warmup + 1) * 86400 // INTERVAL_SECONDS[frame],
                    connection=conn,
                )
                for frame, warmup in WARMUP_DAYS.items()
            }
            # 5m closes at midnight are assigned to the preceding day; none fall there
            # in the supported MOEX calendar. Per-day writes and checkpoint are atomic.
            feature_exclusions = Counter()
            records = list(
                build_features(
                    symbol,
                    frames,
                    path.calendar,
                    start,
                    frame_stop,
                    self.flow(conn, symbol, start, frame_stop + MINUTE),
                    feature_exclusions,
                )
            )
            conn.execute(
                """
                DELETE FROM market_research.historical_market_features
                WHERE instrument=%s AND feature_version=%s
                  AND observed_at >= %s AND observed_at < %s
                  AND observed_at <> ALL(%s::timestamptz[])
                """,
                (symbol, FEATURE_VERSION, start, stop, [row["at"] for row in records]),
            )
            feature_rows, outcome_rows = [], []
            pending = [stop] if cutoff < stop else []
            for row in records:
                at, contract = row["at"], row["actual_contract"]
                vector = row["features"]
                feature_rows.append(
                    (
                        symbol,
                        FEATURE_VERSION,
                        at,
                        contract,
                        Jsonb(row["ohlcv"]),
                        Jsonb(vector),
                        row["market_regime"],
                        row["session"],
                        Jsonb(feature_coverage(vector)),
                    )
                )
                outcome = dict(
                    path.outcomes(at, contract, row["ohlcv"]["close"], HORIZONS, BARRIERS)
                )
                pending.extend(
                    datetime.fromisoformat(x["end_at"])
                    for x in outcome.values()
                    if x["status"] == "INCOMPLETE" and x["end_at"]
                )
                outcome_rows.append((symbol, FEATURE_VERSION, at, OUTCOME_VERSION, Jsonb(outcome)))
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO market_research.historical_market_features
                        (instrument,feature_version,observed_at,actual_contract,ohlcv,features,
                         market_regime,session,coverage)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (instrument,feature_version,observed_at) DO UPDATE SET
                        actual_contract=excluded.actual_contract, ohlcv=excluded.ohlcv,
                        features=excluded.features, market_regime=excluded.market_regime,
                        session=excluded.session, coverage=excluded.coverage, calculated_at=now()
                    """,
                    feature_rows,
                )
                cur.executemany(
                    """
                    INSERT INTO market_research.historical_market_outcomes
                        (instrument,feature_version,observed_at,methodology_version,horizons)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (instrument,feature_version,observed_at,methodology_version)
                    DO UPDATE SET horizons=excluded.horizons, calculated_at=now()
                    """,
                    outcome_rows,
                )
            conn.execute(
                """
                INSERT INTO market_research.hmse_checkpoints
                    (instrument,feature_version,methodology_version,day,source_rows,expected_rows,next_due,feature_exclusions)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (instrument,feature_version,methodology_version,day) DO UPDATE SET
                    source_rows=excluded.source_rows, expected_rows=excluded.expected_rows,
                    next_due=excluded.next_due, feature_exclusions=excluded.feature_exclusions,
                    processed_at=now()
                """,
                (
                    symbol,
                    *VERSIONS,
                    day,
                    sum(start <= t < stop for t in path.times),
                    path.calendar.count(start, min(stop, cutoff)),
                    min(pending, default=None),
                    Jsonb(dict(feature_exclusions)),
                ),
            )
        return True

    def advance(self, symbol, now):
        with self.connection(read_only=True) as conn:
            bound = self.bounds(conn, symbol, now)
            last_at = self.watermark(now, bound["last_at"])
            if last_at is None:
                return False
            first = (last_at - TARGET_DEPTH).astimezone(MOSCOW).date()
            first = max(first, bound["first_at"].astimezone(MOSCOW).date())
            last_day = last_at.astimezone(MOSCOW).date()
            report_start = (now - 90 * DAY).astimezone(MOSCOW).date()
            row = conn.execute(
                """
                SELECT d.day::date AS day
                FROM generate_series(%s::date,%s::date,interval '1 day') AS d(day)
                LEFT JOIN market_research.hmse_checkpoints c ON c.day=d.day::date
                     AND c.instrument=%s AND c.feature_version=%s AND c.methodology_version=%s
                WHERE c.day IS NULL OR c.feature_exclusions IS NULL
                   OR (c.next_due <= %s AND c.processed_at < now()-interval '10 minutes')
                   OR (c.processed_at < now()-interval '10 minutes' AND EXISTS (
                      SELECT 1 FROM candles
                      WHERE ticker=%s AND timeframe='TIME_FRAME_M1'
                         AND ts >= (d.day::date::timestamp AT TIME ZONE 'Europe/Moscow')
                         AND ts < ((d.day::date+1)::timestamp AT TIME ZONE 'Europe/Moscow')
                         AND updated_at > c.processed_at
                   ))
                ORDER BY CASE WHEN d.day::date=%s THEN 0
                              WHEN d.day::date >= %s AND
                                   (c.day IS NULL OR c.feature_exclusions IS NULL) THEN 1
                              WHEN d.day::date >= %s THEN 2
                              ELSE 3 END, d.day LIMIT 1
                """,
                (
                    first,
                    last_day,
                    symbol,
                    *VERSIONS,
                    last_at,
                    symbol,
                    last_day,
                    report_start,
                    report_start,
                ),
            ).fetchone()
        return self.materialize(symbol, row["day"], now) if row else False

    def feature_at(self, conn, symbol, as_of):
        return conn.execute(
            """
            SELECT * FROM market_research.historical_market_features
            WHERE instrument=%s AND feature_version=%s AND observed_at <= %s
            ORDER BY observed_at DESC LIMIT 1
            """,
            (symbol, FEATURE_VERSION, as_of),
        ).fetchone()

    def observations(self, conn, symbol, start, end, comparable=None):
        strata = sorted(comparable) if comparable else None
        with conn.cursor(name="hmse_observations") as cursor:
            cursor.itersize = 256
            cursor.execute(
                """
                SELECT f.observed_at,f.actual_contract,f.ohlcv,f.features,f.session,f.market_regime,
                       o.horizons
                FROM market_research.historical_market_features f
                LEFT JOIN market_research.historical_market_outcomes o ON
                  (f.instrument,f.feature_version,f.observed_at) =
                  (o.instrument,o.feature_version,o.observed_at)
                  AND o.methodology_version=%s
                WHERE f.instrument=%s AND f.feature_version=%s
                  AND f.observed_at >= %s AND f.observed_at < %s
                  AND (%s::text[] IS NULL OR (
                       to_char(f.observed_at AT TIME ZONE 'Europe/Moscow','YYYY-MM')
                       || '|' || f.session || '|' || f.market_regime
                  ) = ANY(%s::text[]))
                ORDER BY f.observed_at
                """,
                (OUTCOME_VERSION, symbol, FEATURE_VERSION, start, end, strata, strata),
            )
            yield from cursor


async def worker(repository, symbols, runtime):
    while True:
        try:
            runtime.update(status="MIGRATING", error=None, sqlstate=None)
            await asyncio.to_thread(repository.migrate)
            while True:
                runtime["status"] = "RUNNING"
                worked = False
                for symbol in symbols:
                    worked |= await asyncio.to_thread(repository.advance, symbol, datetime.now(UTC))
                runtime.update(
                    status="BACKFILLING" if worked else "IDLE", last_run=datetime.now(UTC)
                )
                await asyncio.sleep(5 if worked else 120)
        except Exception as exc:
            stage = runtime["status"]
            state = getattr(exc, "sqlstate", None)
            runtime.update(status="ERROR", error=type(exc).__name__, sqlstate=state)
            LOG.error(
                "HMSE materialization failed stage=%s class=%s sqlstate=%s",
                stage,
                type(exc).__name__,
                state,
            )
            await asyncio.sleep(60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--symbol")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    args = parser.parse_args()
    if not args.migrate and (
        not args.symbol or not args.start or not args.end or args.end < args.start
    ):
        parser.error("Use --migrate or provide --symbol, --start and --end")
    repository = Repository(Database(os.environ["DATABASE_URL"]))
    if args.migrate:
        repository.migrate()
        return
    now = datetime.now(UTC)
    for offset in range((args.end - args.start).days + 1):
        day = args.start + offset * DAY
        worked = repository.materialize(args.symbol, day, now)
        print(f"{day}: {'materialized' if worked else 'no work'}", flush=True)


if __name__ == "__main__":
    main()
