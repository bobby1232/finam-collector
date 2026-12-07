from datetime import UTC, datetime, timedelta

from app.hsv_replay import frames_at


def test_replay_does_not_read_future_buckets():
    now = datetime(2026, 12, 1, 10, 1, tzinfo=UTC)
    times = [now - timedelta(minutes=16), now - timedelta(minutes=1)]
    bars = [{"timestamp": stamp} for stamp in times]
    assert frames_at({"15m": bars}, {"15m": times}, now) == {"15m": bars[:1]}


def test_600_exchange_minutes_skip_clearing_break_and_do_not_fill_missing_quotes():
    from app.hsv_replay import trading_minutes
    from telegram_signals.hsv import outcome

    start = datetime(2026, 3, 20, 10, 58, tzinfo=UTC)  # 13:58 Moscow, before legacy clearing.
    schedule = trading_minutes("SI@CONT", start, start + timedelta(days=4))[:600]
    assert len(schedule) == 600
    assert schedule[2] == start + timedelta(minutes=7)
    assert schedule[-1] + timedelta(minutes=1) > start + timedelta(minutes=600)
    profile = {
        "side": "LONG",
        "conditional": False,
        "tp1": 110,
        "tp2": 120,
        "stop": 90,
        "actual_contract": "SiH6@RTSX",
    }
    bars = [
        {
            "timestamp": at,
            "open": 100,
            "close": 100,
            "high": 101,
            "low": 99,
            "contract": "SiH6@RTSX",
        }
        for at in schedule
    ]
    as_of = schedule[-1] + timedelta(minutes=1)
    assert outcome(profile, bars, as_of, schedule)["activation"] == "ENTERED"
    assert outcome(profile, bars[1:], as_of, schedule) is None
    assert outcome(profile, bars, as_of - timedelta(seconds=1), schedule) is None
    assert outcome(profile, bars, as_of, schedule[:-1]) is None


def test_replay_frames_stop_at_previous_contract():
    now = datetime(2026, 12, 18, 12, tzinfo=UTC)
    stamps = [now - timedelta(hours=i) for i in (3, 2, 1)]
    bars = [
        {"timestamp": stamp, "contract": contract, "valid_ohlc": True}
        for stamp, contract in zip(stamps, ("SiZ6@RTSX", "SiH7@RTSX", "SiH7@RTSX"), strict=True)
    ]
    assert frames_at({"1h": bars}, {"1h": stamps}, now, "SiH7@RTSX") == {"1h": bars[1:]}
