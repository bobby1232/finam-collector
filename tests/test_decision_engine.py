from datetime import UTC, datetime, timedelta

from app.decision import (
    DECISION_INTERVAL_SECONDS,
    VERDICTS,
    adx_series,
    build_si_entry_decision,
    completed_bars,
    compute_score,
    current_bucket,
    evaluate_candle_factors,
    evaluate_order_flow_factors,
    historical_analogs,
    macd_parts,
    parse_book_levels,
    rsi_bucket,
    trend_direction,
)

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def make_bars(closes, start_ts, step_seconds=DECISION_INTERVAL_SECONDS):
    bars = []
    for i, close in enumerate(closes):
        ts = start_ts + timedelta(seconds=step_seconds * i)
        bars.append(
            {
                "timestamp": ts,
                "open": close - 1.0,
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
                "volume": 100.0,
                "source": "finam",
            }
        )
    return bars


def rising_closes(n, base=80000.0, step=25.0):
    return [base + step * i for i in range(n)]


def hourly_bars(closes15, start_ts):
    return make_bars(closes15[::4], start_ts, step_seconds=3600)


class FakeDB:
    def __init__(self, bars15, bars1h, orderbook=None, trades=None, oi=None):
        self.bars15 = bars15
        self.bars1h = bars1h
        self.orderbook = orderbook
        self.trades = trades
        self.oi = oi

    def chart_bars(self, _ticker, _timeframe, _start, _end, _max_points, interval):
        return self.bars15 if interval == "15m" else self.bars1h

    def latest_orderbook_snapshot(self, _ticker):
        return self.orderbook

    def recent_trades_summary(self, _ticker, _since):
        return self.trades

    def open_interest_change(self, _ticker, _since):
        return self.oi


def balanced_book(ts):
    levels = [
        {"price": {"value": "80000"}, "buy_size": {"value": "10"}, "sell_size": {"value": "10"}},
        {"price": {"value": "80005"}, "buy_size": {"value": "10"}},
        {"price": {"value": "80010"}, "sell_size": {"value": "10"}},
    ]
    return {"collected_at": ts, "levels": levels}


def balanced_trades():
    return {"trades": 10, "buy_size": 50, "sell_size": 50, "last_trade_at": NOW}


def flat_oi():
    return {
        "first_value": 1000000,
        "last_value": 1000000,
        "first_at": NOW - timedelta(hours=1),
        "last_at": NOW,
        "samples": 4,
    }


def test_trend_direction_states():
    assert trend_direction(105, 100, 95) == (1, "up")
    assert trend_direction(95, 100, 105) == (-1, "down")
    assert trend_direction(100, 100, 105) == (0, "mixed")
    assert trend_direction(None, 100, 105) == (0, "insufficient_data")


def test_rsi_bucket_boundaries():
    assert rsi_bucket(None) == "unknown"
    assert rsi_bucket(30) == "oversold"
    assert rsi_bucket(40) == "weak"
    assert rsi_bucket(50) == "neutral"
    assert rsi_bucket(60) == "strong"
    assert rsi_bucket(75) == "overbought"


def test_parse_book_levels_sorts_and_limits_depth():
    levels = [
        {"price": {"value": "80005"}, "sell_size": {"value": "3"}},
        {"price": {"value": "80000"}, "buy_size": {"value": "5"}},
        {"price": {"value": "79995"}, "buy_size": {"value": "7"}},
        {"price": {"value": "80010"}, "sell_size": {"value": "2"}},
        "junk",
        {"price": None, "buy_size": {"value": "1"}},
    ]
    bids, asks = parse_book_levels(levels, depth=1)
    assert bids == [(80000.0, 5.0)]
    assert asks == [(80005.0, 3.0)]


