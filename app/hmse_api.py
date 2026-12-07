"""Protected HMSE HTTP API with a bounded in-process research queue."""

import asyncio
import hashlib
import json
import logging
from collections import deque
from datetime import UTC, datetime
from time import monotonic
from traceback import extract_tb
from uuid import uuid4

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, ValidationError

from .hmse_features import DAY, MINUTE
from .hmse_research import ResearchRequest, research
from .research_api import authorize

PREFIX = "/api/research/market-similarity"
MAX_BODY = 24 * 1024
MAX_RESULT = 768 * 1024
MAX_JOBS = 24
TTL = 3600
LOG = logging.getLogger(__name__)


class Jobs:
    def __init__(self, repository):
        self.repository = repository
        self.jobs = {}
        self.cache = {}
        self.active = None
        self.rates = {"submit": deque(), "read": deque()}

    def allow(self, category):
        rate = self.rates[category]
        now = monotonic()
        while rate and rate[0] <= now - 60:
            rate.popleft()
        if len(rate) >= (12 if category == "submit" else 90):
            raise HTTPException(429, "HMSE rate limit", headers={"Retry-After": "60"})
        rate.append(now)

    def prune(self):
        expired = [
            key
            for key, job in self.jobs.items()
            if job["status"] != "RUNNING" and monotonic() - job["created"] >= TTL
        ]
        for key in expired:
            item = self.jobs.pop(key)
            if self.cache.get(item["cache_key"]) == key:
                self.cache.pop(item["cache_key"], None)

    def submit(self, params, owner, now):
        self.prune()
        key_data = params.model_dump_json()
        if params.as_of is None:
            now = now.replace(second=0, microsecond=0)
            now -= (now.minute % 5) * MINUTE
            key_data += now.isoformat()
        key = (owner, key_data)
        if key in self.cache:
            return self.cache[key]
        if self.active is not None or len(self.jobs) >= MAX_JOBS:
            raise HTTPException(
                429, "HMSE research capacity reached", headers={"Retry-After": "10"}
            )
        identifier = uuid4().hex
        self.cache[key] = identifier
        self.jobs[identifier] = {
            "status": "RUNNING",
            "created": monotonic(),
            "cache_key": key,
            "owner": owner,
        }
        self.active = asyncio.create_task(self.run(identifier, params, now))
        return identifier

    async def run(self, identifier, params, now):
        job = self.jobs[identifier]
        try:
            result = jsonable_encoder(
                await asyncio.to_thread(research, self.repository(), params, now)
            )
            payload = dict(status="COMPLETE", research_id=identifier, result=result)
            result_size = len(
                json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            )
            if result_size > MAX_RESULT:
                for level in result["levels"]:
                    level["episodes"] = []
                result["episode_preview_omitted"] = "response_size_limit"
                if (
                    len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
                    > MAX_RESULT
                ):
                    raise ValueError("Result too large; request fewer horizons or barriers")
            job.update(status="COMPLETE", result=result)
        except psycopg.errors.UndefinedTable:
            LOG.error(
                "HMSE research failed research_id=%s reason=HMS_STORE_UNINSTALLED sqlstate=42P01",
                identifier,
            )
            job.update(
                status="DATA_UNAVAILABLE",
                reason_code="HMS_STORE_UNINSTALLED",
                detail="Historical market store is not installed",
            )
        except ValueError as exc:
            LOG.warning(
                "HMSE research failed research_id=%s reason=HMS_INVALID_RESEARCH detail=%s",
                identifier,
                exc,
            )
            job.update(status="FAILED", reason_code="HMS_INVALID_RESEARCH", detail=str(exc))
        except Exception as exc:
            state = getattr(exc, "sqlstate", None)
            reason = "HMS_RESEARCH_ERROR"
            if state == "57014":
                reason = "HMS_DATABASE_TIMEOUT"
            elif state in {"42703", "42804", "42883"}:
                reason = "HMS_SCHEMA_INCOMPATIBLE"
            elif isinstance(exc, psycopg.OperationalError):
                reason = "HMS_DATABASE_UNAVAILABLE"
            frames = [(frame.name, frame.lineno) for frame in extract_tb(exc.__traceback__)]
            LOG.error(
                "HMSE research failed research_id=%s reason=%s class=%s sqlstate=%s frames=%s",
                identifier,
                reason,
                type(exc).__name__,
                state,
                frames,
            )
            job.update(
                status="FAILED", reason_code=reason, detail="HMSE data or calculation unavailable"
            )
        finally:
            self.active = None
            if job["status"] != "COMPLETE":
                # Transient failures may be retried without waiting for cache expiry.
                self.cache.pop(job["cache_key"], None)

    def get(self, identifier, owner):
        self.prune()
        job = self.jobs.get(identifier)
        if job is None or job["owner"] != owner:
            raise HTTPException(404, "Research result unavailable")
        return {
            "research_id": identifier,
            **{k: job[k] for k in ("status", "result", "detail", "reason_code") if k in job},
        }


