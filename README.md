# OHLCV Data API

REST API for OHLCV (Open, High, Low, Close, Volume) financial data. Every
non-commodity instrument — equities, ETFs, funds, indices, FX, crypto and
government bonds — is served from one partitioned `ohlcv_unified` table and
addressed as `TICKER.EXCHANGE` (e.g. `AAPL.US`, `BP.LSE`, `BTC-USD.CC`).
Commodities and US Treasury rates have their own endpoints.

## Highlights

- **One addressing scheme** — `TICKER.EXCHANGE` for every asset class in the unified table; the suffix is required and a bare ticker returns `400`
- **Batch queries** — request many instruments in a single call: `tickers=AAPL.US,MSFT.US,BP.LSE`
- **Real-time quotes** — live prices from EODHD via `/ohlcv/latest/` and `/commodity/latest/`, batched upstream in one request
- **Commodities** — stored history, live quotes and a symbol/category reference, addressed without a suffix (`LGOc3`, `GDK`)
- **US Treasury rates** — bill, long-term, real-yield and yield series behind one `/ust/` endpoint
- **Historical depth** — daily bars from 1962 to today, partitioned by year
- **SQL query endpoint** — read-only `SELECT`/`WITH` with guardrails (timeout, row cap, table whitelist)
- **GZip compression** — automatic response compression for payloads over 1KB

## Quick Start

```bash
# Create virtual environment
python3 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Run the API
uvicorn main:app --host 0.0.0.0 --port 8001
```

## Documentation

- **Production API reference**: [docs/PROD_API_DOCUMENTATION.md](docs/PROD_API_DOCUMENTATION.md)
- **UAT API reference**: [docs/UAT_API_DOCUMENTATION.md](docs/UAT_API_DOCUMENTATION.md)
- **Swagger UI** (local): http://localhost:8001/docs
- **ReDoc** (local): http://localhost:8001/redoc

The two API references describe the same surface and differ only in base URL.
Superseded documentation lives in `docs/archive/`.

## Project Structure

```
├── main.py                        # FastAPI application and endpoints
├── models.py                      # SQLAlchemy database models
├── schemas.py                     # Pydantic request/response schemas
├── database.py                    # Database connection configuration
├── requirements.txt               # Python dependencies
├── Dockerfile                     # Container image
├── deploy.sh                      # Deploy to production Cloud Run
├── deploy-uat.sh                  # Deploy to the UAT Cloud Run service
├── cloudbuild.yaml                # Cloud Build configuration
├── docs/
│   ├── PROD_API_DOCUMENTATION.md  # Production API reference
│   ├── UAT_API_DOCUMENTATION.md   # UAT API reference
│   └── archive/                   # Superseded documentation
├── migrations/                    # SQL migrations
└── tests/                         # Test suite
```

## SQL Query Endpoint

Execute read-only SQL SELECT queries directly against the database. Four guardrails protect data integrity:

1. **Read-only** — Only `SELECT` / `WITH` (CTE) statements permitted
2. **Timeout** — Queries cancelled after 30s (configurable via `SQL_TIMEOUT_S`)
3. **Row limit** — Max 5,000 rows returned (configurable via `SQL_MAX_ROWS`)
4. **Allowed tables** — `ohlcv_unified`, `assets`, `tickers`, `ticker_aliases`, `commodities_eod`, and the four `ust_*` rate tables

```bash
curl -X POST "https://ohlcv-api-832081557693.europe-west2.run.app/sql/?api_key=YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query": "SELECT ticker, date, close, volume FROM ohlcv_unified WHERE ticker = '\''AAPL'\'' AND exchange = '\''US'\'' ORDER BY date DESC LIMIT 5"}'
```

```json
{
  "columns": ["ticker", "date", "close", "volume"],
  "rows": [
    {"ticker": "AAPL", "date": "2026-11-23", "close": 349.08, "volume": 56934608},
    {"ticker": "AAPL", "date": "2026-11-20", "close": 342.56, "volume": 79734485}
  ],
  "row_count": 2,
  "truncated": false
}
```

`/sql/` returns driver-native numerics (e.g. `349.08`), unlike the REST endpoints, which serialize prices as strings. See [docs/PROD_API_DOCUMENTATION.md](docs/PROD_API_DOCUMENTATION.md) for the full guardrail rules.

## All Endpoints

Eight paths, nine operations. Anything not listed here has been removed from
the codebase.

### OHLCV

Every non-commodity asset class shares one table and one addressing scheme,
`TICKER.EXCHANGE`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/ohlcv/` | Paginated history; filters `ticker`/`tickers`, `exchange`, `asset_type`, dates, price and volume ranges |
| POST | `/ohlcv/` | Insert one row (`201`) |
| POST | `/ohlcv/bulk/` | Bulk insert |
| GET | `/ohlcv/latest/` | Real-time quotes from EODHD for `tickers`; unknown tickers are listed in `missing` |

### Commodities

Commodities live in their own table and are addressed without a suffix
(`LGOc3`, `NICKEL`, `GDK`).

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/commodity/` | Paginated history; `latest=true` returns the newest stored bar per symbol |
| GET | `/commodity/latest/` | Real-time quotes from EODHD, resolved as `SYMBOL.COMM` |
| GET | `/commodity/symbols/` | Symbols with name and category |

