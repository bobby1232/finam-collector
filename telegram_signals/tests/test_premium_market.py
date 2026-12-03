"""Regressions for market data acquisition, scenario gating and transaction costs."""

from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from telegram_signals.clients import Collector
from telegram_signals.reports.market import build_report, fetch_premium_snapshot, make_trade
from telegram_signals.reports.schema import PremiumSnapshot, PremiumTerms, Scenario
from telegram_signals.tests.premium_fixtures import NOW, SYMBOL, snapshot


@pytest.mark.asyncio
async def test_live_snapshot_uses_collector_and_only_closed_rsi_samples():
    def handle(request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "degraded",
                    "poll_seconds": 30,
                    "instruments": {
                        f"{SYMBOL}|TIME_FRAME_M1": {"last_error": None},
                        "OTHER|TIME_FRAME_M1": {"last_error": "other instrument"},
                    },
                },
            )
        if path == "/api/decision/si":
            return httpx.Response(
                200,
                json={
                    "symbol": SYMBOL,
                    "generated_at": NOW.isoformat(),
                    "verdict": {"action": "WAIT"},
                },
            )
        if path.startswith("/api/chart/instruments"):
            return httpx.Response(200, json={"tick_size": 1})
        if path == "/bars":
            return httpx.Response(
                200,
                json={
                    "symbol": SYMBOL,
                    "timeframe": "TIME_FRAME_M1",
                    "bars": [{"timestamp": NOW.isoformat(), "close": 104, "source": "finam"}],
                },
            )
        interval = request.url.params["interval"]
        latest = NOW.replace(minute=NOW.minute // 15 * 15 if interval != "1h" else 0)
        step = {"5m": 5, "15m": 15, "1h": 60}[interval]

        def candle(ts, close):
            return {
                "timestamp": ts.isoformat(),
                "open": 100,
                "close": close,
                "high": max(110, close),
                "low": 99,
                "volume": 230,
                "first_minute": ts.isoformat(),
                "minute_count": step,
                "contract_count": 1,
            }

        return httpx.Response(
            200,
            json={
                "symbol": SYMBOL,
                "interval": interval,
                "bars": [
                    candle(latest - timedelta(minutes=step), 101),
                    candle(latest, 250),
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://collector.example", transport=httpx.MockTransport(handle)
    ) as client:
        market = await fetch_premium_snapshot(Collector(client), SYMBOL, NOW)
    assert market.price == 104
    assert market.quote_source == "finam"
    assert market.symbol_error is False
    assert market.instrument_errors == 1
    assert market.engine_action == "WAIT"
    assert market.frames["5m"][-1].complete is False
    assert market.indicators["5m"]["close"] == 101
    assert PremiumSnapshot.from_json(market.to_json()) == market
    assert replace(market, generated_at=NOW + timedelta(seconds=1)).data_id == market.data_id


@pytest.mark.parametrize(
    ("side", "scenario", "expected"),
    [
        ("LONG", Scenario(100, 100, 90, 110, 120, ""), (19.78, 10.19)),
        ("SHORT", Scenario(100, 100, 110, 90, 80, ""), (19.82, 10.21)),
    ],
)
def test_economics_is_symmetric_except_for_exit_notional(side, scenario, expected):
    market = snapshot(NOW, NOW, 1)
    initial = make_trade(market, scenario, side, PremiumTerms())
    assert initial.gross_rr == 2
    assert (initial.net_profit, initial.net_loss) == pytest.approx(expected)
    assert initial.net_rr == pytest.approx(expected[0] / expected[1])
    final = make_trade(market, scenario, side, PremiumTerms(quantity=2, slippage=1))
    assert final.slippage_cost == 4
    assert final.net_rr < initial.net_rr


def test_stale_data_engine_veto_and_comparison_identity():
    current = snapshot(NOW, NOW, 1)
    previous = snapshot(NOW - timedelta(minutes=16), NOW - timedelta(minutes=16), 1)
    report = build_report(current, previous)
    assert report.previous_at == previous.generated_at
    assert report.change_points == pytest.approx(current.price - previous.price)
    assert report.indicators[0].delta == pytest.approx(
        current.indicators["5m"]["rsi14"] - previous.indicators["5m"]["rsi14"]
    )
    for blocked in (
        replace(current, quote_at=NOW - timedelta(minutes=4)),
        replace(current, symbol_error=True),
        replace(current, engine_action="NO_TRADE"),
    ):
        result = build_report(blocked, previous)
        assert result.status == "NO TRADE"
        assert result.trade is None


@pytest.mark.parametrize(("side", "direction"), [("LONG", 1), ("SHORT", -1)])
def test_confirmation_requires_a_new_complete_candle_and_known_health(side, direction):
    previous_time = NOW - timedelta(minutes=31)
    previous = snapshot(previous_time, previous_time, direction)
    prior_report = build_report(previous)
    zone = prior_report.long if direction == 1 else prior_report.short
    assert zone is not None

    current = snapshot(NOW, NOW, direction)
    bars = current.frames["15m"]
    index = max(index for index, bar in enumerate(bars) if bar.complete)
    entry = zone.high if direction == 1 else zone.low
    price = (entry + zone.target1) / 2
    signal = replace(
        bars[index],
        open=entry,
        high=max(entry, price),
        low=min(entry, price),
        close=price,
    )
    frames = {**current.frames, "15m": (*bars[:index], signal, *bars[index + 1 :])}
    observed = replace(current, frames=frames, price=price)

    confirmed = build_report(observed, previous)
    assert confirmed.status == "ENTRY CONFIRMED"
    assert confirmed.side == side
    assert confirmed.trade.entry == entry

    unknown_health = build_report(replace(observed, symbol_error=None), previous)
    assert unknown_health.status != "ENTRY CONFIRMED"
    unavailable = replace(signal, coverage_known=False)
    partial_frames = {**frames, "15m": (*bars[:index], unavailable, *bars[index + 1 :])}
    assert build_report(replace(observed, frames=partial_frames), previous).status != (
        "ENTRY CONFIRMED"
    )
