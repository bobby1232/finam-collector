"""Observed market-data coverage and causal minute features, without synthetic rows."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .chart_sessions import MOSCOW, midnight
from .decision import parse_book_levels
from telegram_signals.report_config import historical_lookback_days

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE SCHEMA IF NOT EXISTS market_quality;
CREATE TABLE IF NOT EXISTS market_quality.minute_factors (
    ticker text NOT NULL,
    as_of timestamptz NOT NULL,
    version text NOT NULL,
    factors jsonb NOT NULL,
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ticker, version, as_of)
);
CREATE TABLE IF NOT EXISTS market_quality.checkpoints (
    ticker text NOT NULL,
    version text NOT NULL,
    through_at timestamptz NOT NULL,
    PRIMARY KEY (ticker, version)
);
"""
VERSION = "flow-v1"
SERIES = (
    ("orderbook", "orderbook_snapshots", "collected_at"),
    ("trades", "market_trades", "ts"),
    ("open_interest", "open_interest_samples", "ts"),
)


def coverage(db, symbol, start, end):
    """Count observed minutes, not expected exchange events or guaranteed completeness."""
    result = {}
    with psycopg.connect(db.url, row_factory=dict_row) as conn:
        for name, table, column in SERIES:
            bounds = conn.execute(
                f"SELECT min({column}) AS first_at, max({column}) AS last_at, "
                f"count(*) AS records FROM {table} WHERE ticker=%s",
                (symbol,),
            ).fetchone()
            daily = conn.execute(
                f"""
                SELECT ({column} AT TIME ZONE 'UTC')::date AS day,
                       count(*) AS records,
                       count(DISTINCT date_trunc('minute', {column})) AS observed_minutes,
                       min({column}) AS first_at, max({column}) AS last_at
                FROM {table}
                WHERE ticker=%s AND {column} >= %s AND {column} < %s
                GROUP BY 1 ORDER BY 1
                """,
                (symbol, start, end),
            ).fetchall()
            size = conn.execute(
                "SELECT pg_total_relation_size(%s::regclass) AS bytes", (table,)
            ).fetchone()
            result[name] = {**bounds, "days": daily, "table_bytes_all_symbols": size["bytes"]}
    return result


def book_features(book, now):
    if book is None:
        return {"status": "missing", "spread": None, "imbalance": None, "age_seconds": None}
    age = (now - book["collected_at"]).total_seconds()
    if not 0 <= age <= 120:
        return {"status": "stale", "spread": None, "imbalance": None, "age_seconds": age}
    bids, asks = parse_book_levels(book["levels"])
    if not bids or not asks:
        return {"status": "missing", "spread": None, "imbalance": None, "age_seconds": age}
    bid = sum(size for _, size in bids)
    ask = sum(size for _, size in asks)
    return {
        "status": "observed",
        "spread": float(asks[0][0] - bids[0][0]),
        "imbalance": float(bid / ask) if ask else None,
        "age_seconds": age,
        "bid_depth": float(bid),
        "ask_depth": float(ask),
    }


