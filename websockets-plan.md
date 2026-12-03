WebSocket and Redis architecture
Infrastructure
- We have a maximum of 550 simultaneous upstream instrument subscriptions with EODHD.
- A separate market data service will own and manage the upstream EODHD WebSocket connection.
- Both services will reside within the existing API repository but will be deployed independently.
- The existing Cloud Run API service will maintain one warm instance and autoscale up to 20 instances.
- Each API instance will run a single asynchronous Uvicorn worker.
- Portfolio calculations will remain the responsibility of the existing calculation service.
Redis
- Redis Pub/Sub will distribute live price updates across API instances.
- Redis caching will store the latest available price for each instrument.
- Redis hashes will maintain global and per-instance reference counts.
- Redis sets will track occupied upstream subscription slots.
- Redis sorted sets will manage removal deadlines and fallback promotion priorities.
- Redis Lua scripts will ensure atomic operations and prevent race conditions.
Subscription management
- External consumers will subscribe to instruments through our downstream WebSocket endpoint.
- Each unique instrument will occupy only one upstream subscription slot, regardless of the number of consumers.
- If an instrument is already subscribed upstream, increment its reference count and distribute its existing live feed.
- If an instrument is not subscribed upstream and a slot is available, reserve the slot and subscribe to the instrument through the existing EODHD WebSocket connection.
- If all 550 slots are occupied, use the existing fallback method.
- Reserved subscriptions count towards the 550-slot limit, even before provider confirmation.
- Duplicate subscription requests from the same downstream connection must not increment the reference count.
Unsubscription and retention
- When a consumer unsubscribes or disconnects, decrement the instrument's reference count.
- If the global reference count reaches zero, start a 24-hour removal countdown.
- The upstream subscription remains active throughout the 24-hour retention period.
- If another consumer subscribes within those 24 hours, cancel the countdown.
- If the reference count subsequently returns to zero, restart the full 24-hour countdown.
- A periodic cleanup task will check for expired instruments.
- Revalidate the reference count before initiating upstream removal.
- Only release an occupied slot once the upstream removal is confirmed.
Fallback management
- Instruments exceeding the 550-slot capacity will use the existing fallback method.
- When a slot becomes available, promote an eligible fallback instrument to the live feed.
- Prioritise fallback instruments with the highest global reference count (proposed strategy).
- Continue delivering fallback prices until the live subscription is confirmed and data is available.
- Consumers will not need to reconnect when an instrument switches between fallback and live data.
- Price messages will include the data source and timestamp.
- Prevent delayed fallback responses from overwriting newer live prices.
Live data distribution
- Each incoming price update will update the Redis cache and be published through Redis Pub/Sub.
- Each instrument will have its own Redis Pub/Sub channel.
- Each API instance will maintain one Redis Pub/Sub listener.
- API instances will subscribe only to channels required by their locally connected consumers.
- When an instance's local reference count reaches zero, immediately unsubscribe from the corresponding Redis channel.
- The 24-hour retention policy applies exclusively to upstream EODHD subscriptions, not Redis channels.
- Newly subscribed or reconnecting consumers will receive the latest cached price, if available, followed by live updates.
- Redis Streams are not required because historical price event replay is not a requirement.
Connection management
- Maintain downstream WebSocket connections and local subscriptions in each API instance's memory.
- Use asynchronous sender and receiver tasks for bidirectional communication.
- Use bounded per-connection message queues.
- Coalesce price updates for slow consumers, retaining the latest price per instrument.
- Use WebSocket ping/pong heartbeats to detect disconnected consumers.
- Support explicit subscribe and unsubscribe messages.
- Authenticate connections and authorise instrument access.
- Implement connection, subscription and message rate limits.
Failure recovery
- Each API instance will have a unique instance identifier and a renewable Redis lease.
- Track each instance's contribution to global reference counts.
- If an instance crashes, remove its stale references after its lease expires.
- Ensure cleanup is idempotent to prevent duplicate reference decrements.
- Prevent expired instance registrations from modifying shared state.
- Use exponential backoff and jitter when reconnecting to upstream services.
- Restore desired upstream subscriptions following an EODHD disconnection.
- Reconcile Redis subscription state with actual upstream subscriptions periodically.
- Pause capacity allocation, removal and promotion when Redis state cannot be verified.
- Recover missed Pub/Sub updates using the latest cached prices.
Monitoring and testing
- Monitor occupied, available, retained, pending and fallback subscription counts.
- Monitor upstream and downstream connection health.
- Monitor Redis connectivity, memory usage and Pub/Sub throughput.
- Monitor price freshness, delivery latency and message queue sizes.
- Monitor failed subscriptions, reconnections and stale references.
- Load test concurrent subscriptions, autoscaling, race conditions and failure recovery.
- Verify that the 550-subscription limit cannot be exceeded.

