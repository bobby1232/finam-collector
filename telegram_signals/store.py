"""Persistent rules, Telegram update cursor and signal delivery journal."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .rules import Rule, parse_rule

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    name TEXT NOT NULL,
    expression TEXT NOT NULL,
    enabled_at INTEGER,
    revision INTEGER NOT NULL DEFAULT 0,
    last_candle INTEGER,
    last_match INTEGER NOT NULL DEFAULT 0,
    UNIQUE (symbol, interval, name)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    rule_id INTEGER NOT NULL REFERENCES rules(id),
    candle INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','sent','failed','uncertain')),
    UNIQUE (rule_id, candle)
);
CREATE TABLE IF NOT EXISTS telegram_cursor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_update INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def save_rule(self, rule: Rule) -> int:
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO rules (symbol,interval,name,expression) VALUES (?, ?, ?, ?)
                ON CONFLICT (symbol,interval,name) DO UPDATE SET
                    expression=excluded.expression, enabled_at=NULL,
                    revision=rules.revision+1, last_candle=NULL, last_match=0
                WHERE rules.expression<>excluded.expression
                RETURNING id
                """,
                (rule.symbol, rule.interval, rule.name, rule.expression),
            ).fetchone()
            if row:
                return row["id"]
            return conn.execute(
                "SELECT id FROM rules WHERE symbol=? AND interval=? AND name=?",
                (rule.symbol, rule.interval, rule.name),
            ).fetchone()["id"]

    def list_rules(self, symbol: str | None = None, *, active: bool = False) -> list[Rule]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rules
                WHERE (? IS NULL OR symbol=?) AND (?=0 OR enabled_at IS NOT NULL)
                ORDER BY symbol, interval, id
                """,
                (symbol, symbol, active),
            ).fetchall()
        return [self.rule(row) for row in rows]

    @staticmethod
    def rule(row: sqlite3.Row) -> Rule:
        parsed = parse_rule(row["symbol"], row["interval"], row["name"], row["expression"])
        return Rule(
            parsed.symbol,
            parsed.interval,
            parsed.name,
            parsed.conditions,
            row["id"],
            row["revision"],
            row["enabled_at"] is not None,
        )

    def get_rule(self, rule_id: int) -> Rule | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM rules WHERE id=?", (rule_id,)).fetchone()
        return self.rule(row) if row else None

    def toggle(self, rule_id: int, enable: bool, now: datetime) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT enabled_at FROM rules WHERE id=?", (rule_id,)).fetchone()
            if row is None:
                return False
            if enable != (row["enabled_at"] is not None):
                conn.execute(
                    """
                    UPDATE rules SET enabled_at=?, revision=revision+1,
                                     last_candle=NULL, last_match=0
                    WHERE id=?
                    """,
                    (int(now.timestamp()) if enable else None, rule_id),
                )
        return True

    def claim(
        self, rule: Rule, candle: int, close_time: int, matched: bool, now: int
    ) -> int | None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM rules WHERE id=?", (rule.id,)).fetchone()
            if (
                row is None
                or row["enabled_at"] is None
                or row["revision"] != rule.revision
                or close_time <= row["enabled_at"]
                or (row["last_candle"] is not None and candle <= row["last_candle"])
            ):
                return None
            conn.execute(
                "UPDATE rules SET last_candle=?, last_match=? WHERE id=?",
                (candle, matched, rule.id),
            )
            if not matched or row["last_match"]:
                return None
            delivery = conn.execute(
                """
                INSERT INTO deliveries (rule_id, candle, created_at, status)
                VALUES (?, ?, ?, 'pending') ON CONFLICT (rule_id, candle) DO NOTHING RETURNING id
                """,
                (rule.id, candle, now),
            ).fetchone()
            return delivery["id"] if delivery else None

    def delivery(self, delivery_id: int, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE deliveries SET status=? WHERE id=? AND status='pending'",
                (status, delivery_id),
            )

    def deliveries(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT d.id, r.symbol, r.interval, d.candle, d.status
                FROM deliveries d JOIN rules r ON r.id=d.rule_id ORDER BY d.id DESC LIMIT 10
                """
            ).fetchall()

    def offset(self) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT next_update FROM telegram_cursor WHERE singleton=1"
            ).fetchone()
        return row[0] if row else 0

    def save_offset(self, offset: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO telegram_cursor (singleton, next_update) VALUES (1, ?)
                ON CONFLICT (singleton) DO UPDATE
                SET next_update=max(next_update, excluded.next_update)
                """,
                (offset,),
            )