def test_macd_parts_detects_uptrend_and_short_series():
    # Accelerating series keeps MACD line above its signal; a perfectly linear
    # ramp would put them on the same value by construction.
    closes = [80000.0 + 0.5 * i * i for i in range(60)]
    line, signal = macd_parts(closes)
    assert line is not None and signal is not None and line > signal
    assert macd_parts(closes[:10]) == (None, None)


def test_completed_bars_drops_incomplete_tail():
    closes = rising_closes(5)
    bars = make_bars(closes, NOW - timedelta(seconds=900 * 4))
    bars.append({**bars[-1], "timestamp": NOW - timedelta(seconds=30)})
    completed = completed_bars(bars, 900, NOW)
    assert len(completed) == 4


def test_adx_series_strong_on_trending_series():
    bars = make_bars(rising_closes(120), NOW - timedelta(seconds=900 * 119))
    ax = [v for v in adx_series(bars) if v is not None]
    assert ax and ax[-1] > 25


def test_compute_score_bounds_and_weights():
    factors = [
        {"weight": 1.0, "direction": 1},
        {"weight": 1.5, "direction": -1},
        {"weight": 0.5, "direction": 0},
    ]
    score = compute_score(factors)
    assert 0 <= score["value"] <= 100
    assert score["long_factors"] == 1 and score["short_factors"] == 1
    assert score["total_weight"] == 3.0


def test_order_flow_factors_report_missing_when_no_data():
    bars = make_bars(rising_closes(60), NOW - timedelta(seconds=900 * 59))
    factors = evaluate_order_flow_factors(bars, None, None, None, NOW)
    statuses = {f["name"]: f["status"] for f in factors}
    assert statuses == {
        "orderbook_imbalance": "missing",
        "order_flow": "missing",
        "open_interest": "missing",
    }
    assert all(f["direction"] == 0 for f in factors)


def test_order_flow_stale_orderbook_is_not_used():
    bars = make_bars(rising_closes(60), NOW - timedelta(seconds=900 * 59))
    stale = {"collected_at": NOW - timedelta(minutes=10), "levels": []}
    factors = evaluate_order_flow_factors(bars, stale, None, None, NOW)
    book = next(f for f in factors if f["name"] == "orderbook_imbalance")
    assert book["status"] == "stale" and book["direction"] == 0


def test_order_flow_buy_dominant_trades():
    bars = make_bars(rising_closes(60), NOW - timedelta(seconds=900 * 59))
    trades = {"trades": 8, "buy_size": 40, "sell_size": 10, "last_trade_at": NOW}
    factors = evaluate_order_flow_factors(bars, None, trades, flat_oi(), NOW)
    flow = next(f for f in factors if f["name"] == "order_flow")
    assert flow["status"] == "buy_dominant" and flow["direction"] == 1


def test_trades_without_sides_are_missing_not_zero():
    bars = make_bars(rising_closes(60), NOW - timedelta(seconds=900 * 59))
    trades = {"trades": 8, "buy_size": 0, "sell_size": 0, "last_trade_at": NOW}
    factors = evaluate_order_flow_factors(bars, None, trades, None, NOW)
    flow = next(f for f in factors if f["name"] == "order_flow")
    assert flow["status"] == "missing" and flow["direction"] == 0


def test_rising_market_yields_long_bias():
    closes = rising_closes(400)
    start = NOW - timedelta(seconds=900 * 399)
    bars15 = make_bars(closes, start)
    bars1h = hourly_bars(closes, start)
    db = FakeDB(
        bars15, bars1h, balanced_book(NOW - timedelta(seconds=10)), balanced_trades(), flat_oi()
    )
    result = build_si_entry_decision(db, "SI@CONT", now=NOW)
    assert result["verdict"]["action"] == "LONG_BIAS"
    assert result["score"]["value"] > 65
    assert result["gates"]["bars_fresh"]["status"] == "ok"
    statuses = {f["status"] for f in result["factors"]}
    assert "missing" not in statuses
    history = result["historical"]
    assert history["bucket"]["samples"] >= 20
    lo, hi = history["bucket"]["up_first_ci95_pct"]
    assert lo <= history["bucket"]["up_first_pct"] <= hi


