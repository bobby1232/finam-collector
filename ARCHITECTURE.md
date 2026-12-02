# Finam Collector

Collector ingests Finam and MOEX minute candles into PostgreSQL. The
`candles` table uses `(ticker, timeframe, ts)` as its primary key. Source,
contract, nullable volume and last update travel with the original OHLC.
The authenticated MCP service reads the existing Collector API and remains
independent of the chart frontend.

## Chart workspace

```mermaid
flowchart LR
    Providers[Finam and MOEX ISS] --> Collector[Collector pollers]
    Collector --> PG[(PostgreSQL candles)]
    PG --> API[Chart HTTP API and WebSocket]
    PG --> Analytics[Existing analytics API]
    Analytics --> MCP[Authenticated MCP]
    API --> Data[ChartDataProvider and MarketStream]
    Data --> Workspace[ChartWorkspace]
    Workspace --> Engine[ChartEngine]
    Engine --> Price[SeriesManager]
    Engine --> Studies[IndicatorManager]
    Workspace --> Settings[ChartSettingsStore and ChartPersistence]
    Workspace --> Status[ChartStatusBar]
```

- **Server.** `app/chart_api.py` validates requests and returns typed
  candles, metadata and status. `app/chart_sessions.py` supplies nominal MOEX
  calendars. PostgreSQL groups observed minutes by session or trading period
  and uses indexed cursors for history. `app/chart_metadata.py` resolves
  instrument metadata from the configured symbol and MOEX ISS.
- **Transport.** The workspace loads 500 buckets first and reads older pages
  as needed. The provider has a bounded, short-lived page cache and aborts
  superseded requests. The server fans out one reader per symbol/interval in
  each process. The browser reconnects with a cursor and deduplicates messages
  by sequence, candle timestamp and revision. An HTTP poll supplies updates
  during socket failure.
- **Presentation.** `ChartToolbar` and the settings dialog dispatch changes
  through `ChartWorkspace`. `ChartEngine` owns the chart and relays range
  and crosshair changes through `ChartEventBus`. `SeriesManager` renders
  the chosen price style. `IndicatorManager` draws studies with the same
  source candles and synchronized time axis. Heikin Ashi is calculated on
  a presentation copy. The status bar reports connection,
  Collector status, session and data age separately.
- **Persistence.** A versioned browser-local record holds preferences, last
  visible range and study panes. The Collector workspace uses the existing
  private network boundary. The MCP OAuth gateway continues to expose only
  the MCP entry points.
- **Extensions.** `DrawingManager` and `ChartSyncManager` expose attachment
  and cleanup hooks. The engine is disposable, and a workspace owns its
  request and subscription lifecycles.

Build assets in a dedicated Node stage and copy the bundle and attribution
into the Python runtime image. See the [API contract](docs/CHART_API.md) for
limits, units and session coverage.
