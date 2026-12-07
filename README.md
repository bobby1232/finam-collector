# Finam Quotes Collector

Railway-ready collector for Finam Trade API bars and order book snapshots in PostgreSQL.

The repository also contains a separate, OAuth-protected, read-only MCP service for ChatGPT.
Deployment and security instructions: [docs/CHATGPT_MCP_SETUP.md](docs/CHATGPT_MCP_SETUP.md).

## Configuration

Required:

```env
FINAM_SECRET=...
DATABASE_URL=${{Postgres.DATABASE_URL}}
```

Instruments are configured in one variable:

```env
INSTRUMENTS=GAZP@MISX:TIME_FRAME_M1,SiZ6@RTSX:TIME_FRAME_M1
POLL_SECONDS=1
FINAM_MAX_REQUESTS_PER_SECOND=3
```

`SiZ6` is the MOEX Si-12.26 USD/RUB futures contract, expiration 2026-12-17.

### CNY/RUB pair

```env
INSTRUMENTS=...,CNYRUB_TOM@CETS:TIME_FRAME_M1,CRH7@RTSX:TIME_FRAME_M1
BACKFILL_FROM_OVERRIDES=CNYRUB_TOM@CETS=2023-12-01
```

- `CNYRUB_TOM@CETS` — the spot CNY/RUB TOM pair on the MOEX currency market (CETS board).
  MOEX publishes its minute candles without volume, so `volume` is stored as `NULL`.
- `CRH7@RTSX` — the quarterly CNY/RUB futures (CNY-3.27). Update the ticker at rollover
  like Si (next: `CRM7`, June 2027). Futures minute candles do carry volume.
- `BACKFILL_FROM_OVERRIDES` is a comma-separated list of `SYMBOL=YYYY-MM-DD` entries that
  override the global `BACKFILL_FROM` for those instruments only. In the example above the
  spot pair backfills three years of history while Si/GAZP checkpoints stay untouched.
  Changing an entry resets only that instrument's checkpoint.
- `MOEX_ONLY_SYMBOLS` defaults to `CNYRUB_TOM@CETS`. Finam Trade API returned 404
  for that symbol. Configured MOEX-only minute instruments use a separate ISS poller
  (`MOEX_POLL_SECONDS=120` by default), including during historical imports. The
  historical checkpoint covers only completed Moscow dates. ISS errors are visible
  in `/health`. Check the candle timestamp independently because ISS can lag.

Supported timeframes:
`TIME_FRAME_M1`, `M5`, `M15`, `M30`, `H1`, `H2`, `H4`, `H8`, `D`, `W`, `MN`, `QR` (with the `TIME_FRAME_` prefix).

Set `ORDERBOOK_SYMBOLS` to enable collection for a comma-separated list of Finam symbols.
Use the actual exchange contract for futures and update the list at rollover.

```env
ORDERBOOK_SYMBOLS=SiZ6@RTSX
ORDERBOOK_POLL_SECONDS=10
ORDERBOOK_RETENTION_DAYS=30
```

Each cycle requests a current snapshot for every listed symbol via the Finam REST API.
The candle and order book workers share `FINAM_MAX_REQUESTS_PER_SECOND`, so a cycle can
take longer than the configured interval. Order book history starts at the first successful poll.

## Storage

Table `candles`:

- `ticker`
- `timeframe`
- `ts`
- `open`
- `high`
- `low`
- `close`
- `volume` — volume returned by Finam for the bar
- `updated_at`

Primary key: `(ticker, timeframe, ts)`. Recent/incomplete candles are refreshed using UPSERT.

Table `orderbook_snapshots` stores `ticker`, `collected_at` (UTC time of receipt), and
`levels` (the full Finam array of bid and ask levels as JSONB, including source timestamps
when present). The primary key is `(ticker, collected_at)`. The worker prunes snapshots
older than `ORDERBOOK_RETENTION_DAYS` at startup and about once an hour while enabled.

```sql
SELECT collected_at, levels
FROM orderbook_snapshots
WHERE ticker = 'SiZ6@RTSX'
ORDER BY collected_at DESC
LIMIT 1;
```

## Endpoints

- `GET /health` — includes a separate `orderbook.status` and the last successful snapshot, level count, and last error per order book symbol. The top-level status tracks candles for MCP readiness.
- `GET /stats` — includes volume completeness counters
- `GET /bars?symbol=SiZ6@RTSX&timeframe=TIME_FRAME_M1&limit=20`
- `GET /api/decision/si?symbol=SI@CONT&target_points=500&horizon_days=1` — entry-decision assessment (see below)

