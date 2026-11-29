from app.main import health, state


def test_orderbook_error_keeps_candle_health_ready(monkeypatch):
    symbol = "SiZ6@RTSX"
    monkeypatch.setitem(state, "instruments", {symbol: {"last_error": None}})
    monkeypatch.setitem(
        state,
        "orderbook",
        {
            "enabled": True,
            "instruments": {
                symbol: {"last_error": "Finam transient HTTP 504", "last_snapshot": None},
            },
        },
    )

    response = health()
    assert response["status"] == "ok"
    assert response["orderbook"]["status"] == "degraded"
