# Chart API

The Collector serves the workspace at `/chart` and the HTTP schema at
`/docs` and `/openapi.json`. These routes use the private Collector
boundary. The authenticated public MCP gateway has its own existing routes
and does not route chart traffic.

| Method and path | Request | Result |
| --- | --- | --- |
| `GET /api/chart/instruments` | None | Configured minute instruments, with display name, exchange, type, currency, tick size, precision, session, interval support, data bounds, source, age and current continuous contract where available |
| `GET /api/chart/instruments/{symbol}` | Exact configured symbol | Metadata for one symbol |
| `GET /api/chart/candles` | `symbol`, `interval`, `limit`, optional cursor | Ordered OHLCV bars, `next_before`, `server_time`, session basis |
| `GET /api/chart/candles/latest` | `symbol`, `interval` | Latest observed bucket, if any, in the same response shape |
| `GET /api/chart/market-status` | `symbol` | Collector status, session status, last observation and ingest times, source, age, poll cadence and stale threshold |
| `WS /ws/market-data` | `symbol`, `interval`, optional `since` | Chronological candle snapshots, sequence numbers and heartbeats |

The accepted intervals are `1m` through `45m` at the supported steps
`1m/3m/5m/15m/30m/45m`, `1h/2h/4h`, and `1D/1W/1M`. A daily
bucket uses the trading day, weekly buckets start Monday, and monthly
buckets start on the first trading period's calendar month. Session slots
and trading dates are in Europe/Moscow. Timestamps on the wire use UTC.
`time`, `end_time`, cursors and `server_time` are integer Unix seconds.
The observation and ingest timestamps on candle rows use ISO 8601.

## History and cursor rules

- An initial request uses no cursor and loads the newest `limit` buckets.
  The default is 500 and the permitted range is 1–1,000.
- Pass the returned `next_before` as `before` for the preceding page. This
  boundary is exclusive. A null cursor means the query has no older page.
- Pass an observed bucket's `time` as `since` for inclusive catch-up.
  When the response has a `next_before`, later data exceeded the limit.
  Use history pagination to fill the gap or explicitly open the newest page.
- `around` opens history up to the nearest observed period at or before
  a timestamp and can be used to jump to a date. Only one cursor is
  accepted per request. Examples use `SI%40CONT` in the query.
- Timestamps and known symbols are validated. Unknown/unconfigured instruments
  return 404. Unsupported intervals, cursors and limits return 422.
  Configured instruments with no observations return an empty `bars` array.

OHLCV aggregation uses first open, highest high, lowest low and last
close. Volume is the sum when every observed minute reports volume and
null otherwise. `minute_count` and `minutes_with_volume` report coverage.
`complete` indicates that the bucket's time window has ended.
`trading_date`, `contract` and `contract_count` describe the observed
bucket. The endpoint omits unobserved periods.

## Trading calendar

Session windows are nominal for MOEX equities, derivatives and currency.
The chart includes configured weekday/weekend and holiday rules for
2024–2026 and the derivatives evening-session change on 23 March 2026.
It retains observations outside a known slot and uses a calendar
fallback. Early closes, emergency halts, auctions and availability of a
particular instrument during a weekend may differ from the nominal
calendar. Collector coverage checks against published ISS minutes are
the source for diagnosing gaps. [MOEX trading calendar](https://www.moex.com/ru/tradingcalendar).

## WebSocket recovery

Each JSON candle frame includes `type: "candles"`, `sequence`, and the
history response fields. Sequence numbers are scoped to a connection.
A reader issues a catch-up frame at `sequence: 0` when `since` is set,
then receives recent changes. A quiet connection gets `type: "heartbeat"`
and a server timestamp. A server error uses `type: "error"`. For
backpressure, the connection fanout retains a recent snapshot.
A reconnect uses a candle cursor, with HTTP fallback if the transport
is unavailable. Browser origins are checked against the served Collector
host. Up to 32 simultaneous chart sockets are accepted per server process.

The workspace computes its indicators on observed bars, matching the
existing analytics algorithms for EMA, RSI and ATR. Settings are scoped to
the current browser and use no server write route. Existing Collector and
MCP API shapes remain compatible.
