# WebSocket Analytics (Admin API)

> Admin-only reference. The customer-facing API is documented in [UAT_API_DOCUMENTATION.md](UAT_API_DOCUMENTATION.md).

## Overview

Ten read-only endpoints expose WebSocket subscription analytics aggregated
across every API instance. They answer: who is connected, what they are
subscribed to, and how much of the upstream subscription budget is in use.

These endpoints are for operators. They are not part of the customer API and
require a separate admin key.

## Authentication

Admin endpoints require a key from the `ADMIN_API_KEYS` set, which is separate
from the customer API keys. Send it as a header or a query parameter:

**Header (preferred — keeps the key out of URLs and logs)**

```bash
curl -H "X-API-Key: YOUR-ADMIN-KEY" \
  "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app/admin/ws/overview"
```

**Query parameter**

```bash
curl "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app/admin/ws/overview?api_key=YOUR-ADMIN-KEY"
```

| Situation | Response |
|---|---|
| Valid admin key | `200` |
| Customer key, missing or unknown key | `401 Invalid or missing admin key` |
| `ADMIN_API_KEYS` not configured on the service | `503 Admin API keys are not configured` |

`YOUR-ADMIN-KEY` is a placeholder — request the real key separately. A customer
API key will not work here, and an admin key is not accepted on the customer
endpoints.

## Base URL

UAT: `https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app`

Production: `https://ohlcv-api-2r464mi4sq-nw.a.run.app`

Both environments expose the same `/admin/ws/*` endpoints; only the base URL and
the admin key differ. Use a separate admin key per environment.

---

## Endpoints

| Method | Endpoint | Returns |
|---|---|---|
| `GET` | `/admin/ws/overview` | Global clients, connections, references, instruments and slot usage |
| `GET` | `/admin/ws/clients` | Active clients, paginated |
| `GET` | `/admin/ws/clients/{client_id}` | One client's connections and per-instrument references |
| `GET` | `/admin/ws/connections` | Active connections; filters `client_id`, `instance_id` |
| `GET` | `/admin/ws/instruments` | Instruments with reference counts; `sort`, `order`, `state` |
| `GET` | `/admin/ws/instruments/{instrument_id}` | One instrument's clients, state and removal deadline |
| `GET` | `/admin/ws/capacity` | Upstream slot usage: occupied, available, retained, fallback |
| `GET` | `/admin/ws/fallback` | Instruments currently served by the REST fallback path |
| `GET` | `/admin/ws/pending-removal` | Retained/removing instruments with deadlines |
| `GET` | `/admin/ws/instances` | Latest worker heartbeat per market |

---

### GET /admin/ws/overview

Single call summarising the whole feed. Best starting point.

```bash
curl -s -H "X-API-Key: YOUR-ADMIN-KEY" \
  "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app/admin/ws/overview"
```

```json
{
  "clients": 1,
  "connections": 3,
  "subscription_references": 5,
  "unique_instruments": 2,
  "states": {"LIVE": 2},
  "capacity": {"occupied": 2, "available": 548, "limit": 550}
}
```

| Field | Meaning |
|---|---|
| `clients` | Distinct API keys with at least one connection |
| `connections` | Open WebSocket connections |
| `subscription_references` | Total subscribe calls across all connections |
| `unique_instruments` | Distinct symbols referenced |
| `states` | Instrument count per upstream state (`LIVE`, `RETAINED`, `FALLBACK`) |
| `capacity.occupied` | Upstream slots in use: `LIVE` + `PENDING` + `RETAINED` |
| `capacity.available` | Slots remaining against the limit |
| `capacity.limit` | Upstream subscription ceiling (`MAX_UPSTREAM_SUBSCRIPTIONS`, default 550) |

---

### GET /admin/ws/clients

Active clients, paginated. One row per distinct API key.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | int | `100` | Rows per page (1–1000) |
| `offset` | int | `0` | Rows to skip |