def scope(request):
    # The backend bearer token stays internal. The MCP client supplies a hash of
    # the OAuth identity so cached job identifiers are isolated across users.
    subject = request.headers.get("X-HMSE-Subject", "")
    if subject and (len(subject) != 64 or any(c not in "0123456789abcdef" for c in subject)):
        raise HTTPException(400, "Invalid research subject identifier")
    return subject or hashlib.sha256(b"collector research client").hexdigest()


def router(repository_factory, symbols, runtime):
    api = APIRouter(prefix=PREFIX, tags=["research"], dependencies=[Depends(authorize)])
    jobs = Jobs(repository_factory)
    reads = asyncio.Semaphore(2)

    def symbol_allowed(symbol):
        if symbol not in symbols:
            raise HTTPException(422, "Symbol is not configured for HMSE")
        return symbol

    async def read(method, *args):
        jobs.allow("read")
        if reads.locked():
            raise HTTPException(429, "HMSE read capacity reached", headers={"Retry-After": "5"})

        def query():
            repository = jobs.repository()
            with repository.connection(read_only=True) as conn:
                return getattr(repository, method)(conn, *args)

        async with reads:
            try:
                return await asyncio.to_thread(query)
            except (psycopg.Error, RuntimeError) as exc:
                LOG.warning("HMSE read failed (%s)", type(exc).__name__)
                raise HTTPException(503, "Historical market store unavailable") from None

    @api.post("", status_code=202)
    async def start(request: Request):
        jobs.allow("submit")
        owner = scope(request)
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > MAX_BODY:
                raise HTTPException(413, "HMSE request too large")
        try:
            params = ResearchRequest.model_validate_json(chunks)
        except ValidationError as exc:
            raise HTTPException(
                422, [{"loc": error["loc"], "msg": error["msg"]} for error in exc.errors()]
            ) from None
        symbol_allowed(params.symbol)
        now = datetime.now(UTC)
        if params.as_of and params.as_of > now:
            raise HTTPException(422, "as_of must be in the past")
        identifier = jobs.submit(params, owner, now)
        value = jobs.get(identifier, owner)
        return JSONResponse(status_code=202 if value["status"] == "RUNNING" else 200, content=value)

    @api.get("/results/{research_id}")
    async def result(research_id: str, request: Request):
        jobs.allow("read")
        return jobs.get(research_id, scope(request))

    @api.get("/status")
    async def status(symbol: str = "SI@CONT"):
        value = await read("status", symbol_allowed(symbol))
        return {**value, "worker": dict(runtime), "research_running": jobs.active is not None}

    @api.get("/coverage")
    async def coverage(
        symbol: str = "SI@CONT",
        start: AwareDatetime | None = None,
        end: AwareDatetime | None = None,
    ):
        now = datetime.now(UTC)
        end = end or now.replace(second=0, microsecond=0)
        start = start or end - 90 * DAY
        if start >= end or end > now or end - start > 1096 * DAY:
            raise HTTPException(422, "Use a past, positive coverage interval up to 1096 days")
        return {
            "symbol": symbol,
            "start": start,
            "end": end,
            **await read("coverage", symbol_allowed(symbol), start, end),
        }

    @api.get("/features")
    async def features(symbol: str = "SI@CONT", as_of: AwareDatetime | None = None):
        now = datetime.now(UTC)
        as_of = as_of or now
        if as_of > now:
            raise HTTPException(422, "as_of must be in the past")
        value = await read("feature_at", symbol_allowed(symbol), as_of)
        return {
            "status": "AVAILABLE" if value else "DATA_UNAVAILABLE",
            "symbol": symbol,
            "requested_at": as_of,
            "observation": value,
        }

    return api