## Entry decision

`/api/decision/si` synthesizes a checkable trade-entry assessment from collector data.
It is descriptive analytics, not an executable signal and not investment advice.

- Works on completed 15m candles with 1h context; the forming candle is excluded.
- Factors: market regime (EMA20/50/200, ADX14), momentum (RSI14, MACD), levels
  (20-session range, session VWAP), optional order flow (book imbalance and spread,
  buy/sell trade ratio, open-interest change). Absent data yields an explicit
  `missing` factor status, never a zero.
- Gates: candle freshness (45 minutes), history depth, session-time cautions
  (MOEX clearing, late session, wide spread).
- Output: per-factor `{status, direction, weight, explanation}`, a weighted 0-100
  score (50 = neutral, ±15 bias threshold), a verdict `LONG_BIAS`/`SHORT_BIAS`/
  `WAIT`/`NO_TRADE` with reasons, risk context (stop distance 1.5×ATR, RR) and
  historical analogs: forward barrier outcomes (+target before −target) for setups
  from the same candle-factor bucket, with Wilson 95% intervals.
- The dashboard renders the same assessment under "Решение по входу".
- Read-only: the engine performs no writes and introduces no new tables.

## Historical Market Similarity Engine

HMSE reconstructs closed market states and subsequent outcomes from PostgreSQL.
It supports exact, similarity and adaptive matching over historical windows,
including 90 and 365 days when data is available. The read-only research API
serves OAuth MCP and the optional HMS section of Premium PNG and PDF reports.

See [methodology, API, benchmark and deployment](docs/HISTORICAL_MARKET_SIMILARITY.md).

## Multi-instrument MCP analytics

The authenticated MCP server discovers symbols configured at `TIME_FRAME_M1` on
the collector. Deploy the collector before the MCP image. The existing Si methods
keep their names, inputs and response fields.

| MCP method | Result |
| --- | --- |
| `get_quote` | Latest observed minute close, source, age, session volume and VWAP, and 15m/1h/4h/trading-day changes |
| `get_candles` | Up to 500 chronological OHLCV rows with observed minute counts and coverage. Set `coverage_date` to compare a closed Moscow date with ISS |
| `get_rsi` | Wilder RSI for a configurable period |
| `get_analysis` | RSI14, EMA20/50/200, ATR14, VWAP, volumes, and the 20-candle low/high |
| `get_market_overview` | Quotes and quality for configured instruments or a selected list |
| `get_correlation` | Pearson correlation of synchronized simple returns. Defaults to `SI@CONT` and `CNYRUB_TOM@CETS` |
| `get_rebound_research` | Fraction of historical declines followed by a rebound, grouped by relative volume |

- Aggregations use observed minute candles, grouped in Moscow time. A closed
  bucket can contain fewer minutes than its duration. Coverage reports timestamp
  gaps, some of which may be exchange breaks or periods without trades. An ISS
  comparison checks for missing published minutes on a specific date.
- Intraday changes require the exact earlier minute. The trading-day change
  uses the previous observed Moscow session close. Session VWAP is computed
  from minute typical prices and published volumes. Incomplete volume coverage
  yields null aggregate volume and VWAP.
- Correlation requires adjacent fully populated buckets in both markets, skips
  date boundaries and known contract changes, and reports the matched sample size.
  Research uses a configurable pre-event ATR decline and RSI threshold, then
  compares event volume with the previous 20 candles. It skips forward gaps and
  overlapping events. An empty volume cohort has null probability.

## Local run

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## Si market history

- `MARKET_DATA_SYMBOLS` selects individual contracts for the Finam market-trades WebSocket
  and open-interest quote snapshots. When unset, it uses configured Si futures, plus
  the live Si contract if `SI@CONT` is enabled. Set it to an empty string to disable both workers.
- `OPEN_INTEREST_POLL_SECONDS=30` is the minimum delay between quote polling cycles.
  Quote snapshots share the existing REST rate limiter. The trades worker reconnects and
  replays the broker's latest batch, deduplicating by contract and trade ID. Long outages
  can leave gaps. `/health` exposes the separate stream and quote status.
- `ORDERBOOK_RETENTION_DAYS` defaults to 30. An existing explicit value still takes
  precedence. Increasing the retention only preserves snapshots that still exist and
  increases disk usage. The polling interval defaults to ten seconds as before.