```json
{
  "data": [
    {
      "client_id": "581d117ec515052e",
      "label": "primary",
      "connections": 2,
      "unique_instruments": 3,
      "last_activity": "1796233656"
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

`client_id` is a stable, non-reversible identifier for the API key — it is not
the key itself. `label` is the label the key was registered under.

---

### GET /admin/ws/clients/{client_id}

One client, with each of its connections and its per-instrument reference
counts.

```json
{
  "client_id": "581d117ec515052e",
  "label": "primary",
  "connections": ["9f2c…", "a41b…"],
  "subscriptions": {"AAPL.US": 2, "EURUSD.FOREX": 1},
  "unique_instruments": 2,
  "last_activity": "1796233656"
}
```

`connections` holds connection ids, one per open socket. `subscriptions` maps
each symbol to the number of that client's connections holding it.

---

### GET /admin/ws/connections

Active connections, one row per socket.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | int | `100` | Rows per page (1–1000) |
| `offset` | int | `0` | Rows to skip |
| `client_id` | string | — | Filter to one client |
| `instance_id` | string | — | Filter to one API instance |

```json
{
  "data": [
    {
      "connection_id": "9f2c8a1b…",
      "client_id": "581d117ec515052e",
      "instance_id": "b7e1…",
      "connected_at": "1796231072",
      "last_activity": "1796233656",
      "symbols": 2
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

`connected_at` and `last_activity` are epoch seconds. `symbols` is how many
symbols that single connection holds.

---

### GET /admin/ws/instruments

Actively subscribed instruments with reference counts and their upstream state.
Only symbols with at least one live subscription are listed. Instruments that
are `RETAINED` (slot held, no subscriber) or `FALLBACK` are not listed here —
read the totals from [`/admin/ws/capacity`](#get-adminwscapacity) and the
affected symbols from
[`/admin/ws/pending-removal`](#get-adminwspending-removal) and
[`/admin/ws/fallback`](#get-adminwsfallback).

| Parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | int | `100` | Rows per page (1–1000) |
| `offset` | int | `0` | Rows to skip |
| `sort` | string | `references` | `references` or `symbol` |
| `order` | string | `desc` | `asc` or `desc` |
| `state` | string | — | Filter by state; since only subscribed symbols are listed, `LIVE` is the meaningful value |

```bash
curl -s -H "X-API-Key: YOUR-ADMIN-KEY" \
  "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app/admin/ws/instruments?sort=references&order=desc"
```

```json
{
  "data": [
    {"symbol": "AAPL.US", "references": 12, "clients": 4, "state": "LIVE"}
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

`references` counts subscribe calls; `clients` counts distinct API keys
holding the instrument. The instrument state values are:

| State | Meaning |
|---|---|
| `LIVE` | Subscribed upstream and streaming |
| `RETAINED` | No active subscriber, but the upstream slot is still held for a grace period |
| `FALLBACK` | No upstream slot available; served from the REST fallback path |

**Downstream demand.** Each row exposes how many downstream consumers want the
symbol, even though upstream holds only one subscription:

| Field | Meaning |
|---|---|
| `references` | Subscribe calls holding the symbol — one per connection |
| `clients` | Distinct `client_id`s holding the symbol |
| `unique_clients` | Same as `clients` on `/instruments/{id}` |

A `client_id` is derived from the API key, not from a person: many end users
sharing one key read as a single client, and one key holding the symbol on two
connections reads as two references but one client. Use `references` for
connection-level demand and `clients` for distinct-key demand.

When a client unsubscribes and no other connection or instance still holds the
symbol, the worker releases it immediately: its state moves `LIVE → RETAINED`
within one reconcile cycle (about 5 seconds) and the 24-hour grace period starts
from that moment.

---

### GET /admin/ws/instruments/{instrument_id}

One instrument's detail. `instrument_id` is the canonical symbol, e.g.
`AAPL.US`.

```json
{
  "symbol": "AAPL.US",
  "references": 12,
  "clients": ["581d117e…", "0c9a…"],
  "unique_clients": 2,
  "state": "LIVE",
  "removal_at": null
}
```

`removal_at` is an epoch second when the instrument is in `RETAINED` state,
otherwise `null`.

---

### GET /admin/ws/capacity

The upstream subscription budget.

```json
{
  "occupied": 16,
  "available": 534,
  "limit": 550,
  "retained": 13,
  "fallback": 0,
  "utilization": 0.029
}
```

| Field | Meaning |
|---|---|
| `occupied` | Slots in use: `LIVE` + `PENDING` + `RETAINED` |
| `available` | Slots remaining (`limit - occupied`) |
| `limit` | Upstream subscription ceiling (`MAX_UPSTREAM_SUBSCRIPTIONS`) |
| `retained` | Subset of `occupied` held with no active subscriber |
| `fallback` | Instruments refused an upstream slot and served from REST |
| `utilization` | `occupied / limit` |

A `RETAINED` instrument still consumes one of the `limit` until its grace
period ends, so `available` does not jump back the moment a client
unsubscribes.

---

### GET /admin/ws/fallback

Instruments currently served from the REST fallback path because no upstream
slot was available, ordered by promotion priority.

```json
{
  "data": [
    {"symbol": "TSLA.US", "references": 7, "priority": 7.0}
  ],
  "count": 1
}
```

When capacity frees up, the highest-priority fallback instrument is promoted to
a live upstream subscription first.

---

### GET /admin/ws/pending-removal

Retained or removing instruments, soonest deadline first.

```json
{
  "data": [
    {"symbol": "MSFT.US", "removal_at": 1796317472, "state": "RETAINED"}
  ],
  "count": 1
}
```

---

### GET /admin/ws/instances

Latest heartbeat per upstream market.

```json
{
  "data": [
    {
      "market": "us",
      "status": "healthy",
      "failures": "0",
      "subscriptions": "12",
      "last_error": "",
      "last_tick_at": "1796233656.1",
      "updated_at": "1796233657.4"
    }
  ],
  "count": 1
}
```

`status` is `healthy`, `connecting`, `degraded` or `failed`. `updated_at` is
when the heartbeat was written, in epoch seconds; a stale `updated_at` means the
worker is not reporting.

---

## Pagination

`clients`, `connections` and `instruments` accept `limit` (1–1000, default
`100`) and `offset` (default `0`) and return:

```json
{"data": [...], "count": 1, "total": 137, "limit": 100, "offset": 0}
```

`fallback`, `pending-removal` and `instances` are not paginated and return
`{data, count}`.

## Notes

- Analytics only populate once a client connects to `/ws/` and sends
  `subscribe`. An idle service and a broken one look the same in these numbers.
- One instrument subscribed through several connections counts once toward
  `unique_instruments` and once toward upstream capacity, but each connection
  adds a reference.
- These endpoints are read-only; there is no way to disconnect a client or drop
  a subscription through the admin API.
