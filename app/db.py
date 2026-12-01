from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS candles (
    ticker       TEXT NOT NULL,
    timeframe    TEXT NOT NULL,
    ts           TIMESTAMPTZ NOT NULL,
    open         NUMERIC(24,10) NOT NULL,
    high         NUMERIC(24,10) NOT NULL,
    low          NUMERIC(24,10) NOT NULL,
    close        NUMERIC(24,10) NOT NULL,
    volume       NUMERIC(30,10),
    source       TEXT NOT NULL DEFAULT 'finam',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (ticker, timeframe, ts)
);

ALTER TABLE candles ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'finam';
ALTER TABLE candles ADD COLUMN IF NOT EXISTS contract TEXT;

CREATE INDEX IF NOT EXISTS idx_candles_ticker_tf_ts
ON candles (ticker, timeframe, ts DESC);

CREATE TABLE IF NOT EXISTS backfill_status (
    ticker TEXT PRIMARY KEY,
    backfill_from DATE,
    completed_through DATE NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE backfill_status ADD COLUMN IF NOT EXISTS backfill_from DATE;

CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    ticker       TEXT NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    levels       JSONB NOT NULL,
    PRIMARY KEY (ticker, collected_at)
);

CREATE INDEX IF NOT EXISTS idx_orderbook_snapshots_collected_at
ON orderbook_snapshots (collected_at);

CREATE TABLE IF NOT EXISTS market_trades (
    ticker TEXT NOT NULL,
    trade_id TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    price NUMERIC NOT NULL,
    size NUMERIC NOT NULL,
    side TEXT,
    open_interest NUMERIC,
    PRIMARY KEY (ticker, trade_id)
);

CREATE INDEX IF NOT EXISTS idx_market_trades_time ON market_trades (ticker, ts DESC, trade_id);

