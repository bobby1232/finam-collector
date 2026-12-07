"""Opt-in benchmark on a disposable, empty PostgreSQL database."""

import os
from datetime import UTC, datetime, timedelta
from time import perf_counter

from test_hmse_postgres import SYMBOL, seed

from app.db import Database
from app.hmse_research import ResearchRequest, research
from app.hmse_store import Repository


def test_benchmark():
    db = Database(os.environ["HMSE_BENCH_DATABASE_URL"])
    db.init_schema()
    repository = Repository(db)
    repository.migrate()
    now = datetime(2026, 12, 7, 10, 18, tzinfo=UTC)
    rows = seed(db, now.date() - timedelta(days=380), now.date())
    print(f"Seeded {rows} synthetic minutes", flush=True)
    total = 0.0
    elapsed = {}
    for previous, depth in ((0, 30), (30, 90), (90, 180), (180, 365)):
        start = perf_counter()
        for day in range(previous + (0 if previous == 0 else 1), depth + 1):
            repository.materialize(SYMBOL, now.date() - timedelta(days=day), now)
        total += perf_counter() - start
        elapsed[depth] = total
        query = ResearchRequest(lookback_days=depth, as_of=now)
        start = perf_counter()
        result = research(repository, query, now)
        seconds = perf_counter() - start
        matches = result["levels"][0]["matches"]
        observed = result["observations"]
        print(
            f"{depth}d: processed={total:.3f}s research={seconds:.3f}s "
            f"observations={observed} matches={matches}",
            flush=True,
        )
    assert rows > 500 and len(elapsed) == 4
