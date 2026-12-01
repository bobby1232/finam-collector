from datetime import date

import httpx
import pytest

import app.config as config
from app.config import backfill_start_for, parse_backfill_overrides
from app.moex import MoexClient


@pytest.mark.asyncio
async def test_currency_pair_backfill_uses_cets_board():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == (
            "/iss/engines/currency/markets/selt/boards/CETS/securities/CNYRUB_TOM/candles.json"
        )
        assert request.url.params["interval"] == "1"
        assert request.url.params["from"] == "2026-11-27"
        return httpx.Response(
            200,
            json={
                "candles": {
                    "columns": ["begin", "open", "high", "low", "close", "volume"],
                    "data": [["2026-11-27 09:00:00", 12.33, 12.3455, 12.3295, 12.343, None]],
                }
            },
        )

    moex = MoexClient(transport=httpx.MockTransport(handler))
    try:
        bars = await moex.minute_bars("CNYRUB_TOM@CETS", date(2026, 11, 27))
    finally:
        await moex.close()
    assert bars[0]["timestamp"] == "2026-11-27T06:00:00Z"
    assert bars[0]["volume"] is None


def test_backfill_overrides_parsing():
    assert parse_backfill_overrides("") == {}
    assert parse_backfill_overrides("CNYRUB_TOM@CETS=2023-12-01") == {
        "CNYRUB_TOM@CETS": date(2023, 12, 1)
    }
    assert parse_backfill_overrides("A@X=2024-01-01, B@Y=2024-06-30") == {
        "A@X": date(2024, 1, 1),
        "B@Y": date(2024, 6, 30),
    }
    with pytest.raises(RuntimeError, match="Invalid BACKFILL_FROM_OVERRIDES date"):
        parse_backfill_overrides("CNYRUB_TOM@CETS=not-a-date")
    with pytest.raises(RuntimeError, match="expected SYMBOL"):
        parse_backfill_overrides("=2023-12-01")


def test_backfill_start_for_prefers_override(monkeypatch):
    monkeypatch.setattr(config, "BACKFILL_FROM_OVERRIDES", {"CNYRUB_TOM@CETS": date(2023, 12, 1)})
    assert backfill_start_for("CNYRUB_TOM@CETS", date(2026, 6, 1)) == date(2023, 12, 1)
    assert backfill_start_for("GAZP@MISX", date(2026, 6, 1)) == date(2026, 6, 1)