# EODHD WebSocket API

## Base URL

```text
wss://ws.eodhistoricaldata.com/ws/{market}?api_token=YOUR_TOKEN
```

## Supported Markets

- `us` — US trades
- `us-quote` — US quotes
- `us-candles` — US candles
- `us-status` — US market status
- `eu` — European trades
- `eu-quote` — European quotes
- `eu-candles` — European candles
- `crypto` — Cryptocurrency prices
- `forex` — Foreign exchange prices

## Authentication

Authentication is performed using the `api_token` query parameter
when establishing the WebSocket connection.

The first frame received upon successful authentication is:

```json
{"status_code": 200, "message": "Authorized"}
```

## Subscription Management

Send subscription and unsubscription commands after establishing
the WebSocket connection.

### Subscribe

```json
{"action": "subscribe", "symbols": "AAPL,MSFT"}
```

### Unsubscribe

```json
{"action": "unsubscribe", "symbols": "AAPL,MSFT"}
```

Multiple symbols can be included in a single command using
comma-separated values.

## Message Schemas

All streams include:

- `s` — Canonical instrument symbol.
- `t` — Unix epoch timestamp in milliseconds (UTC).

| Stream | Market | Schema |
|---|---|---|
| Trades | `us`, `eu` | `s,p,c[],v,dp,ms,t` |
| Quotes | `us-quote`, `eu-quote` | `s,ap,as,bp,bs,t` |
| Candles | `us-candles`, `eu-candles` | `s,i,t,o,h,l,c,v` |
| Status | `us-status` | `s,h,r,t` |
| Cryptocurrency | `crypto` | `s,p,q,dc,dd,t` (strings) |
| Forex | `forex` | `s,a,b,dc,dd,ppms,t` |

## Symbol Formats

| Asset Class | Symbol Format | Example |
|---|---|---|
| US equities | Ticker | `AAPL` |
| European equities | Ticker.Exchange | `AZN.LSE` |
| Cryptocurrency | Base-Quote | `BTC-USD` |
| Forex | BaseQuote | `EURUSD` |

## Application Subscription Limit

- Maximum of 550 simultaneous upstream instrument subscriptions.
- Multiple downstream consumers can share an upstream subscription.
- Subscribe and unsubscribe dynamically without establishing a new
  WebSocket connection to the same market.
- Use the existing fallback method when capacity is exhausted.
- Retain upstream subscriptions for 24 hours after their global
  reference count reaches zero.

  ## WebSocket Monitoring and Subscription Analytics
1. Global analytics
- Track the total number of unique connected clients.
- Track the total number of active downstream WebSocket connections.
- Track the total number of downstream subscription references.
- Track the total number of unique subscribed instruments.
- Track occupied and available upstream slots against the 550-subscription limit.
- Track instruments by state: LIVE, PENDING, RETAINED, REMOVING and FALLBACK.
- Aggregate analytics across all Cloud Run instances.
2. Client-level analytics
- Assign each authenticated client a unique client_id.
- Assign each WebSocket connection a unique connection_id.
- Allow a single client to maintain multiple WebSocket connections.
- Track the following for each client:
  - Active WebSocket connections.
  - List of subscribed instruments.
  - Total unique subscribed instruments.
  - Subscription reference count per instrument.
  - Current data source for each instrument (live or fallback).
  - Connection establishment time.
  - Last activity timestamp.
  - Cloud Run instances hosting their connections.
- Identify clients using authenticated credentials rather than client-supplied identifiers.
3. Instrument-level analytics
- Track the following for each instrument:
  - Number of unique subscribed clients.
  - Total downstream subscription references.
  - List of subscribed clients.
  - Current upstream subscription state.
  - Current data source (live or fallback).
  - Initial upstream subscription timestamp.
  - Last subscription and unsubscription timestamps.
  - Remaining 24-hour retention period, where applicable.
  - Latest available price timestamp.
  - Price update frequency.
