# Market data quality and retention

Default raw orderbook retention increases from 30 to 365 days. Existing explicit Coolify ORDERBOOK_RETENTION_DAYS overrides remain authoritative; measure free disk and table sizes before changing them. Deleted history cannot be recovered. Trades/OI/candles retain existing policy. No changes to subscriptions or polling.

GET /api/market/quality?symbol=SiZ6@RTSX&days=90 returns actual min/max/count, UTC daily observed minutes and relation size (all symbols). Observed minutes are not verified exchange completeness. No credentials in response. Internal Collector API only; MCP/OAuth unchanged.

FLOW_HISTORY_ENABLED defaults true. Collector calculates six-hour chunks from the last HISTORICAL_LOOKBACK_DAYS days (default 365) on first run and then increments checkpoint. PostgreSQL market_quality.minute_factors retains versioned minute observations indefinitely. Each as-of timestamp uses the last available book before it (120s freshness), trades in prior 15m, OI in prior hour; absent factors NULL and explicit statuses. Only times with previous observed M1 candle materialized. Source timestamps are event times, not ingestion vintages. Late-arriving data/backfill reconciliation, exchange-calendar coverage, dashboard UI, and HSV consumption still require implementation. No automatic claim of full history. Deploy and disk verification by owner.
