"""Serializable market observations and the presentation contract for Premium V4."""

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal

from finam_mcp.analytics import parse_timestamp

Side = Literal["LONG", "SHORT"]
Status = Literal[
    "WAIT",
    "LONG",
    "SHORT",
    "LONG ZONE NEAR",
    "SHORT ZONE NEAR",
    "ENTRY CONFIRMED",
    "SCENARIO INVALIDATED",
    "NO TRADE",
    "DATA UNAVAILABLE",
]
METHODOLOGY = "Premium V4.1"


@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    complete: bool = True
    coverage_known: bool = True
    contract: str | None = None


@dataclass(frozen=True)
class PremiumSnapshot:
    symbol: str
    generated_at: datetime
    quote_at: datetime | None
    price: float | None
    frames: dict[str, tuple[Candle, ...]]
    indicators: dict[str, dict[str, float | None]]
    tick_size: float | None = None
    rub_per_point: float | None = None
    engine_action: str | None = None
    collector_health: str | None = None
    symbol_error: bool | None = None
    poll_seconds: int | None = None
    instrument_errors: int | None = None
    mcp_ready: str = "Не проверялось"
    chart_timeframe: str = "5m"
    is_demo: bool = False
    quote_source: str | None = None
    engine_as_of: datetime | None = None

    def to_json(self) -> str:
        return json.dumps(
            asdict(self),
            default=datetime.isoformat,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        )

    @classmethod
    def from_json(cls, serialized: str) -> "PremiumSnapshot":
        data = json.loads(serialized)
        for key in ("generated_at", "quote_at", "engine_as_of"):
            if data.get(key) is not None:
                data[key] = parse_timestamp(data[key])
        data["frames"] = {
            frame: tuple(
                Candle(**{**row, "timestamp": parse_timestamp(row["timestamp"])}) for row in bars
            )
            for frame, bars in data["frames"].items()
        }
        return cls(**data)

    @property
    def data_id(self) -> str:
        """Stable key for the same market observations across report attempts."""
        data = json.loads(self.to_json())
        data.pop("generated_at")
        data.pop("engine_as_of")
        return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class PremiumTerms:
    quantity: int = 1
    fee_rate: float = 0.001
    rub_per_point: float | None = None
    slippage: float = 0

    def __post_init__(self) -> None:
        if type(self.quantity) is not int or not 1 <= self.quantity <= 1_000_000:
            raise ValueError("Количество должно быть целым числом от 1 до 1 000 000.")
        if not math.isfinite(self.fee_rate) or not 0 <= self.fee_rate <= 0.1:
            raise ValueError("Комиссия за сторону должна быть в диапазоне от 0 до 10%.")
        if not math.isfinite(self.slippage) or not 0 <= self.slippage <= 1_000_000:
            raise ValueError("Проскальзывание в пунктах должно быть неотрицательным.")
        if self.rub_per_point is not None and not 0 < self.rub_per_point <= 1_000_000:
            raise ValueError("Стоимость пункта должна быть положительным числом.")


@dataclass(frozen=True)
class Scenario:
    low: float
    high: float
    stop: float
    target1: float
    target2: float
    condition: str


@dataclass(frozen=True)
class IndicatorRow:
    label: str
    previous: float | str | None
    current: float | str | None
    delta: float | str | None


@dataclass(frozen=True)
class Trade:
    side: Side
    scenario: Scenario
    entry: float
    stop: float
    target1: float
    target2: float
    risk_points: float
    tp1_points: float
    tp2_points: float
    gross_rr: float
    net_rr: float | None
    open_fee: float | None
    close_fee: float | None
    total_fee: float | None
    slippage_cost: float | None
    breakeven: float | None
    net_profit: float | None
    net_loss: float | None
    quantity: int
    fee_rate: float
    slippage: float
    rub_per_point: float | None


@dataclass(frozen=True)
class PremiumReport:
    symbol: str
    generated_at: datetime
    quote_at: datetime | None
    price: float | None
    change_points: float | None
    change_pct: float | None
    reference_at: datetime | None
    status: Status
    side: Side | None
    summary: str
    candles: list[Candle]
    levels: list[tuple[str, float]]
    long: Scenario | None
    short: Scenario | None
    indicators: list[IndicatorRow]
    comments: list[str]
    volume: list[Candle]
    volume_comment: str
    trade: Trade | None
    valid_until: datetime | None
    health: list[tuple[str, str]]
    limitations: list[str]
    report_id: str
    previous_at: datetime | None
    is_demo: bool
    methodology: str
    chart_timeframe: str
    freshness: str
    market_notes: list[str]
    priority: str
    confirmation: str
    invalidation: str
    alternative: str
    asset_unit: str
    last_candle_at: datetime | None
    reference_label: str
    historical_validation: dict | None = None
    historical_similarity: dict | None = None
