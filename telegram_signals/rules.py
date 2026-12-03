"""Declarative buy rules evaluated against observed closed candles."""

import math
import operator
import re
from dataclasses import dataclass

from finam_mcp.analytics import ema, wilder_atr, wilder_rsi
from finam_mcp.market import Bar

INTERVALS = {"1m": 14, "5m": 14, "15m": 30, "1h": 60}
METRICS = {"close", "volume", "ema20", "ema50", "ema200", "rsi14", "atr14", "vwap"}
COMPARISONS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
TERM = re.compile(r"([a-z0-9]+)\s*(>=|<=|>|<)\s*([^\s]+)")
SYMBOL = re.compile(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Condition:
    left: str
    operator: str
    right: str | float

    @property
    def expression(self) -> str:
        value = self.right if isinstance(self.right, str) else repr(self.right).removesuffix(".0")
        return f"{self.left} {self.operator} {value}"


@dataclass(frozen=True)
class Rule:
    symbol: str
    interval: str
    name: str
    conditions: tuple[Condition, ...]
    id: int = 0
    revision: int = 0
    enabled: bool = False

    @property
    def expression(self) -> str:
        return " & ".join(term.expression for term in self.conditions)


@dataclass(frozen=True)
class ConditionResult:
    condition: Condition
    left: float | None
    right: float | None
    passed: bool | None


def parse_rule(symbol: str, interval: str, name: str, expression: str) -> Rule:
    if len(symbol) > 40 or not SYMBOL.fullmatch(symbol):
        raise ValueError("Укажи символ Collector, например SI@CONT.")
    if interval not in INTERVALS:
        raise ValueError("Доступные интервалы: 1m, 5m, 15m, 1h.")
    if not 1 <= len(name) <= 36 or not name.isprintable():
        raise ValueError("Название должно содержать от 1 до 36 печатных символов.")
    terms = expression.lower().split("&")
    if len(expression) > 280 or not 1 <= len(terms) <= 5:
        raise ValueError("Укажи от одного до пяти условий через &.")
    conditions = []
    for term in terms:
        match = TERM.fullmatch(term.strip())
        if not match or match[1] not in METRICS:
            raise ValueError("Условие должно иметь форму «индикатор > число или индикатор».")
        right: str | float = match[3]
        if right not in METRICS:
            try:
                right = float(right)
            except ValueError as exc:
                raise ValueError("Справа нужен известный индикатор или число.") from exc
            if not math.isfinite(right):
                raise ValueError("Порог должен быть конечным числом.")
        conditions.append(Condition(match[1], match[2], right))
    return Rule(symbol, interval, name, tuple(conditions))


def metrics(bars: list[Bar]) -> dict[str, float | None]:
    closes = [bar["close"] for bar in bars]
    latest = bars[-1]
    return {
        "close": latest["close"],
        "volume": latest["volume"],
        "vwap": latest.get("vwap"),
        "rsi14": wilder_rsi(closes, 14),
        "ema20": ema(closes, 20),
        "ema50": ema(closes, 50),
        "ema200": ema(closes, 200),
        "atr14": wilder_atr(bars, 14),
    }


def evaluate(rule: Rule, values: dict[str, float | None]) -> tuple[ConditionResult, ...]:
    results = []
    for term in rule.conditions:
        left = values[term.left]
        right = values[term.right] if isinstance(term.right, str) else term.right
        passed = None if left is None or right is None else COMPARISONS[term.operator](left, right)
        results.append(ConditionResult(term, left, right, passed))
    return tuple(results)
