from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from telegram_signals.hsv import (
    VERSION,
    fingerprint,
    fingerprint_with_reason,
    outcome,
    similarity,
    summarize,
    wilson_interval,
)
from telegram_signals.report_service import PremiumReports
from telegram_signals.reports.market import make_trade
from telegram_signals.reports.schema import PremiumSnapshot, PremiumTerms, Scenario

NOW = datetime(2026, 12, 7, 12, 43, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
SYMBOL = "SiZ6@RTSX"


@pytest.fixture
def waiting_long():
    indicators = {
        frame: {"atr14": 156, "rsi14": 54, "ema20": 83230, "ema50": 83200, "ema200": 83130}
        for frame in ("5m", "15m", "1h")
    }
    snapshot = PremiumSnapshot(SYMBOL, NOW, NOW - MINUTE, 83368, {}, indicators)
    zone = Scenario(82820, 82888, 82732, 83044, 83200, "")
    trade = make_trade(snapshot, zone, "LONG", PremiumTerms())
    report = SimpleNamespace(
        status="WAIT", side="LONG", freshness="Свежие", trade=trade, methodology="v4"
    )
    return snapshot, report


def test_similarity_requires_same_status(waiting_long):
    snapshot, report = waiting_long
    profile = fingerprint(snapshot, report)
    assert profile["price"] == 83368
    assert (profile["entry"], profile["stop"], profile["tp1"], profile["tp2"]) == (
        82888,
        82732,
        83044,
        83200,
    )
    historical = {**profile, "symbol": "SI@CONT"}
    assert similarity(profile, historical) == 1
    assert similarity(profile, {**historical, "status": "ENTRY CONFIRMED"}) is None


@pytest.mark.asyncio
async def test_control_wait_long_requests_continuous_history(waiting_long):
    snapshot, report = waiting_long
    upstream = Mock()
    upstream.json.return_value = {
        "version": VERSION,
        "symbol": "SI@CONT",
        "coverage": {"days": 0},
        "rows": [],
    }
    get = AsyncMock(return_value=upstream)
    service = PremiumReports(
        None, SimpleNamespace(client=SimpleNamespace(get=get)), None, None, None
    )
    result = await service.validate_history(snapshot, report)
    get.assert_awaited_once_with(
        "/api/hsv/candidates",
        headers={"X-Request-ID": result["request_id"]},
        params={
            "symbol": "SI@CONT",
            "side": "LONG",
            "status": "WAIT",
            "as_of": NOW.isoformat(),
        },
    )
    assert result["reason_code"] == "NO_REPLAY_COVERAGE"
    assert result["status"] == "INSUFFICIENT_SAMPLE"
    report.trade = replace(report.trade, entry=82700)
    result = await service.validate_history(snapshot, report)
    assert result["reason_code"] == "INVALID_PLAN_GEOMETRY"
    assert get.await_count == 2
    get.assert_awaited_with(
        "/api/hsv/candidates",
        headers={"X-Request-ID": result["request_id"]},
        params={"symbol": "SI@CONT", "as_of": NOW.isoformat()},
    )


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("is_demo", True, "DEMO_SNAPSHOT"),
        ("symbol", "OTHER@RTSX", "UNSUPPORTED_INSTRUMENT"),
        ("price", 0, "INVALID_MARKET_PRICE"),
        ("indicators", {}, "INVALID_ATR15M"),
        ("status", "SCENARIO INVALIDATED", "UNSUPPORTED_SCENARIO_STATUS"),
        ("side", None, "MISSING_OR_INVALID_SIDE"),
        ("trade", None, "MISSING_TRADE_PLAN"),
        ("freshness", "Устарели", "STALE_MARKET_DATA"),
    ],
)
def test_unavailable_reason(waiting_long, field, value, code):
    snapshot, report = waiting_long
    if hasattr(snapshot, field):
        snapshot = replace(snapshot, **{field: value})
    else:
        setattr(report, field, value)
    assert fingerprint_with_reason(snapshot, report) == (None, code)


def future(start, price, count=600):
    stamps = [start + i * MINUTE for i in range(count)]
    bars = [
        {
            "timestamp": stamp,
            "open": price,
            "high": price + 1,
            "low": price - 1,
            "close": price,
            "contract": SYMBOL,
        }
        for stamp in stamps
    ]
    return stamps, bars


def test_missing_future_is_not_timeout(waiting_long):
    stamps, _ = future(NOW, 83368)
    assert outcome(fingerprint(*waiting_long), [], NOW + timedelta(hours=12), stamps) is None
    assert summarize([])["status"] == "INSUFFICIENT_SAMPLE"
    assert summarize([])["horizons"][0]["tp1"] is None


def test_confirmed_outcome_starts_at_exact_signal_minute(waiting_long):
    profile = {**fingerprint(*waiting_long), "conditional": False}
    stamps, bars = future(NOW, 82900)
    bars[0]["high"] = 83300
    result = outcome(profile, bars, NOW + timedelta(hours=10), stamps)
    assert result == {"tp1": 1, "tp2": 1, "sl": None, "activation": "ENTERED", "entry_at": 0}
    bars[0]["low"] = 82700
    assert outcome(profile, bars, NOW + timedelta(hours=10), stamps) is None


