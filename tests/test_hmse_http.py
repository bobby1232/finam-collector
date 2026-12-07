import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import hmse_api

TEST_TOKEN = "public-test-fixture-" + "0" * 24


def test_authenticated_jobs_isolate_oauth_subject_and_bound_concurrency(monkeypatch):
    release = threading.Event()

    def research(repository, params, now):
        assert release.wait(5)
        return {"observations": 501, "symbol": params.symbol}

    monkeypatch.setenv("RESEARCH_API_TOKEN", TEST_TOKEN)
    monkeypatch.setattr(hmse_api, "research", research)
    app = FastAPI()
    app.include_router(hmse_api.router(object, {"SI@CONT"}, {}))
    path = hmse_api.PREFIX
    shared = {"Authorization": f"Bearer {TEST_TOKEN}"}
    first = {**shared, "X-HMSE-Subject": "a" * 64}
    second = {**shared, "X-HMSE-Subject": "b" * 64}
    with TestClient(app) as client:
        try:
            assert client.post(path, json={}).status_code == 401
            assert client.post(path, headers=first, json={"mode": "EXACT"}).status_code == 422
            oversized = "0" * (hmse_api.MAX_BODY + 1)
            assert client.post(path, headers=first, content=oversized).status_code == 413
            queued = client.post(path, headers=first, json={})
            assert queued.status_code == 202
            identifier = queued.json()["research_id"]
            assert client.post(path, headers=first, json={}).json()["research_id"] == identifier
            assert client.get(f"{path}/results/{identifier}", headers=second).status_code == 404
            assert client.post(path, headers=second, json={}).status_code == 429
            release.set()
            for _ in range(100):
                result = client.get(f"{path}/results/{identifier}", headers=first).json()
                if result["status"] != "RUNNING":
                    break
                time.sleep(0.01)
            assert result["status"] == "COMPLETE"
            assert result["result"]["observations"] == 501
        finally:
            release.set()
