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
    entry = main_module.state["instruments"]["CNYRUB_TOM@CETS|TIME_FRAME_M1"]
    assert entry["last_error"] is None
    assert entry["sync"] == "skipped-moex-only"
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
