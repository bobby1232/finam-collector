# EPIC 01 — Chart Engine

## Result

The internal Collector now has a chart workspace at `/chart`. It loads
configured instruments dynamically, plots eight chart types over twelve
intervals, and pages history without spacing out or manufacturing candle
rows. The workspace uses Lightweight Charts 5.3.0 with TradingView
attribution, Apache LICENSE, NOTICE and the fancy-canvas MIT license.
[Lightweight Charts 5.3.0](https://github.com/tradingview/lightweight-charts/releases/tag/v5.3.0).

The board uses an original compact layout. The instrument, interval,
chart type and studies are grouped above the plot. Prices, time, quick
ranges and the feed state have dedicated regions, following the reference's
navigation model. Drawing and watchlist sidebars are outside this epic.
[Supercharts reference](https://www.tradingview.com/support/solutions/43000746464-getting-started-with-supercharts/).

See [architecture](../../ARCHITECTURE.md) and [API contract](../CHART_API.md)
for data flow and route schemas.

## Audit on 2 December 2026

- `main` had a hand-built single-file analysis dashboard. The legacy candle
  route samples larger series. Analytics already had separate unsampled
  aggregation and MCP consumers, so the existing routes remain in place.
- The collector polls Finam and MOEX ISS, stores OHLCV in PostgreSQL and
  distinguishes individual contracts from continuous futures by symbol.
  Source, nullable volume and last ingest time come from the stored minute.
- All nine configured production instruments used minute data. Si continuous
  and equities had history from September 2023. SiZ6 had history from
  December 2024. The CRH7 snapshot contained 4,012 minutes starting
  24 November 2026. CNY/RUB TOM had no rows and reported an upstream
  404. Brent's last stored minute was 10 November 2026. MOEX backfill
  reported certificate verification failure. These were observed before
  any Chart Engine release.
- The existing Coolify Collector was a running Compose Service with
  Collector health `degraded`. The external MCP health returned HTTP 503
  with degraded upstream. Chart/analytics endpoint checks confirmed that
  the production service still ran an earlier Collector release.

## Implementation and verification

| Component | Status | Verification | Limits |
| --- | --- | --- | --- |
| Workspace, price styles and navigation | DONE | Chromium type/interval switching, crosshair, zoom, pagination, keyboard and small-screen layout | Archive navigation opens pages as needed |
| Market storage, API and aggregation | PARTIAL | PostgreSQL tests for OHLCV, timezone, cursor, volume, session boundaries and continuous trading dates | Nominal MOEX calendar covers 2024–2026. Individual trading halts, early closures and uncertain classifications have limited coverage |
| WebSocket and recovery | DONE | PostgreSQL WebSocket smoke and Chromium scenarios for stale data, reconnect, out-of-order events, fallback and multi-page catch-up | Session-level candle updates reflect collector polling cadence |
| Price scales, settings, themes, studies and export | DONE | Indicator parity with Collector EMA, RSI and ATR and Chromium theme, persistence, RSI, PNG and CSV tests | Browser-local settings. PNG clipboard needs browser support and permission |
| Visual regression | DONE | 1920×1080, 1440×900, 768×1024 and 390×844 baselines on macOS and Linux | Baselines use deterministic browser fixtures |
| Performance | PARTIAL | Timed workspace opening and cache, 1k–100k long history and local database stress | Emulated Linux 100k p95 exceeds 100 ms. Native production timing remains unverified |
| Preview | DONE | Local FastAPI, WebSocket and isolated PostgreSQL. Tested fixture dataset and a separate read-only copy of observed candles | The observed preview is a historical snapshot |
| Production | BLOCKED | Read-only health, bounds, quality and Coolify checks | Finam production automation is disabled and the resource lacks an approved deploy profile |

### Benchmarks

Browser samples measured navigation or chart paint through two animation
frames. Tail measurements include JSON decoding and reconciliation with
the in-memory series. The workspace preview with an isolated PostgreSQL
fixture used three fresh Chromium contexts. Median cold opening was
284 ms, median cached interval switching was 14 ms, initial 500-bar
HTTP sample was 85.8 ms. The workspace requirements are 2 s and 300 ms.

| Candle count | Full PostgreSQL cursor traversal, 500/page | macOS arm64 paint / p95 update | Emulated Linux x64 paint / p95 update |
| ---: | ---: | ---: | ---: |
| 1,000 | 0.07 s | 27.4 / 16.9 ms | 619 / 42.2 ms |
| 10,000 | 0.74 s | 33.4 / 17.3 ms | 201 / 93.3 ms |
| 50,000 | 3.56 s | 123.3 / 31.8 ms | 234.8 / 99.1 ms |
| 100,000 | 7.03 s | 186.8 / 59.1 ms | 334.6 / 140.2 ms |

The 100,000-candle Linux emulation sample missed the 100 ms tail target.
A native Ubuntu 26.04 GitHub runner also exceeded the target in its first
benchmark sample (126.7 ms p95), and its font and layout stack differed
from the Linux baseline for two sizes. Chart Engine CI uses the pinned
Chromium Noble container that generated the Linux baseline. The native
Collector host has a different runtime. A local 820,000-minute
synthetic PostgreSQL stress set measured initial 1m 35 ms, 3m 36 ms,
4h 324 ms and 1M 958 ms through FastAPI TestClient. Each full traversal
verified ordering, uniqueness and count.

### Scope and file map

- `app/chart_api.py`, `app/chart_metadata.py`, `app/chart_sessions.py` and
  `app/db.py` contain the read API, market data directory, calendar and SQL
  aggregation. `app/main.py` registers routes and collector state.
- `app/static/index.html` links the workspace from the analytics dashboard.
  `frontend/` contains the view, state, renderer, indicators and licenses.
- `Dockerfile`, `.dockerignore` and `.github/workflows/chart-ci.yml` build and
  verify the distributed image. `tests/test_chart_api.py` exercises the backend.
  `frontend/tests/` contains Chromium checks, fixtures and benchmarks.
- Indicator settings apply immediately. EMA/SMA warm up from observed bars.
  RSI and ATR use the existing Wilder calculations. More history can
  refine the initial seed. The workspace caps the active data series at
  100,000 candles with explicit feedback and access to older dates.
- Observability includes connection, collector health, session and freshness
  indicators and the requested counters/timings in browser diagnostics.
  Timing is local to the browser. The gap counter tracks candidate gaps
  within the same trading date. It does not assert missing exchange data.

## Security and release verification

- Chart reads use bound SQL values and validated symbols, intervals, cursors
  and limits. Browser WebSockets check the origin and use bounded fanout
  and connection counts. The code does not add a credential, public
  routing rule, database migration or write endpoint.
- Compare archived day coverage to the exchange before interpreting holes as
  data loss. Confirm that settings remain within each browser profile.
- Use `ai-dev handoff finam chart-engine` for the precise Git SHA, PR,
  workflow runs and current local preview status. Use Chart Engine CI for
  PostgreSQL, Chromium and the Collector image and MCP CI for existing
  API, dependency and image checks.

### Release and rollback

1. After approval and CI on the exact merge commit, build the existing
   Collector image for `linux/amd64` with that SHA as `VCS_REF`. Record
   the digest and `org.opencontainers.image.revision`. Verify
   `/chart`, the asset URLs, typed candle responses and WebSocket upgrade
   on an isolated network before promoting the image.
2. Use the approved Collector production process and confirm the running
   container's digest and revision. Smoke-test `/health`, `/stats`,
   `/chart`, Si and currency candles, WebSocket upgrade and live update,
   existing analytics and the authenticated MCP methods. Record current
   quality gaps separately from release regressions.
3. For rollback, select the recorded prior Collector image in Coolify,
   then verify the prior digest, `/health`, `/stats`, candle API and MCP
   health. The chart introduces no schema or data changes. Preserve all
   existing Postgres volumes, configuration and OAuth resources.

## Handoff and EPIC 02

Confirm the approved release profile before any production action and
validate the nominal calendar against newly published MOEX schedules.
EPIC 02 can attach line, horizontal level and rectangle tools through
`DrawingManager`. Next add selection, editing and undo/redo, then
versioned storage keyed by instrument. Test UTC/price coordinates across
pan, zoom, sessions, interval changes, theme, PNG export and future chart
synchronization. Drawing tools remain outside EPIC 01.