- Set `SI_CURRENT_CONTRACT` and `SI_ROLLOVER_AT` (an ISO timestamp with a UTC offset) when
  switching the live contract behind `SI@CONT`. Include both actual contracts in
  `MARKET_DATA_SYMBOLS` and `ORDERBOOK_SYMBOLS` while collecting overlap. MOEX backfill
  records the contract selected by daily volume. It resumes automatically after a
  transient failure and runs hourly after success. On existing databases, a separate
  checkpoint refreshes historical Si contract labels from `BACKFILL_FROM`. Previously
  stored Finam prices take precedence, and unlabeled historical Finam rows remain unknown.
  Roll markers use transitions between consecutive labeled candles. Prices are unadjusted.

The internal dashboard displays Si open interest from MOEX daily totals and the
presence of candles on dates with reported Si trading. These endpoints are available
on the collector's existing internal API.

| Endpoint | Data |
| --- | --- |
| `GET /api/market/contracts` | Configured or recorded contracts |
| `GET /api/market/open-interest/daily?symbol=SiZ6@RTSX&start=2026-11-01&end=2026-11-30` | MOEX end-of-day open interest and trade counts, by contract |
| `GET /api/market/coverage/si?start=2026-11-01&end=2026-11-30` | Days with reported Si trades, stored candle counts, and fully missing days |
| `GET /api/market/coverage/si/minutes?day=2026-11-26` | Missing minute timestamps against the published MOEX reference candles |
| `GET /api/market/history/{kind}` | Collected trades, quote OI, or book snapshots by contract |
| `GET /api/candles` | Existing candles and their `rollovers` metadata for `SI@CONT` |

For collector history, use `kind=trades`, `open-interest`, or `orderbook`, with
`symbol`, inclusive `start`, and exclusive `end` (timestamps with offsets, span up
to 31 days). Fetch further pages by passing the fields from the response's `next`
object. MOEX daily and coverage windows operate on Moscow dates. They query the
exchange's published history on demand. A day with some stored candles can still
have intraday gaps. The raw live trade and quote histories start when collection
begins. A missing open-interest field in the trade stream is stored as null.

MOEX uses the Russian National Certification Authority. The collector adds the
official public root to the SSL context for MOEX only and retains hostname and
certificate verification. The bundled certificate was obtained from
[the government portal](https://gu-st.ru/content/Other/doc/russian_trusted_root_ca.cer)
following [MOEX's instructions](https://www.moex.com/n106155?nt=112).
Its SHA-256 fingerprint is
`D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31`.

## Chart Engine

Open [/chart](/chart) from the internal Collector dashboard. The workspace
discovers instruments from Collector configuration, displays eight chart types
over twelve intraday and calendar intervals, and supports session-aware
history, basic indicators, saved settings and image or CSV export. It consumes
observed PostgreSQL candles through the Collector and receives updates at the
source polling cadence.

- [Architecture and data flow](ARCHITECTURE.md)
- [Chart HTTP and WebSocket API](docs/CHART_API.md)
- [EPIC 01 verification, preview, release and rollback](docs/epics/EPIC-01-CHART-ENGINE.md)

### Build and verify

- Run `npm ci --prefix frontend`, `npm --prefix frontend run typecheck`, and
  `npm --prefix frontend run build` for local development. The build outputs
  `app/static/chart/`. Run `app.main:app` via Uvicorn as for the dashboard.
- Run `npm --prefix frontend exec -- playwright install chromium` and
  `npm --prefix frontend test` for Chromium checks. Set `CHART_PYTHON` to
  the project's Python executable if needed. Browser fixtures stay in tests.
- Run `pytest -q tests/test_chart_api.py` with `CHART_TEST_DATABASE_URL` set
  to a disposable PostgreSQL 16 database. The suite creates schema and fixture
  candles.
- The Collector Dockerfile bundles the frontend, TradingView NOTICE and
  applicable licenses. Chart Engine CI tests PostgreSQL aggregation,
  Chromium interactions and packaged routes.

## Telegram signal worker

An independent Telegram worker evaluates administrator-defined rules on
closed Collector candles. It produces a Premium V4 market report as a single
PNG and renders the same snapshot to PDF on request. The private command
`/analysis [symbol]` (also `/recomendation`) previews the report. An
administrator can use `/publish_report [symbol]` to send it to the configured group.

See [worker setup and rule syntax](docs/TELEGRAM_SIGNALS.md) and
[the Premium V4 implementation, configuration and DEMO samples](TELEGRAM_PREMIUM_V4_IMPLEMENTATION.md).
