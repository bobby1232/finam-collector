from datetime import UTC, date, datetime

import pytest

import app.main as main_module


class NoFinamCalls:
    async def bars(self, *_args, **_kwargs):
        raise AssertionError("Finam must not be called for MOEX-only symbols")


class FakeDB:
    def __init__(self):
        self.upserts = []

    def latest_timestamp(self, *_args):
        return None

    def upsert_bars(self, *args, **_kwargs):
        self.upserts.append(args)
        return len(args[2]) if len(args) > 2 and args[2] else 0


@pytest.mark.asyncio
async def test_sync_one_skips_finam_for_moex_only(monkeypatch):
    monkeypatch.setitem(main_module.state, "instruments", {})
    monkeypatch.setattr(main_module, "MOEX_ONLY_SYMBOLS", {"CNYRUB_TOM@CETS"})
    db = FakeDB()
    await main_module.sync_one(db, NoFinamCalls(), "CNYRUB_TOM@CETS", "TIME_FRAME_M1", 7)
    assert main_module.state["instruments"] == {}
    assert db.upserts == []


@pytest.mark.asyncio
async def test_sync_one_still_uses_finam_for_other_symbols(monkeypatch):
    monkeypatch.setitem(main_module.state, "instruments", {})
    monkeypatch.setattr(main_module, "MOEX_ONLY_SYMBOLS", {"CNYRUB_TOM@CETS"})

    class Finam:
        async def bars(self, _symbol, _timeframe, _start, _end):
            return [
                {
                    "timestamp": "2026-12-01T10:00:00Z",
                    "open": "12.3",
                    "high": "12.4",
                    "low": "12.2",
                    "close": "12.35",
                    "volume": None,
                }
            ]

    db = FakeDB()
    await main_module.sync_one(db, Finam(), "CRH7@RTSX", "TIME_FRAME_M1", 7)
    entry = main_module.state["instruments"]["CRH7@RTSX|TIME_FRAME_M1"]
    assert entry["last_error"] is None
    assert entry["written"] == 1
    assert entry["finam_symbol"] == "CRH7@RTSX"
    assert db.upserts and db.upserts[0][0] == "CRH7@RTSX"


@pytest.mark.asyncio
async def test_live_moex_collects_current_date_without_backfill_checkpoint(monkeypatch):
    spot = "CNYRUB_TOM@CETS"
    monkeypatch.setitem(main_module.state, "instruments", {})
    now = datetime(2026, 12, 1, 10, tzinfo=UTC)

    class Moex:
        async def minute_bars(self, symbol, day):
            assert symbol == spot
            assert day in {date(2026, 11, 30), date(2026, 12, 1)}
            return (
                [{"timestamp": "2026-12-01T10:00:00Z", "volume": None}] if day == now.date() else []
            )

    db = FakeDB()
    await main_module.sync_moex_one(db, Moex(), spot, now)
    assert db.upserts == [
        (spot, "TIME_FRAME_M1", [{"timestamp": "2026-12-01T10:00:00Z", "volume": None}], "moex")
    ]
    entry = main_module.state["instruments"][f"{spot}|TIME_FRAME_M1"]
    assert entry["sync"] == "moex"
    assert entry["written"] == 1