### US Treasury Rates

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/ust/` | All four series in one envelope: `series` (`bill`, `long_term`, `real_yield`, `yield`), `tenor`/`tenors`, `rate_type`/`rate_types`, dates, `latest` |

### SQL

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/sql/` | Execute a read-only `SELECT`/`WITH` query (guardrailed) |

### Realtime

| Method | Endpoint | Description |
|--------|----------|-------------|
| WS | `/ws/` | Stream bid/ask quotes for subscribed symbols |
| GET | `/health` | Public health summary (always HTTP 200) |

### WebSocket feed (`/ws/`)

Authenticate with `?api_key=<key>` or the `x-api-key` header (invalid keys close
with code `1008`). The market is inferred from the symbol suffix, so one
connection can mix asset classes:

| Suffix | Market | Example |
|--------|--------|---------|
| `.US` | `us` | `AAPL.US` |
| other (e.g. `.LSE`) | `eu` | `AZN.LSE` |
| `.CC` | `crypto` | `BTC-USD.CC` |
| `.FOREX` | `forex` | `EURUSD.FOREX` |

```jsonc
// client -> server
{"action": "subscribe", "symbols": ["AAPL.US", "EURUSD.FOREX"]}
{"action": "unsubscribe", "symbols": ["AAPL.US"]}
{"action": "ping"}

// server -> client
{"type": "subscribed", "symbols": ["AAPL.US"], "markets": {"AAPL.US": "us"}}
{"type": "quotes", "data": [{"symbol": "AAPL.US", "market": "us", "bid": 350.95, "ask": 350.95, "close": 350.95, "timestamp": 1796209455901, "source": "ws"}]}
{"type": "pong"}
```

Quotes are coalesced to the latest tick per symbol (slow consumers get the newest
price, not a backlog). `us`, `eu` and `crypto` stream trades, which carry only a
last price, so `bid == ask == close`; `forex` keeps its spread.
Control messages are limited per connection; excess is answered with a
`rate limited` error. Limits are configurable via environment variables.

### Health (`/health`)

Always returns HTTP 200 so liveness is never taken down by the feed worker.
`status` is `ok`, `degraded` (a market is failed or its heartbeat is stale), or
`down` (Redis unreachable or no fresh worker heartbeat). The body also reports
per-market status, subscription utilisation against `MAX_UPSTREAM_SUBSCRIPTIONS`,
and the current REST-fallback count.

### Upstream retry semantics

The worker owns one upstream EODHD connection per market. Reconnects use
exponential backoff with jitter (`1s · 2^(n-1)`, capped at 30s). After
`WS_RECONNECT_MAX_ATTEMPTS` consecutive failures (default 5) that market is marked
`failed`, stops retrying, and requires an operator restart; other markets keep
running. The attempt counter only resets once a connection has stayed healthy for
`WS_HEALTHY_DWELL_SECONDS`, so a flapping link cannot cause a reconnect storm.
Desired subscriptions are stored durably in Redis and reloaded after every
reconnect, so a dropped Pub/Sub message self-heals.

### WebSocket analytics (admin)

`/admin/ws/*` endpoints expose subscription analytics aggregated across every
instance. They use a dedicated `ADMIN_API_KEYS` credential, kept separate from
customer keys; an empty `ADMIN_API_KEYS` makes them fail closed with `503`.

See [docs/ADMIN_API_DOCUMENTATION.md](docs/ADMIN_API_DOCUMENTATION.md) for the
full reference.

Full request and response documentation:
[docs/PROD_API_DOCUMENTATION.md](docs/PROD_API_DOCUMENTATION.md) for production,
[docs/UAT_API_DOCUMENTATION.md](docs/UAT_API_DOCUMENTATION.md) for UAT.

## Deploy to GCP Cloud Run

### Prerequisites
1. GCP CLI installed and authenticated: `gcloud auth login`
2. Docker installed
3. VPC Connector configured (already exists: `bls-connector`)
4. Secrets configured in GCP Secret Manager (see below)

### Deploy
```bash
./deploy.sh
```

### Deploy UAT

`ohlcv-api-uat` is a separate Cloud Run service for validating new endpoints
against the same database before promoting to production.

```bash
./deploy-uat.sh
```

UAT uses the same per-instance sizing as production so results are comparable:
`max-instances 20`, `concurrency 550`, `--timeout 3600` (so long-lived WebSocket
connections survive), `2Gi` memory / `4` CPU, and the same DB
pool (`DB_POOL_SIZE=3`, `DB_MAX_OVERFLOW=2`). It uses the same region, VPC
connector, and secrets, so it reaches the same database. Both services run the
same image; promotion is `./deploy.sh` with the validated image.

UAT runs `--min-instances 1` so a warm instance is always available and
established WebSocket connections are not reclaimed on scale-to-zero.