def materialize(db, symbol, start, end):
    """Each row uses only timestamps before its as-of boundary."""
    with psycopg.connect(db.url, row_factory=dict_row) as conn:
        conn.execute(SCHEMA)
        locked = conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS locked",
            (f"flow:{symbol}:{VERSION}",),
        ).fetchone()
        if not locked["locked"]:
            return False
        rows = conn.execute(
            """
            SELECT m.as_of,
                b.collected_at, b.levels,
                t.trades, t.sided, t.buy_size, t.sell_size,
                o.samples, o.first_value, o.last_value
            FROM generate_series(%s::timestamptz, %s::timestamptz - interval '1 minute',
                                 interval '1 minute') m(as_of)
            LEFT JOIN LATERAL (
                SELECT collected_at, levels FROM orderbook_snapshots
                WHERE ticker=%s AND collected_at < m.as_of
                ORDER BY collected_at DESC LIMIT 1
            ) b ON true
            LEFT JOIN LATERAL (
                SELECT count(*) AS trades, count(side) AS sided,
                    sum(size) FILTER (WHERE side='buy') AS buy_size,
                    sum(size) FILTER (WHERE side='sell') AS sell_size
                FROM market_trades WHERE ticker=%s
                    AND ts >= m.as_of - interval '15 minutes' AND ts < m.as_of
            ) t ON true
            LEFT JOIN LATERAL (
                SELECT count(*) AS samples,
                    (array_agg(open_interest ORDER BY ts))[1] AS first_value,
                    (array_agg(open_interest ORDER BY ts DESC))[1] AS last_value
                FROM open_interest_samples WHERE ticker=%s
                    AND ts >= m.as_of - interval '1 hour' AND ts < m.as_of
            ) o ON true
            WHERE EXISTS (
                SELECT 1 FROM candles c WHERE c.ticker=%s
                    AND c.timeframe='TIME_FRAME_M1'
                    AND c.ts=m.as_of - interval '1 minute'
            )
            """,
            (start, end, symbol, symbol, symbol, symbol),
        ).fetchall()
        # Observed Moscow wall-day cumulative delta. Only disclose it when every
        # recorded trade so far has a side. Arrival completeness remains unverified.
        cumulative = iter(conn.execute(
            """
            SELECT date_trunc('minute',ts)+interval '1 minute' AS as_of,
                count(*) AS trades,
                count(*) FILTER (WHERE side='buy' OR side='sell') AS sided,
                sum(CASE side WHEN 'buy' THEN size WHEN 'sell' THEN -size ELSE 0 END) AS delta
            FROM market_trades WHERE ticker=%s AND ts >= %s AND ts < %s
            GROUP BY 1 ORDER BY 1
            """, (symbol, midnight(start.astimezone(MOSCOW).date()), end),
        ))
        observed = next(cumulative, None)
        current_day = None
        total_trades = total_sided = total_delta = 0
        values = []
        for row in sorted(rows, key=lambda item: item["as_of"]):
            day = (row["as_of"] - timedelta(microseconds=1)).astimezone(MOSCOW).date()
            if day != current_day:
                total_trades = total_sided = total_delta = 0
                current_day = day
            while observed is not None and observed["as_of"] <= row["as_of"]:
                trade_day = (observed["as_of"] - timedelta(microseconds=1)).astimezone(MOSCOW).date()
                if trade_day == day:
                    total_trades += observed["trades"]
                    total_sided += observed["sided"]
                    total_delta += observed["delta"]
                observed = next(cumulative, None)
            book = book_features(row if row["collected_at"] else None, row["as_of"])
            trades = {
                "status": "observed" if row["sided"] else "missing",
                "count": row["trades"],
                "sided": row["sided"],
                "cumulative_delta": float(total_delta) if total_trades and total_sided == total_trades else None,
                "buy_size": float(row["buy_size"]) if row["buy_size"] is not None else None,
                "sell_size": float(row["sell_size"]) if row["sell_size"] is not None else None,
            }
            first, last = row["first_value"], row["last_value"]
            oi = {
                "status": "observed" if row["samples"] >= 2 and first > 0 else "missing",
                "samples": row["samples"],
                "latest": float(last) if last is not None else None,
                "delta_ratio": float((last-first)/first)
                if row["samples"] >= 2 and first > 0 else None,
            }
            values.append((symbol, row["as_of"], VERSION, Jsonb({
                "book": book, "trades": trades, "open_interest": oi,
                "coverage": "observed_not_verified_complete",
            })))
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO market_quality.minute_factors (ticker,as_of,version,factors)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (ticker,version,as_of) DO UPDATE
                SET factors=excluded.factors, calculated_at=now()
                """,
                values,
            )
        conn.execute(
            """
            INSERT INTO market_quality.checkpoints (ticker,version,through_at)
            VALUES (%s,%s,%s) ON CONFLICT (ticker,version) DO UPDATE
            SET through_at=greatest(market_quality.checkpoints.through_at,excluded.through_at)
            """,
            (symbol, VERSION, end),
        )
    return True


def advance(db, symbol, now):
    end = now.replace(second=0, microsecond=0) - timedelta(minutes=5)
    with psycopg.connect(db.url, row_factory=dict_row) as conn:
        conn.execute(SCHEMA)
        row = conn.execute(
            "SELECT through_at FROM market_quality.checkpoints WHERE ticker=%s AND version=%s",
            (symbol, VERSION),
        ).fetchone()
    start = row["through_at"] if row else end - timedelta(days=historical_lookback_days())
    if start >= end:
        return False
    return materialize(db, symbol, start, min(end, start + timedelta(hours=6)))


async def flow_loop(db, symbols):
    while True:
        try:
            worked = False
            for symbol in symbols:
                worked |= await asyncio.to_thread(advance, db, symbol, datetime.now(UTC))
            await asyncio.sleep(5 if worked else 60)
        except Exception:
            LOG.exception("Market factor calculation failed")
            await asyncio.sleep(60)
