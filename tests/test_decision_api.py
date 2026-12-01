from fastapi.testclient import TestClient

import app.main as main_module
from app.config import Instrument


def test_decision_endpoint_rejects_unconfigured_symbol():
    response = TestClient(main_module.app).get("/api/decision/si", params={"symbol": "XYZ@MISX"})
    assert response.status_code == 404


def test_decision_endpoint_returns_engine_payload(monkeypatch):
    calls = {}

    def fake_engine(_db, symbol, target_points, horizon_days):
        calls["args"] = (symbol, target_points, horizon_days)
        return {"symbol": symbol, "verdict": {"action": "WAIT"}}

    monkeypatch.setattr(main_module, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(main_module, "build_si_entry_decision", fake_engine)
    monkeypatch.setattr(
        main_module,
        "INSTRUMENTS",
        [Instrument(symbol="SI@CONT", timeframe="TIME_FRAME_M1")],
    )
    response = TestClient(main_module.app).get("/api/decision/si")
    assert response.status_code == 200
    assert response.json()["verdict"]["action"] == "WAIT"
    assert calls["args"] == ("SI@CONT", 500, 1)


def test_decision_endpoint_validates_ranges(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "INSTRUMENTS",
        [Instrument(symbol="SI@CONT", timeframe="TIME_FRAME_M1")],
    )
    client = TestClient(main_module.app)
    assert client.get("/api/decision/si", params={"target_points": 10}).status_code == 422
    assert client.get("/api/decision/si", params={"horizon_days": 9}).status_code == 422