UAT mounts `api-keys-uat` instead of `api-keys`, so the UAT key is isolated in its
own secret and can be rotated without touching production keys. `API_KEY` is still
shared with production, so a production key also authenticates on UAT.

#### Verify the UAT realtime stack

The worker runs as a Docker container on `ingestor-vm` (not Cloud Run), talking to
Redis over loopback; deploy it with `./deploy-worker.sh`.

```bash
UAT=https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app
ADMIN_KEY=admin-...

# 1. Public health: status ok, redis true, markets healthy
curl -s "$UAT/health" | python3 -m json.tool

# 2. Global analytics
curl -s -H "X-API-Key: $ADMIN_KEY" "$UAT/admin/ws/overview" | python3 -m json.tool

# 3. Capacity vs the 550-slot limit
curl -s -H "X-API-Key: $ADMIN_KEY" "$UAT/admin/ws/capacity" | python3 -m json.tool

# 4. Instruments currently on REST fallback
curl -s -H "X-API-Key: $ADMIN_KEY" "$UAT/admin/ws/fallback" | python3 -m json.tool
```

Analytics only populate once a client connects to `/ws/` and sends `subscribe`.
Check the worker container with:

```bash
gcloud compute ssh ingestor-vm --zone=europe-west2-a \
  --command "docker logs --tail 50 ohlcv-ws-worker"
```

`/ust/` serves US Treasury rates on both services. The eight per-series routes
(`/ust/bill/`, `/ust/yield/`, …) are gone; any other path that is not in
[All Endpoints](#all-endpoints) also no longer exists.

### Secrets (GCP Secret Manager)

The application reads configuration from GCP Secret Manager. The following secrets must exist:

| Secret Name | Description |
|-------------|-------------|
| `db-host` | Database host IP address |
| `db-port` | Database port (e.g., `5432`) |
| `db-user` | Database username |
| `db-name` | Database name |
| `db-password` | Database password |
| `api-key` | Primary API key for authentication |
| `api-keys` | Additional API keys, comma-separated `key[:label]` (optional) |
| `api-keys-uat` | API keys mounted only by `ohlcv-api-uat` (the `uat`-labelled key) |
| `eodhd-api-token` | EODHD API token for real-time OHLCV endpoints |

### Environment Variables (Local Development)

| Variable | Description | Default |
|----------|-------------|---------|
| DB_HOST | Database host | Required |
| DB_PORT | Database port | 5432 |
| DB_USER | Database user | postgres |
| DB_PASSWORD | Database password | Required |
| DB_NAME | Database name | asset_identification_scheme |
| DB_POOL_SIZE | Connection pool size | 10 |
| DB_MAX_OVERFLOW | Max overflow connections | 5 |
| DB_ECHO | SQL echo mode | false |
| API_KEY | Primary API key | Required |
| API_KEYS | Additional API keys, comma-separated `key[:label]` | (none) |
| EODHD_API_TOKEN | EODHD API token for real-time OHLCV endpoints | Required |

#### Realtime / websocket variables

All limits are environment-configurable; see `.env.example` for a copy-pasteable set.

| Variable | Description | Default |
|----------|-------------|---------|
| REDIS_HOST | Redis host for quotes, interest and health | localhost |
| REDIS_PORT | Redis port | 6379 |
| REDIS_PASSWORD | Redis password | (none) |
| EODHD_WS_MARKETS | Upstream markets to connect | us,eu,crypto,forex |
| MAX_UPSTREAM_SUBSCRIPTIONS | Global cap on upstream instrument subscriptions | 550 |
| MAX_SYMBOLS_PER_CONNECTION | Max symbols a single downstream socket may hold | 250 |
| MAX_WS_CONNECTIONS_PER_INSTANCE | Max concurrent downstream sockets per API instance | 500 |
| MAX_CONTROL_MESSAGES_PER_SECOND | Max control messages/sec per connection | 10 |
| WS_RECONNECT_MAX_ATTEMPTS | Upstream failures before a market is marked failed | 5 |
| WS_HEALTHY_DWELL_SECONDS | Healthy time before the retry counter resets | 60 |
| WS_HEARTBEAT_SECONDS | Worker heartbeat cadence | 10 |
| WS_SEND_TIMEOUT_SECONDS | Downstream send timeout before a client is dropped | 10 |
| WS_CACHE_MAX_SYMBOLS | Max cached quotes retained | 2000 |
| WS_RETENTION_SECONDS | Retention window for upstream subscriptions | 86400 |
| WS_STALE_SECONDS | Age after which a cached quote is considered stale | 60 |
| WS_INSTANCE_LEASE_SECONDS | API instance interest lease TTL | 60 |
| WS_REPUBLISH_SECONDS | Durable-interest re-publish interval | 15 |
| WS_CACHE_SWEEP_SECONDS | Cache/fallback prune interval | 60 |
| REDIS_TLS | Use TLS when connecting to Redis | false |
| REDIS_SSL_CA_CERT | Optional CA bundle path for Redis TLS | (system) |
| WORKER_HEALTH_PORT | Worker HTTP health probe port | $PORT, else 8080 |
| WORKER_HEALTH_HOST | Worker health probe bind address | 0.0.0.0 |