def test_wide_spread_downgrades_to_wait():
    closes = rising_closes(400)
    start = NOW - timedelta(seconds=900 * 399)
    bars15 = make_bars(closes, start)
    bars1h = hourly_bars(closes, start)
    book = {
        "collected_at": NOW - timedelta(seconds=10),
        "levels": [
            {"price": {"value": "80000"}, "buy_size": {"value": "50"}},
            {"price": {"value": "80100"}, "sell_size": {"value": "50"}},
        ],
    }
    db = FakeDB(bars15, bars1h, book, balanced_trades(), flat_oi())
    result = build_si_entry_decision(db, "SI@CONT", now=NOW)
    assert result["verdict"]["action"] == "WAIT"
    assert any("спред" in c for c in result["verdict"]["cautions"])


def test_stale_bars_force_no_trade():
    closes = rising_closes(400)
    # Series ends three hours before NOW: after completed_bars the freshest
    # closed candle is still older than the gate allows.
    start = NOW - timedelta(seconds=900 * 399 + 3 * 3600)
    bars15 = make_bars(closes, start)
    bars1h = hourly_bars(closes, start)
    db = FakeDB(bars15, bars1h, None, None, None)
    result = build_si_entry_decision(db, "SI@CONT", now=NOW)
    assert result["verdict"]["action"] == "NO_TRADE"
    assert result["gates"]["bars_fresh"]["status"] == "fail"


def test_no_bars_at_all_is_no_trade_with_failed_gate():
    db = FakeDB([], [], None, None, None)
    result = build_si_entry_decision(db, "SI@CONT", now=NOW)
    assert result["verdict"]["action"] == "NO_TRADE"
    assert result["gates"]["bars_available"]["status"] == "fail"


def test_verdicts_are_from_allowed_set():
    closes = rising_closes(400)
    start = NOW - timedelta(seconds=900 * 399)
    db = FakeDB(
        make_bars(closes, start),
        hourly_bars(closes, start),
        balanced_book(NOW - timedelta(seconds=10)),
        balanced_trades(),
        flat_oi(),
    )
    result = build_si_entry_decision(db, "SI@CONT", now=NOW)
    assert result["verdict"]["action"] in VERDICTS


def test_historical_analogs_collapse_to_matching_bucket():
    closes = rising_closes(300)
    closes += [closes[-1] - 25.0 * i for i in range(1, 101)]
    bars = make_bars(closes, NOW - timedelta(seconds=900 * 399))
    bucket = {"trend_15m": "up", "rsi_zone": "overbought", "adx_strong": True}
    result = historical_analogs(bars, bucket, 500.0, 1)
    assert result["bucket"]["samples"] >= 20
    assert result["overall"]["samples"] >= result["bucket"]["samples"]
    assert result["buckets_available"] >= 2
    assert result["current_bucket"] == bucket
    assert result["warnings"] == []


def test_small_sample_bucket_warns():
    closes = rising_closes(240)
    bars = make_bars(closes, NOW - timedelta(seconds=900 * 239))
    bucket = {"trend_15m": "down", "rsi_zone": "oversold", "adx_strong": True}
    result = historical_analogs(bars, bucket, 500.0, 1)
    assert result["bucket"].get("samples", 0) < 20
    assert result["warnings"]


def test_current_bucket_reads_candle_factor_statuses():
    closes = rising_closes(300)
    start = NOW - timedelta(seconds=900 * 299)
    factors, _context = evaluate_candle_factors(
        make_bars(closes, start), hourly_bars(closes, start)
    )
    bucket = current_bucket(factors)
    assert bucket["trend_15m"] == "up"
    assert bucket["adx_strong"] is True
    assert bucket["rsi_zone"] in ("strong", "overbought")
