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

Supported timeframes:
`TIME_FRAME_M1`, `M5`, `M15`, `M30`, `H1`, `H2`, `H4`, `H8`, `D`, `W`, `MN`, `QR` (with the `TIME_FRAME_` prefix).

Set `ORDERBOOK_SYMBOLS` to enable collection for a comma-separated list of Finam symbols.
Use the actual exchange contract for futures and update the list at rollover.

```env
ORDERBOOK_SYMBOLS=SiZ6@RTSX
ORDERBOOK_POLL_SECONDS=10
ORDERBOOK_RETENTION_DAYS=7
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

## Local run

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```
