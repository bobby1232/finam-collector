"""OAuth-protected MCP tools backed by the collector's existing research credential."""

from __future__ import annotations

import hashlib
from typing import Any, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from .collector import CollectorClient, CollectorError
from .rate_limit import SlidingWindowRateLimiter

PREFIX = "/api/research/market-similarity"


class FeatureInterval(BaseModel):
    min: float | None = None
    max: float | None = None


async def request(
    client: CollectorClient,
    suffix: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token = client.settings.research_api_token.get_secret_value()
    if len(token) < 32:
        raise CollectorError("Research API token is not configured")
    access = get_access_token()
    subject_header = {}
    if access:
        identity = access.subject or access.client_id
        subject_header["X-HMSE-Subject"] = hashlib.sha256(identity.encode()).hexdigest()
    headers = {"Authorization": f"Bearer {token}", **subject_header}
    try:
        response = await client.client.request(
            "POST" if body is not None else "GET",
            PREFIX + suffix,
            params=params,
            json=body,
            headers=headers,
        )
        payload = response.json()
        if response.status_code == 429:
            return {"status": "BUSY", "retry_after_seconds": response.headers.get("Retry-After")}
        if response.status_code in {404, 503}:
            return {"status": "DATA_UNAVAILABLE"}
        if response.status_code == 422 and isinstance(payload, dict):
            return {"status": "INVALID_REQUEST", "detail": payload.get("detail")}
        response.raise_for_status()
        if isinstance(payload, dict):
            return payload
    except (httpx.HTTPError, ValueError) as exc:
        raise CollectorError("Collector market similarity request failed") from exc
    raise CollectorError("Collector returned an invalid market similarity result")


def register(
    server: MCPServer,
    client: CollectorClient,
    limiter: SlidingWindowRateLimiter,
    annotations: ToolAnnotations,
) -> None:
    @server.tool(
        description=(
            "Start historical market-state research over PostgreSQL candles. Defaults to 90 days "
            "and the most recent closed slice by as_of. EXACT requires feature ranges, "
            "ADAPTIVE returns separate widened cohorts, SIMILARITY ranks by weighted distance. "
            "BASIC uses technical factors; ADVANCED adds observed microstructure. Use date-only "
            "Moscow boundaries or timezone-aware ISO timestamps. Horizons use minutes (15m) or "
            "trading days (3d). Poll get_market_similarity_result with the returned research_id. "
            "Similarity scores measure distance. Historical frequencies are descriptive."
        ),
        annotations=annotations,
        structured_output=True,
    )
    async def get_market_similarity(
        symbol: str = "SI@CONT",
        as_of: str | None = None,
        lookback_days: Literal[7, 30, 90, 180, 365, 730, "all"] = 90,
        start_date: str | None = None,
        end_date: str | None = None,
        mode: Literal["EXACT", "SIMILARITY", "ADAPTIVE"] = "SIMILARITY",
        feature_mode: Literal["BASIC", "ADVANCED"] = "BASIC",
        feature_filters: dict[str, FeatureInterval] | None = None,
        feature_weights: dict[str, float] | None = None,
        reference_features: dict[str, float] | None = None,
        observed_price: float | None = None,
        min_similarity: float = 65,
        min_feature_coverage: float = 0.55,
        horizons: list[str] | None = None,
        price_barriers: list[float] | None = None,
        min_sample_size: int = 30,
        top_n: int = 10,
    ) -> dict[str, Any]:
        await limiter.check()
        data = {
            "symbol": symbol,
            "as_of": as_of,
            "lookback_days": lookback_days,
            "start_date": start_date,
            "end_date": end_date,
            "mode": mode,
            "feature_mode": feature_mode,
            "feature_filters": (
                {key: value.model_dump() for key, value in feature_filters.items()}
                if feature_filters
                else None
            ),
            "feature_weights": feature_weights,
            "reference_features": reference_features,
            "observed_price": observed_price,
            "min_similarity": min_similarity,
            "min_feature_coverage": min_feature_coverage,
            "horizons": horizons,
            "price_barriers": price_barriers,
            "min_sample_size": min_sample_size,
            "top_n": top_n,
        }
        return await request(client, "", body={key: v for key, v in data.items() if v is not None})

    @server.tool(
        description="Inspect HMSE feature and outcome versions, coverage bounds and worker health.",
        annotations=annotations,
        structured_output=True,
    )
    async def get_market_similarity_status(symbol: str = "SI@CONT") -> dict[str, Any]:
        await limiter.check()
        return await request(client, "/status", params={"symbol": symbol})

    @server.tool(
        description=(
            "Report observed coverage of candles, order books, trades, open interest, "
            "features and outcomes in a timezone-aware ISO interval."
        ),
        annotations=annotations,
        structured_output=True,
    )
    async def get_market_data_coverage(
        symbol: str = "SI@CONT",
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        await limiter.check()
        data = {"symbol": symbol, "start": start, "end": end}
        return await request(client, "/coverage", params={k: v for k, v in data.items() if v})

    @server.tool(
        description="Return the last materialized closed observation at or before as_of.",
        annotations=annotations,
        structured_output=True,
    )
    async def get_historical_features(
        symbol: str = "SI@CONT", as_of: str | None = None
    ) -> dict[str, Any]:
        await limiter.check()
        return await request(
            client, "/features", params={"symbol": symbol, **({"as_of": as_of} if as_of else {})}
        )

    @server.tool(
        description="Check an HMSE job and retrieve the aggregate result when complete.",
        annotations=annotations,
        structured_output=True,
    )
    async def get_market_similarity_result(research_id: str) -> dict[str, Any]:
        await limiter.check()
        if len(research_id) != 32 or any(c not in "0123456789abcdef" for c in research_id):
            raise ValueError("Invalid research_id")
        return await request(client, f"/results/{research_id}")

    @server.tool(
        description=(
            "Submit aggregate historical research for explicit feature ranges. "
            "Retrieve the result using get_market_similarity_result."
        ),
        annotations=annotations,
        structured_output=True,
    )
    async def get_historical_market_statistics(
        feature_filters: dict[str, FeatureInterval],
        symbol: str = "SI@CONT",
        as_of: str | None = None,
        lookback_days: Literal[7, 30, 90, 180, 365, 730, "all"] = 90,
        horizons: list[str] | None = None,
        feature_mode: Literal["BASIC", "ADVANCED"] = "BASIC",
    ) -> dict[str, Any]:
        await limiter.check()
        return await request(
            client,
            "",
            body={
                "mode": "EXACT",
                "feature_mode": feature_mode,
                "symbol": symbol,
                "lookback_days": lookback_days,
                "feature_filters": {
                    key: value.model_dump() for key, value in feature_filters.items()
                },
                "top_n": 0,
                **({"as_of": as_of} if as_of else {}),
                **({"horizons": horizons} if horizons else {}),
            },
        )