- Allow instruments to be ranked by subscriber count.
- Distinguish between unique subscribed clients and total subscription references.
- Use canonical instrument IDs to avoid ticker collisions across exchanges.
4. Redis state management
- Use Redis as the shared source of current subscription analytics.
- Maintain the following Redis structures:
Redis key	Data type	Purpose
ws:clients	Set	Active unique clients
ws:client:{id}:connections	Set	Client's active connections
ws:client:{id}:subscriptions	Hash	Client's instrument reference counts
ws:client:{id}:metadata	Hash	Client activity metadata
ws:connection:{id}:metadata	Hash	Connection metadata
ws:connection:{id}:subscriptions	Set	Connection's subscribed instruments
ws:instrument:{id}:clients	Set	Unique clients subscribed to an instrument
ws:subscriber_counts	Hash	Global instrument reference counts
ws:instrument_states	Hash	Upstream subscription states
ws:pending_removal	Sorted set	Instrument removal deadlines
ws:fallback:priority	Sorted set	Fallback promotion priorities

- Update analytics indexes atomically alongside subscription state using Redis Lua scripts.
- Ensure duplicate subscription requests do not inflate analytics.
- Remove connection-specific records when a consumer disconnects.
- Remove a client from an instrument's unique subscriber set only when that client's reference count for the instrument reaches zero.
- Integrate analytics cleanup with the existing instance lease and reconciliation mechanisms.
- Ensure cleanup operations are idempotent.
- Avoid expensive Redis key scans within the live price distribution path.
5. Internal monitoring API endpoints
- Implement dedicated REST endpoints for retrieving real-time analytics.
- Protect all monitoring endpoints using administrator-level authentication and authorisation.
- Support pagination, filtering and sorting where applicable.
Endpoint	Responsibility
GET /admin/ws/overview	Global subscription and connection statistics
GET /admin/ws/clients	List all active clients
GET /admin/ws/clients/{id}	Specific client's subscriptions and connections
GET /admin/ws/connections	List active downstream connections
GET /admin/ws/instruments	List subscribed instruments and reference counts
GET /admin/ws/instruments/{id}	Instrument details and subscribed clients
GET /admin/ws/capacity	EODHD subscription capacity breakdown
GET /admin/ws/fallback	Instruments currently using fallback
GET /admin/ws/pending-removal	Instruments awaiting upstream removal
GET /admin/ws/instances	Cloud Run instance health and connection counts

6. Infrastructure and performance monitoring
- Use Google Cloud Monitoring and Cloud Logging for operational monitoring.
- Track the following metrics:
  - Active Cloud Run instances.
  - CPU and memory utilisation.
  - Active WebSocket connections per instance.
  - Redis Pub/Sub throughput and latency.
  - Per-client message queue utilisation.
  - Dropped and coalesced messages.
  - Upstream and downstream reconnection counts.
  - Failed subscription and unsubscription requests.
  - Expired instance leases and stale references.
  - Reconciliation failures.

- Configure alerts for capacity breaches, upstream failures, Redis outages and abnormal resource consumption.
- Avoid high-cardinality monitoring labels such as individual client IDs; expose those through the Redis-backed admin endpoints instead.

7. Separation of concerns
- Market data manager: Upstream capacity, instrument states, retention, fallback and provider health.
- WebSocket gateway: Client identity, connections, subscriptions and downstream delivery.
- Redis: Shared subscription state, analytics indexes, caching and Pub/Sub.
- Admin REST endpoints: Aggregation and retrieval of subscription analytics.
- Cloud Monitoring: Infrastructure health, performance metrics and alerting.
- Cloud Logging: Structured operational events and error diagnostics.

Monitoring and analytics must not introduce significant latency or blocking operations into the live market data distribution pipeline.
8. Acceptance criteria
- If five unique clients are connected and three subscribe to AAPL, the system reports three unique AAPL subscribers.
- If one client subscribes to AAPL through three separate connections, the system reports one unique client and three subscription references.
- Both scenarios consume only one upstream AAPL subscription slot, assuming the same feed type.
- Analytics remain consistent across all 20 potential Cloud Run instances.
- Disconnected clients and failed instances are eventually removed from active analytics.
- Duplicate subscriptions and repeated cleanup operations do not corrupt counters.
- All analytics are accessible through authenticated internal REST endpoints.
- Analytics accurately distinguish between live, retained, pending, removing and fallback instruments.