CREATE TABLE IF NOT EXISTS open_interest_samples (
    ticker TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    open_interest NUMERIC NOT NULL,
    PRIMARY KEY (ticker, ts)
);
"""

UPSERT_SQL = """
INSERT INTO candles (ticker, timeframe, ts, open, high, low, close, volume, source, contract, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
ON CONFLICT (ticker, timeframe, ts)
DO UPDATE SET
    open = EXCLUDED.open,
    high = EXCLUDED.high,
    low = EXCLUDED.low,
    close = EXCLUDED.close,
    volume = EXCLUDED.volume,
    source = EXCLUDED.source,
    contract = COALESCE(EXCLUDED.contract, candles.contract),
    updated_at = NOW()
WHERE candles.source <> 'finam'
   OR (EXCLUDED.source = 'finam'
       AND (candles.contract IS NULL OR EXCLUDED.contract IS NULL OR candles.contract = EXCLUDED.contract));
"""


INTERVALS = {
    "1m": None,
    "5m": "5 minutes",
    "15m": "15 minutes",
    "1h": "1 hour",
    "4h": "4 hours",
    "1d": "1 day",
}


def _num(value: Any) -> Decimal:
    if isinstance(value, dict):
        value = value.get("value")
    return Decimal(str(value))


class Database:
    def __init__(self, url: str):
        if not url:
            raise RuntimeError("DATABASE_URL is empty")
        self.url = url

    def init_schema(self) -> None:
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA_SQL)
            conn.commit()

    def verify_schema(self) -> None:
        with psycopg.connect(self.url) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                "SELECT ticker, timeframe, ts, open, high, low, close, volume, source,"
                " contract, updated_at FROM candles LIMIT 0"
            )
            cur.execute(
                "SELECT ticker, backfill_from, completed_through, updated_at"
                " FROM backfill_status LIMIT 0"
            )
            cur.execute("SELECT ticker, collected_at, levels FROM orderbook_snapshots LIMIT 0")
            cur.execute(
                "SELECT ticker, trade_id, ts, price, size, side, open_interest"
                " FROM market_trades LIMIT 0"
            )
            cur.execute("SELECT ticker, ts, open_interest FROM open_interest_samples LIMIT 0")

    def upsert_bars(
        self,
        ticker: str,
        timeframe: str,
        bars: list[dict[str, Any]],
        source: str = "finam",
    ) -> int:
        if not bars:
            return 0
        # A response may contain the currently forming candle more than once.
        # Keep the last representation for each timestamp before issuing SQL.
        unique_rows: dict[datetime, tuple[Any, ...]] = {}
        for bar in bars:
            ts = datetime.fromisoformat(bar["timestamp"].replace("Z", "+00:00"))
            unique_rows[ts] = (
                ticker,
                timeframe,
                ts,
                _num(bar["open"]),
                _num(bar["high"]),
                _num(bar["low"]),
                _num(bar["close"]),
                _num(bar["volume"]) if bar.get("volume") is not None else None,
                source,
                bar.get("contract"),
            )
        rows = [unique_rows[ts] for ts in sorted(unique_rows)]
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.executemany(UPSERT_SQL, rows)
                written = cur.rowcount
            conn.commit()
        return written

    def latest_timestamp(self, ticker: str, timeframe: str):
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(ts) FROM candles WHERE ticker=%s AND timeframe=%s",
                    (ticker, timeframe),
                )
                return cur.fetchone()[0]

    def save_orderbook_snapshot(
        self, ticker: str, collected_at: datetime, levels: list[dict[str, Any]]
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO orderbook_snapshots (ticker, collected_at, levels)
                VALUES (%s, %s, %s)
                ON CONFLICT (ticker, collected_at) DO NOTHING
                """,
                (ticker, collected_at, Jsonb(levels)),
            )

    def prune_orderbook_snapshots(self, before: datetime) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute("DELETE FROM orderbook_snapshots WHERE collected_at < %s", (before,))

    def earliest_timestamp(self, ticker: str, timeframe: str):
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MIN(ts) FROM candles WHERE ticker=%s AND timeframe=%s",
                    (ticker, timeframe),
                )
                return cur.fetchone()[0]

    def ensure_backfill_window(self, ticker: str, backfill_from) -> Any:
        """
        Return the checkpoint for the requested history window.
        If BACKFILL_FROM changed, reset only the checkpoint; existing candles remain
        and will be refreshed through the normal UPSERT path.
        """
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT backfill_from, completed_through
                    FROM backfill_status
                    WHERE ticker=%s
                    """,
                    (ticker,),
                )
                row = cur.fetchone()

                if row and row[0] == backfill_from:
                    return row[1]

                checkpoint = backfill_from - timedelta(days=1)
                cur.execute(
                    """
                    INSERT INTO backfill_status
                        (ticker, backfill_from, completed_through, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (ticker)
                    DO UPDATE SET
                        backfill_from = EXCLUDED.backfill_from,
                        completed_through = EXCLUDED.completed_through,
                        updated_at = NOW()
                    """,
                    (ticker, backfill_from, checkpoint),
                )
            conn.commit()
        return checkpoint

    def mark_backfill_completed(self, ticker: str, backfill_from, completed_through) -> None:
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO backfill_status
                        (ticker, backfill_from, completed_through, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (ticker)
                    DO UPDATE SET
                        backfill_from = EXCLUDED.backfill_from,
                        completed_through = EXCLUDED.completed_through,
                        updated_at = NOW()
                    """,
                    (ticker, backfill_from, completed_through),
                )
            conn.commit()

    def stats(self, ticker: str, timeframe: str) -> dict[str, Any]:
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*) AS rows,
                        MIN(ts) AS earliest_timestamp,
                        MAX(ts) AS latest_timestamp,
                        COUNT(volume) AS rows_with_volume,
                        COUNT(*) FILTER (WHERE volume > 0) AS rows_with_positive_volume,
                        COUNT(*) FILTER (WHERE source='finam') AS finam_rows,
                        COUNT(*) FILTER (WHERE source='moex') AS moex_rows
                    FROM candles
                    WHERE ticker=%s AND timeframe=%s
                    """,
                    (ticker, timeframe),
                )
                row = cur.fetchone()
                return {
                    "rows": row[0],
                    "earliest_timestamp": row[1],
                    "latest_timestamp": row[2],
                    "rows_with_volume": row[3],
                    "rows_with_positive_volume": row[4],
                    "finam_rows": row[5],
                    "moex_rows": row[6],
                }

    def recent_bars(self, ticker: str, timeframe: str, limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ts, open, high, low, close, volume, source, updated_at
                    FROM candles
                    WHERE ticker=%s AND timeframe=%s
                    ORDER BY ts DESC
                    LIMIT %s
                    """,
                    (ticker, timeframe, limit),
                )
                return [
                    {
                        "timestamp": r[0],
                        "open": r[1],
                        "high": r[2],
                        "low": r[3],
                        "close": r[4],
                        "volume": r[5],
                        "source": r[6],
                        "updated_at": r[7],
                    }
                    for r in cur.fetchall()
                ]

    def chart_bars(
        self,
        ticker: str,
        timeframe: str,
        start: datetime | None,
        end: datetime | None,
        max_points: int = 5000,
        interval: str = "1m",
    ) -> list[dict[str, Any]]:
        if interval not in INTERVALS:
            raise ValueError(f"Unsupported interval: {interval}")
        max_points = max(100, min(max_points, 10000))

        conditions = ["ticker=%s", "timeframe=%s"]
        base_params: list[Any] = [ticker, timeframe]
        if start:
            conditions.append("ts >= %s")
            base_params.append(start)
        if end:
            conditions.append("ts <= %s")
            base_params.append(end)
        where = " AND ".join(conditions)

        if interval == "1m":
            base_sql = f"""
                SELECT ts, open, high, low, close, volume, source
                FROM candles
                WHERE {where}
            """
            params = base_params
        else:
            bucket = INTERVALS[interval]
            base_sql = f"""
                SELECT
                    date_bin(%s::interval, ts, TIMESTAMPTZ '2000-01-01') AS ts,
                    (array_agg(open ORDER BY ts ASC))[1] AS open,
                    MAX(high) AS high,
                    MIN(low) AS low,
                    (array_agg(close ORDER BY ts DESC))[1] AS close,
                    CASE WHEN count(volume) = count(*) THEN sum(volume) END AS volume,
                    CASE
                        WHEN bool_and(source='finam') THEN 'finam'
                        WHEN bool_and(source='moex') THEN 'moex'
                        ELSE 'mixed'
                    END AS source
                FROM candles
                WHERE {where}
                GROUP BY 1
            """
            params = [bucket, *base_params]

        sql = f"""
        WITH base AS (
            {base_sql}
        ),
        ranked AS (
            SELECT *,
                   ROW_NUMBER() OVER (ORDER BY ts) AS rn,
                   COUNT(*) OVER () AS total
            FROM base
        ),
        sampled AS (
            SELECT *,
                   GREATEST(1, CEIL(total::numeric / %s)::int) AS stride
            FROM ranked
        )
        SELECT ts, open, high, low, close, volume, source
        FROM sampled
        WHERE MOD(rn - 1, stride) = 0 OR rn = total
        ORDER BY ts
        """
        params.append(max_points)

        with psycopg.connect(self.url) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return [
                    {
                        "timestamp": r[0],
                        "open": r[1],
                        "high": r[2],
                        "low": r[3],
                        "close": r[4],
                        "volume": r[5],
                        "source": r[6],
                    }
                    for r in cur.fetchall()
                ]

    def analytics_bars(
        self, ticker: str, interval: str, start: datetime, end: datetime, limit: int
    ) -> list[dict[str, Any]]:
        # Origin is midnight Moscow time. No stride sampling or artificial minutes.
        bucket = INTERVALS[interval] or "1 minute"
        query = """
            WITH buckets AS (
                SELECT date_bin(%s::interval, ts, TIMESTAMPTZ '2000-01-01 00:00+03')
                           AS timestamp,
                       (array_agg(open ORDER BY ts))[1] AS open,
                       max(high) AS high, min(low) AS low,
                       (array_agg(close ORDER BY ts DESC))[1] AS close,
                       CASE WHEN count(volume) = count(*) THEN sum(volume) END AS volume,
                       CASE WHEN count(volume) = count(*) THEN
                           sum((high + low + close) * volume) / (3 * nullif(sum(volume), 0))
                       END AS vwap,
                       count(*) AS minute_count, count(volume) AS minutes_with_volume,
                       min(ts) AS first_minute, max(ts) AS last_minute,
                       max(updated_at) AS updated_at,
                       CASE WHEN min(source) = max(source) THEN min(source)
                            ELSE 'mixed' END AS source,
                       CASE WHEN count(contract) = count(*) AND min(contract) = max(contract)
                            THEN min(contract) END AS contract,
                       count(DISTINCT contract) AS contract_count
                FROM candles
                WHERE ticker = %s AND timeframe = 'TIME_FRAME_M1' AND ts >= %s AND ts < %s
                GROUP BY 1
                ORDER BY 1 DESC
                LIMIT %s
            )
            SELECT * FROM buckets ORDER BY timestamp
        """
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query, (bucket, ticker, start, end, limit))
            return list(cur.fetchall())

    def save_trades(self, ticker: str, trades: list[dict[str, Any]]) -> None:
        if not trades:
            return
        rows = [
            (ticker, t["trade_id"], t["timestamp"], t["price"], t["size"], t["side"], t["open_interest"])
            for t in trades
        ]
        with psycopg.connect(self.url) as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO market_trades (ticker, trade_id, ts, price, size, side, open_interest)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (ticker, trade_id) DO UPDATE SET
                    side = COALESCE(market_trades.side, EXCLUDED.side),
                    open_interest = COALESCE(market_trades.open_interest, EXCLUDED.open_interest)
                WHERE (market_trades.open_interest IS NULL AND EXCLUDED.open_interest IS NOT NULL)
                   OR (market_trades.side IS NULL AND EXCLUDED.side IS NOT NULL)
                """,
                rows,
            )

    def save_open_interest(self, ticker: str, ts: datetime, value: Decimal) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO open_interest_samples (ticker, ts, open_interest)
                VALUES (%s, %s, %s)
                ON CONFLICT (ticker, ts) DO UPDATE SET open_interest = EXCLUDED.open_interest
                """,
                (ticker, ts, value),
            )

    def candle_timestamps(self, ticker: str, start: datetime, end: datetime) -> set[datetime]:
        with psycopg.connect(self.url) as conn:
            return {row[0] for row in conn.execute(
                """
                SELECT ts FROM candles
                WHERE ticker=%s AND timeframe='TIME_FRAME_M1' AND ts >= %s AND ts < %s
                """,
                (ticker, start, end),
            )}

    def market_contracts(self) -> list[str]:
        with psycopg.connect(self.url) as conn:
            return [row[0] for row in conn.execute(
                """
                SELECT DISTINCT ticker FROM market_trades
                UNION SELECT DISTINCT ticker FROM open_interest_samples
                UNION SELECT DISTINCT ticker FROM orderbook_snapshots
                UNION SELECT DISTINCT contract FROM candles
                      WHERE ticker='SI@CONT' AND contract IS NOT NULL
                ORDER BY ticker
                """
            )]

    def market_history(
        self, ticker: str, kind: str, start: datetime, end: datetime,
        limit: int, after: datetime | None, after_trade_id: str | None,
    ) -> list[dict[str, Any]]:
        # Fixed statements only. The values come from the HTTP request.
        queries = {
            "trades": """
                SELECT ts AS timestamp, trade_id, price::text, size::text, side, open_interest::text
                FROM market_trades WHERE ticker=%(ticker)s AND ts >= %(start)s AND ts < %(end)s
                AND (%(after)s::timestamptz IS NULL OR (ts, trade_id) > (%(after)s, %(trade_id)s))
                ORDER BY ts, trade_id LIMIT %(limit)s
            """,
            "open-interest": """
                SELECT ts AS timestamp, open_interest::text
                FROM open_interest_samples WHERE ticker=%(ticker)s AND ts >= %(start)s AND ts < %(end)s
                AND (%(after)s::timestamptz IS NULL OR ts > %(after)s)
                ORDER BY ts LIMIT %(limit)s
            """,
            "orderbook": """
                SELECT collected_at AS timestamp, levels
                FROM orderbook_snapshots
                WHERE ticker=%(ticker)s AND collected_at >= %(start)s AND collected_at < %(end)s
                AND (%(after)s::timestamptz IS NULL OR collected_at > %(after)s)
                ORDER BY collected_at LIMIT %(limit)s
            """,
        }
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            return list(conn.execute(queries[kind], {
                "ticker": ticker, "start": start, "end": end, "limit": limit,
                "after": after, "trade_id": after_trade_id,
            }))

    def daily_candle_coverage(
        self, ticker: str, start: datetime, end: datetime
    ) -> dict[date, int]:
        with psycopg.connect(self.url) as conn:
            return dict(conn.execute(
                """
                SELECT (ts AT TIME ZONE 'Europe/Moscow')::date AS trading_date, COUNT(*)
                FROM candles
                WHERE ticker=%s AND timeframe='TIME_FRAME_M1' AND ts >= %s AND ts < %s
                GROUP BY trading_date ORDER BY trading_date
                """,
                (ticker, start, end),
            ))

    def latest_orderbook_snapshot(self, ticker: str) -> dict[str, Any] | None:
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT collected_at, levels
                FROM orderbook_snapshots
                WHERE ticker=%s
                ORDER BY collected_at DESC
                LIMIT 1
                """,
                (ticker,),
            ).fetchone()
        return dict(row) if row else None

    def recent_trades_summary(self, ticker: str, since: datetime) -> dict[str, Any] | None:
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT count(*) AS trades,
                       COALESCE(sum(size) FILTER (WHERE side='buy'), 0) AS buy_size,
                       COALESCE(sum(size) FILTER (WHERE side='sell'), 0) AS sell_size,
                       max(ts) AS last_trade_at
                FROM market_trades
                WHERE ticker=%s AND ts >= %s
                """,
                (ticker, since),
            ).fetchone()
        return dict(row) if row else None

    def open_interest_change(self, ticker: str, since: datetime) -> dict[str, Any] | None:
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT (array_agg(open_interest ORDER BY ts ASC))[1] AS first_value,
                       (array_agg(open_interest ORDER BY ts DESC))[1] AS last_value,
                       min(ts) AS first_at,
                       max(ts) AS last_at,
                       count(*) AS samples
                FROM open_interest_samples
                WHERE ticker=%s AND ts >= %s
                """,
                (ticker, since),
            ).fetchone()
        return dict(row) if row else None

    def rollovers(self, ticker: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        # Use the raw minute series, including a predecessor outside the chart window.
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            return list(conn.execute(
                """
                WITH previous AS (
                    SELECT ts, contract
                    FROM candles
                    WHERE ticker=%(ticker)s AND timeframe='TIME_FRAME_M1' AND ts < %(start)s
                    ORDER BY ts DESC LIMIT 1
                ), observed AS (
                    SELECT * FROM previous
                    UNION ALL
                    SELECT ts, contract
                    FROM candles WHERE ticker=%(ticker)s AND timeframe='TIME_FRAME_M1'
                    AND ts >= %(start)s AND ts <= %(end)s
                ), compared AS (
                    SELECT ts AS timestamp, contract,
                           LAG(contract) OVER (ORDER BY ts) AS previous_contract
                    FROM observed
                )
                SELECT * FROM compared
                WHERE contract <> previous_contract AND timestamp >= %(start)s
                ORDER BY timestamp
                """,
                {"ticker": ticker, "start": start, "end": end},
            ))
