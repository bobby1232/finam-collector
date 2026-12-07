import json
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import main

PATH = "/api/hsv/candidates"
PARAMS = {
    "symbol": "SI@CONT",
    "side": "LONG",
    "status": "WAIT",
    "as_of": "2026-12-07T18:02:00+03:00",
}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (psycopg.errors.UndefinedTable, "HSV_TABLE_MISSING"),
        (psycopg.errors.UndefinedColumn, "HSV_SCHEMA_INCOMPATIBLE"),
        (psycopg.errors.SyntaxError, "HSV_SQL_ERROR"),
        (psycopg.errors.QueryCanceled, "HSV_DATABASE_TIMEOUT"),
        (psycopg.OperationalError, "HSV_DATABASE_UNAVAILABLE"),
        (RuntimeError, "HSV_INTERNAL_ERROR"),
    ],
)
def test_candidate_endpoint_redacts_exception(monkeypatch, caplog, error, reason):
    sentinel = "untrusted exception text"

    def fail(*args):
        raise error(sentinel)

    monkeypatch.setattr(main, "DATABASE_URL", "fixture")
    monkeypatch.setattr(main.ReplayRepository, "candidates", fail)
    request_id = "a" * 32
    # The fixture date precedes the application's clock in production. Run this
    # test at a stable past boundary in CI as well.
    response = TestClient(main.app).get(
        PATH,
        params={**PARAMS, "as_of": "2024-12-01T10:00:00Z"},
        headers={"X-Request-ID": request_id},
    )
    assert response.status_code == 503
    assert response.headers["X-Request-ID"] == request_id
    assert response.json() == {"detail": {"request_id": request_id, "reason_code": reason}}
    entry = next(json.loads(r.message) for r in caplog.records if '"hsv_candidates"' in r.message)
    assert entry["request_id"] == request_id
    assert entry["error_class"] == error.__name__
    assert entry["sqlstate"] == getattr(error, "sqlstate", None)
    assert sentinel not in caplog.text
    assert sentinel not in response.text


def test_candidate_success_replaces_invalid_request_id(monkeypatch):
    def candidates(self, symbol, side, status, as_of):
        assert symbol == "SI@CONT"
        return {"rows": [], "reason_code": "NO_REPLAY_COVERAGE"}

    monkeypatch.setattr(main, "DATABASE_URL", "fixture")
    monkeypatch.setattr(main.ReplayRepository, "candidates", candidates)
    response = TestClient(main.app).get(
        PATH,
        params={**PARAMS, "as_of": "2024-12-01T10:00:00Z"},
        headers={"X-Request-ID": "untrusted-input"},
    )
    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    assert UUID(request_id).hex == request_id
    assert response.json()["request_id"] == request_id
    assert response.json()["reason_code"] == "NO_REPLAY_COVERAGE"
