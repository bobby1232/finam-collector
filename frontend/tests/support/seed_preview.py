"""Seed a disposable PostgreSQL instance named finam_chart_preview."""

import os

import psycopg

from app.db import SCHEMA_SQL


def main() -> None:
    with psycopg.connect(os.environ["CHART_PREVIEW_DATABASE_URL"]) as connection:
        if connection.info.dbname != "finam_chart_preview":
            raise ValueError("The chart preview requires a database named finam_chart_preview")
        with connection.cursor() as cursor:
            cursor.execute(SCHEMA_SQL)
            cursor.execute(
                """
                WITH trading_minutes AS (
                    SELECT t,
                           (row_number() OVER (ORDER BY t))::integer AS n
                    FROM generate_series(
                        ((CURRENT_DATE - 210) + TIME '06:00') AT TIME ZONE 'UTC',
                        date_trunc('minute', NOW()) - INTERVAL '1 minute',
                        INTERVAL '1 minute'
                    ) AS t
                    WHERE extract(isodow FROM t AT TIME ZONE 'Europe/Moscow') BETWEEN 1 AND 5
                      AND (t AT TIME ZONE 'Europe/Moscow')::time >= TIME '10:00'
                      AND (t AT TIME ZONE 'Europe/Moscow')::time < TIME '18:40'
                )
                INSERT INTO candles
                    (ticker, timeframe, ts, open, high, low, close, volume, source, contract)
                SELECT ticker, 'TIME_FRAME_M1', t, price, price + step * 3, price - step * 2,
                       price + (n % 7 - 3) * step / 2,
                       CASE WHEN n % 23 = 0 THEN NULL ELSE 100 + n % 711 END, 'preview',
                       CASE WHEN ticker = 'SI@CONT' THEN 'SiZ6@RTSX' END
                FROM trading_minutes
                CROSS JOIN (VALUES
                    ('SI@CONT', 96000::numeric, 10::numeric),
                    ('SiZ6@RTSX', 96100, 10),
                    ('ROSN@MISX', 385, 0.1)
                ) AS symbols(ticker, base, step)
                CROSS JOIN LATERAL (
                    SELECT base + round(
                               (90 * sin(n / 41.0) + 37 * cos(n / 8.0) + n / 700.0)::numeric
                           )
                                  * step AS price
                ) AS quote
                ON CONFLICT DO NOTHING
                """
            )
            print(f"Inserted {cursor.rowcount} fixture candles in finam_chart_preview")


if __name__ == "__main__":
    main()