def test_wait_ignores_targets_before_zone_and_after_confirmation_precedes_entry(waiting_long):
    profile = {**fingerprint(*waiting_long), "actual_contract": SYMBOL}
    start = NOW.replace(minute=45)
    stamps, bars = future(start, 82900)
    bars[0]["high"] = 83368  # Early TP2 while the setup is still pending.
    no_entry = outcome(profile, bars, stamps[-1] + MINUTE, stamps)
    assert no_entry == {
        "tp1": None,
        "tp2": None,
        "sl": None,
        "activation": "NO_CONFIRMATION",
        "entry_at": None,
    }
    assert summarize([{**no_entry, "similarity": 1}])["distribution"]["No entry"] == 1
    bars[5]["low"] = 82855
    bars[14].update(close=82930, high=83350)  # Closing candle confirms, its high is pre-entry.
    bars[16]["high"] = 83220
    result = outcome(profile, bars, stamps[-1] + MINUTE, stamps)
    assert result == {"tp1": 17, "tp2": 17, "sl": None, "activation": "ENTERED", "entry_at": 16}
    bars[15].update(open=83100, high=83110)
    skipped = outcome(profile, bars, stamps[-1] + MINUTE, stamps)
    assert skipped["activation"] == "ENTRY_OUTSIDE_RANGE"
    assert skipped["tp1"] is None
    bars[15]["contract"] = "SiH7@RTSX"
    assert outcome(profile, bars, stamps[-1] + MINUTE, stamps) is None


def test_stop_before_confirmation_is_invalidation_not_trade_loss(waiting_long):
    profile = fingerprint(*waiting_long)
    stamps, bars = future(NOW.replace(minute=45), 82900)
    bars[14].update(low=82699, close=82701)
    result = outcome(profile, bars, stamps[-1] + MINUTE, stamps)
    assert result["activation"] == "INVALIDATED_BEFORE_ENTRY"
    assert result["entry_at"] is None
    assert result["sl"] is None


def test_wilson_interval_and_counts():
    assert wilson_interval(68, 100) == [58.3, 76.3]
    assert wilson_interval(0, 0) is None
    summary = summarize(
        [{"tp1": 10, "tp2": None, "sl": None, "similarity": 0.9} for _ in range(30)]
    )
    assert summary["horizons"][0]["tp1_hits"] == 30
    assert summary["horizons"][0]["tp1_ci"] == [88.6, 100]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http_status", "body", "reason"),
    [
        (404, {"detail": "Not Found"}, "HSV_HTTP_ERROR"),
        (503, {"detail": {"reason_code": "HSV_TABLE_MISSING"}}, "HSV_TABLE_MISSING"),
        (503, {"detail": {"reason_code": "untrusted upstream text"}}, "HSV_HTTP_ERROR"),
        (200, {"version": VERSION}, "HSV_RESPONSE_FORMAT"),
        (200, {"version": "hsv-replay-v2"}, "INCOMPATIBLE_REPLAY"),
        (
            200,
            {
                "version": VERSION,
                "symbol": "SI@CONT",
                "rows": [],
                "coverage": {"days": 0},
                "reason_code": "HSV_EMPTY_STORE",
            },
            "HSV_EMPTY_STORE",
        ),
    ],
)
async def test_worker_preserves_safe_reason(waiting_long, http_status, body, reason, caplog):
    def upstream(request):
        assert request.url.params["symbol"] == "SI@CONT"
        assert UUID(request.headers["X-Request-ID"]).hex == request.headers["X-Request-ID"]
        safe_body = body
        if isinstance(body.get("detail"), dict):
            safe_body = {
                "detail": {**body["detail"], "request_id": request.headers["X-Request-ID"]}
            }
        return httpx.Response(http_status, json=safe_body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), base_url="http://collector.test"
    ) as client:
        service = PremiumReports(None, SimpleNamespace(client=client), None, None, None)
        result = await service.scenario_history(*waiting_long)
    assert result["reason_code"] == reason
    assert UUID(result["request_id"]).hex == result["request_id"]
    assert "untrusted upstream text" not in caplog.text
    if http_status >= 400:
        assert result["http_status"] == http_status
        assert result["request_id"] in caplog.text


@pytest.mark.asyncio
async def test_validate_history_lookback_uses_configured_window(waiting_long, monkeypatch):
    snapshot, report = waiting_long
    profile, _ = fingerprint_with_reason(snapshot, report)
    recent = {**profile, "time": (NOW - timedelta(days=50)).isoformat()}
    stale = {**profile, "time": (NOW - timedelta(days=200)).isoformat()}

    def upstream(rows):
        payload = Mock()
        payload.json.return_value = {
            "version": VERSION,
            "symbol": "SI@CONT",
            "coverage": {"days": len(rows), "days_with_candles": len(rows)},
            "rows": rows,
        }
        return SimpleNamespace(client=SimpleNamespace(get=AsyncMock(return_value=payload)))

    def row(historical):
        return {
            "profile": historical,
            "outcome": None,
            "outcome_available_at": (NOW - timedelta(days=1)).isoformat(),
            "outcome_reason": None,
        }

    monkeypatch.delenv("HISTORICAL_LOOKBACK_DAYS", raising=False)
    service = PremiumReports(None, upstream([row(stale), row(recent)]), None, None, None)
    result = await service.validate_history(snapshot, report)
    assert result["diagnostics"]["filtered"] == 2
    assert "OUTSIDE_LOOKBACK" not in result["diagnostics"]["excluded_by_filter"]

    monkeypatch.setenv("HISTORICAL_LOOKBACK_DAYS", "30")
    service = PremiumReports(None, upstream([row(stale), row(recent)]), None, None, None)
    result = await service.validate_history(snapshot, report)
    assert result["diagnostics"]["filtered"] == 1
    assert result["diagnostics"]["excluded_by_filter"]["OUTSIDE_LOOKBACK"] == 1
