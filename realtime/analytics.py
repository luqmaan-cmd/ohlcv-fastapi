"""Subscription analytics backed by Redis.

Mutations run in Lua so the connection, client, instrument and global indexes move
together and duplicate subscriptions cannot inflate counters. Every entry point
swallows Redis errors: analytics must never break the live price pipeline.
"""

import hashlib
import json
import logging
import time
from typing import Any, Optional

from realtime import config, redis_client

logger = logging.getLogger("ohlcv-api.analytics")

CLIENT_SUFFIX = ":subscriptions"

SUBSCRIBE_SCRIPT = """
local clients = KEYS[1]
local conn_subs = KEYS[2]
local client_subs = KEYS[3]
local counts = KEYS[4]
local states = KEYS[5]
local client_id = ARGV[1]
local added = 0
for i = 2, #ARGV do
  local sym = ARGV[i]
  if redis.call('SISMEMBER', conn_subs, sym) == 0 then
    redis.call('SADD', conn_subs, sym)
    redis.call('HINCRBY', client_subs, sym, 1)
    redis.call('SADD', 'ws:instrument:' .. sym .. ':clients', client_id)
    redis.call('HINCRBY', counts, sym, 1)
    redis.call('SADD', clients, client_id)
    if redis.call('HEXISTS', states, sym) == 0 then
      redis.call('HSET', states, sym, 'LIVE')
    end
    added = added + 1
  end
end
return added
"""

UNSUBSCRIBE_SCRIPT = """
local clients = KEYS[1]
local conn_subs = KEYS[2]
local client_subs = KEYS[3]
local counts = KEYS[4]
local client_id = ARGV[1]
local removed = 0
for i = 2, #ARGV do
  local sym = ARGV[i]
  if redis.call('SISMEMBER', conn_subs, sym) == 1 then
    redis.call('SREM', conn_subs, sym)
    local left = redis.call('HINCRBY', client_subs, sym, -1)
    if left <= 0 then
      redis.call('HDEL', client_subs, sym)
      redis.call('SREM', 'ws:instrument:' .. sym .. ':clients', client_id)
    end
    local global = redis.call('HINCRBY', counts, sym, -1)
    if global <= 0 then
      redis.call('HDEL', counts, sym)
    end
    removed = removed + 1
  end
end
return removed
"""


def client_id_for_key(raw_key: str) -> str:
    """Stable, non-reversible client id derived from the presented credential."""
    return hashlib.sha256(raw_key.encode()).hexdigest()[:16]


def _now() -> int:
    return int(time.time())


async def _eval(script: str, keys: list[str], args: list[str]) -> Any:
    try:
        return await redis_client.get_client().eval(script, len(keys), *keys, *args)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("analytics script failed: %s", exc)
        return None


async def register_connection(
    client_id: str, connection_id: str, instance_id: str, label: str
) -> None:
    try:
        client = redis_client.get_client()
        now = _now()
        await client.sadd(config.CONNECTIONS_SET_KEY, connection_id)
        await client.sadd(config.CLIENTS_SET_KEY, client_id)
        await client.sadd(config.client_key(client_id, "connections"), connection_id)
        await client.hset(
            config.connection_key(connection_id, "metadata"),
            mapping={
                "client_id": client_id,
                "instance_id": instance_id,
                "connected_at": str(now),
                "last_activity": str(now),
            },
        )
        await client.hset(
            config.client_key(client_id, "metadata"),
            mapping={"label": label, "last_activity": str(now)},
        )
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("register_connection failed: %s", exc)


async def touch_connection(client_id: str, connection_id: str) -> None:
    try:
        client = redis_client.get_client()
        now = str(_now())
        await client.hset(
            config.connection_key(connection_id, "metadata"), "last_activity", now
        )
        await client.hset(config.client_key(client_id, "metadata"), "last_activity", now)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("touch_connection failed: %s", exc)


async def record_subscribe(client_id: str, connection_id: str, symbols: list[str]) -> int:
    if not symbols:
        return 0
    result = await _eval(
        SUBSCRIBE_SCRIPT,
        [
            config.CLIENTS_SET_KEY,
            config.connection_key(connection_id, "subscriptions"),
            config.client_key(client_id, "subscriptions"),
            config.SUBSCRIBER_COUNTS_KEY,
            config.INSTRUMENT_STATES_KEY,
        ],
        [client_id, *symbols],
    )
    return int(result or 0)


async def record_unsubscribe(
    client_id: str, connection_id: str, symbols: list[str]
) -> int:
    if not symbols:
        return 0
    result = await _eval(
        UNSUBSCRIBE_SCRIPT,
        [
            config.CLIENTS_SET_KEY,
            config.connection_key(connection_id, "subscriptions"),
            config.client_key(client_id, "subscriptions"),
            config.SUBSCRIBER_COUNTS_KEY,
        ],
        [client_id, *symbols],
    )
    return int(result or 0)


async def remove_connection(client_id: str, connection_id: str) -> None:
    try:
        client = redis_client.get_client()
        subs = [
            await _decode(s)
            for s in await client.smembers(
                config.connection_key(connection_id, "subscriptions")
            )
        ]
        if subs:
            await record_unsubscribe(client_id, connection_id, subs)
        await client.delete(config.connection_key(connection_id, "subscriptions"))
        await client.delete(config.connection_key(connection_id, "metadata"))
        await client.srem(config.CONNECTIONS_SET_KEY, connection_id)
        await client.srem(config.client_key(client_id, "connections"), connection_id)
        remaining = await client.scard(config.client_key(client_id, "connections"))
        if remaining == 0:
            await client.srem(config.CLIENTS_SET_KEY, client_id)
            await client.delete(config.client_key(client_id, "subscriptions"))
            await client.delete(config.client_key(client_id, "metadata"))
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("remove_connection failed: %s", exc)


async def touch_connections(mapping: dict[str, list[str]]) -> None:
    """Mark locally held connections active so the reaper spares them."""
    if not mapping:
        return
    try:
        client = redis_client.get_client()
        now = str(_now())
        async with client.pipeline(transaction=False) as pipe:
            for client_id, connection_ids in mapping.items():
                for connection_id in connection_ids:
                    pipe.sadd(config.CONNECTIONS_SET_KEY, connection_id)
                    pipe.hset(
                        config.connection_key(connection_id, "metadata"),
                        "last_activity",
                        now,
                    )
                    if client_id:
                        pipe.sadd(
                            config.client_key(client_id, "connections"), connection_id
                        )
                if client_id:
                    pipe.sadd(config.CLIENTS_SET_KEY, client_id)
                    pipe.hset(
                        config.client_key(client_id, "metadata"), "last_activity", now
                    )
            await pipe.execute()
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("touch_connections failed: %s", exc)


async def reap_stale_connections(max_idle_seconds: int) -> int:
    """Drop connection records with no recent activity, e.g. from dead instances."""
    try:
        client = redis_client.get_client()
        now = _now()
        reaped = 0
        async for raw in client.sscan_iter(config.CONNECTIONS_SET_KEY):
            connection_id = await _decode(raw)
            meta = await _as_dict(
                await client.hgetall(config.connection_key(connection_id, "metadata"))
            )
            try:
                last = int(meta.get("last_activity") or 0)
            except (TypeError, ValueError):
                last = 0
            if last and now - last <= max_idle_seconds:
                continue
            await remove_connection(meta.get("client_id") or "", connection_id)
            reaped += 1
        return reaped
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("reap_stale_connections failed: %s", exc)
        return 0


PURGE_CLIENT_SCRIPT = """
local clients = KEYS[1]
local client_subs = KEYS[2]
local counts = KEYS[3]
local client_id = ARGV[1]
local refs = redis.call('HGETALL', client_subs)
local removed = 0
for i = 1, #refs, 2 do
  local sym = refs[i]
  local n = tonumber(refs[i + 1]) or 0
  redis.call('SREM', 'ws:instrument:' .. sym .. ':clients', client_id)
  local left = redis.call('HINCRBY', counts, sym, -n)
  if left <= 0 then
    redis.call('HDEL', counts, sym)
  end
  removed = removed + n
end
redis.call('DEL', client_subs)
redis.call('SREM', clients, client_id)
return removed
"""


async def reap_orphan_clients() -> int:
    """Purge client records that own no connections, releasing their refcounts."""
    try:
        client = redis_client.get_client()
        purged = 0
        async for raw in client.sscan_iter(config.CLIENTS_SET_KEY):
            client_id = await _decode(raw)
            connections = await client.scard(config.client_key(client_id, "connections"))
            if connections > 0:
                continue
            removed = await _eval(
                PURGE_CLIENT_SCRIPT,
                [
                    config.CLIENTS_SET_KEY,
                    config.client_key(client_id, "subscriptions"),
                    config.SUBSCRIBER_COUNTS_KEY,
                ],
                [client_id],
            )
            await client.delete(config.client_key(client_id, "metadata"))
            purged += int(removed or 0)
        return purged
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("reap_orphan_clients failed: %s", exc)
        return 0


async def set_instrument_state(symbol: str, state: str, removal_at: Optional[int] = None) -> None:
    try:
        client = redis_client.get_client()
        await client.hset(config.INSTRUMENT_STATES_KEY, symbol, state)
        if state in ("RETAINED", "REMOVING") and removal_at is not None:
            await client.zadd(config.PENDING_REMOVAL_KEY, {symbol: removal_at})
        else:
            await client.zrem(config.PENDING_REMOVAL_KEY, symbol)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("set_instrument_state failed: %s", exc)


async def set_fallback_priority(symbol: str, priority: float) -> None:
    try:
        await redis_client.get_client().zadd(config.FALLBACK_PRIORITY_KEY, {symbol: priority})
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("set_fallback_priority failed: %s", exc)


async def refresh_fallback_priority(symbols: list[str]) -> None:
    """Rank fallback instruments by current global reference count."""
    if not symbols:
        return
    try:
        client = redis_client.get_client()
        counts = await _as_dict(await client.hgetall(config.SUBSCRIBER_COUNTS_KEY))
        mapping = {s: float(counts.get(s, 0) or 0) for s in symbols}
        await client.zadd(config.FALLBACK_PRIORITY_KEY, mapping)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("refresh_fallback_priority failed: %s", exc)


async def clear_instrument_state(symbol: str) -> None:
    """Drop an instrument's state once its upstream slot is released."""
    try:
        client = redis_client.get_client()
        await client.hdel(config.INSTRUMENT_STATES_KEY, symbol)
        await client.zrem(config.PENDING_REMOVAL_KEY, symbol)
        await client.zrem(config.FALLBACK_PRIORITY_KEY, symbol)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("clear_instrument_state failed: %s", exc)


async def reconcile_instrument_states(owned: dict) -> int:
    """Align Redis instrument states with the worker's real upstream state.

    `owned` maps symbol -> (state, removal_at). States missing from `owned` are
    stale (e.g. left behind by a worker restart) and are removed, so capacity
    reporting cannot drift from what EODHD is actually charging for.
    """
    try:
        client = redis_client.get_client()
        current = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        stale = [symbol for symbol in current if symbol not in owned]
        for symbol in stale:
            await clear_instrument_state(symbol)
        for symbol, value in owned.items():
            state, removal_at = value if isinstance(value, tuple) else (value, None)
            if current.get(symbol) == state:
                continue
            await set_instrument_state(symbol, state, removal_at=removal_at)
        return len(stale)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("reconcile_instrument_states failed: %s", exc)
        return 0


async def _decode(value: Any) -> Any:
    return value.decode() if isinstance(value, bytes) else value

async def _as_dict(raw: dict) -> dict:
    return {await _decode(k): await _decode(v) for k, v in (raw or {}).items()}


async def overview() -> dict:
    try:
        client = redis_client.get_client()
        clients = int(await client.scard(config.CLIENTS_SET_KEY))
        connections = int(await client.scard(config.CONNECTIONS_SET_KEY))
        instruments = await _as_dict(await client.hgetall(config.SUBSCRIBER_COUNTS_KEY))
        refs = sum(int(v) for v in instruments.values() if str(v).isdigit())
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        by_state: dict[str, int] = {}
        for state in states.values():
            by_state[state] = by_state.get(state, 0) + 1
        limit = config.MAX_UPSTREAM_SUBSCRIPTIONS
        occupied = len(
            [s for s in states.values() if s in ("LIVE", "PENDING", "RETAINED")]
        )
        return {
            "clients": clients,
            "connections": connections,
            "subscription_references": refs,
            "unique_instruments": len(instruments),
            "states": by_state,
            "capacity": {
                "occupied": occupied,
                "available": max(0, limit - occupied),
                "limit": limit,
            },
        }
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("overview failed: %s", exc)
        return {}


async def list_clients() -> list[dict]:
    try:
        client = redis_client.get_client()
        output = []
        async for cid in client.sscan_iter(config.CLIENTS_SET_KEY):
            cid = await _decode(cid)
            meta = await _as_dict(await client.hgetall(config.client_key(cid, "metadata")))
            subs = await _as_dict(await client.hgetall(config.client_key(cid, "subscriptions")))
            output.append({
                "client_id": cid,
                "label": meta.get("label"),
                "connections": int(await client.scard(config.client_key(cid, "connections"))),
                "unique_instruments": len(subs),
                "last_activity": meta.get("last_activity"),
            })
        return sorted(output, key=lambda c: c["client_id"])
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("list_clients failed: %s", exc)
        return []


async def get_client(client_id: str) -> dict:
    try:
        client = redis_client.get_client()
        conns = [await _decode(c) for c in await client.smembers(config.client_key(client_id, "connections"))]
        subs = await _as_dict(await client.hgetall(config.client_key(client_id, "subscriptions")))
        meta = await _as_dict(await client.hgetall(config.client_key(client_id, "metadata")))
        return {
            "client_id": client_id,
            "label": meta.get("label"),
            "connections": conns,
            "subscriptions": subs,
            "unique_instruments": len(subs),
            "last_activity": meta.get("last_activity"),
        }
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("get_client failed: %s", exc)
        return {}


async def list_connections() -> list[dict]:
    try:
        client = redis_client.get_client()
        output = []
        async for conn in client.sscan_iter(config.CONNECTIONS_SET_KEY):
            conn = await _decode(conn)
            meta = await _as_dict(await client.hgetall(config.connection_key(conn, "metadata")))
            output.append({
                "connection_id": conn,
                "client_id": meta.get("client_id"),
                "instance_id": meta.get("instance_id"),
                "connected_at": meta.get("connected_at"),
                "last_activity": meta.get("last_activity"),
                "symbols": int(await client.scard(config.connection_key(conn, "subscriptions"))),
            })
        return sorted(output, key=lambda c: c["connection_id"])
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("list_connections failed: %s", exc)
        return []


async def list_instruments() -> list[dict]:
    try:
        client = redis_client.get_client()
        counts = await _as_dict(await client.hgetall(config.SUBSCRIBER_COUNTS_KEY))
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        output = []
        for symbol, count in counts.items():
            output.append({
                "symbol": symbol,
                "references": int(count),
                "clients": int(await client.scard(config.instrument_key(symbol, "clients"))),
                "state": states.get(symbol, "UNKNOWN"),
            })
        return sorted(output, key=lambda i: (-i["references"], i["symbol"]))
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("list_instruments failed: %s", exc)
        return []


async def get_instrument(symbol: str) -> dict:
    try:
        client = redis_client.get_client()
        counts = await _as_dict(await client.hgetall(config.SUBSCRIBER_COUNTS_KEY))
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        clients = [await _decode(c) for c in await client.smembers(config.instrument_key(symbol, "clients"))]
        score = await client.zscore(config.PENDING_REMOVAL_KEY, symbol)
        return {
            "symbol": symbol,
            "references": int(counts.get(symbol, 0)),
            "clients": clients,
            "unique_clients": len(clients),
            "state": states.get(symbol, "UNKNOWN"),
            "removal_at": int(score) if score is not None else None,
        }
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("get_instrument failed: %s", exc)
        return {}


async def capacity() -> dict:
    try:
        client = redis_client.get_client()
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        limit = config.MAX_UPSTREAM_SUBSCRIPTIONS
        retained = len([s for s in states.values() if s == "RETAINED"])
        occupied = len(
            [s for s in states.values() if s in ("LIVE", "PENDING", "RETAINED")]
        )
        fallback = len([s for s in states.values() if s == "FALLBACK"])
        return {
            "occupied": occupied,
            "available": max(0, limit - occupied),
            "limit": limit,
            "retained": retained,
            "fallback": fallback,
            "utilization": round(occupied / limit, 3) if limit else 0.0,
        }
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("capacity failed: %s", exc)
        return {}


async def fallback_instruments() -> list[dict]:
    try:
        client = redis_client.get_client()
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        counts = await _as_dict(await client.hgetall(config.SUBSCRIBER_COUNTS_KEY))
        priority = await client.zrange(config.FALLBACK_PRIORITY_KEY, 0, -1, withscores=True)
        output = []
        for symbol, score in priority or []:
            symbol = await _decode(symbol)
            if states.get(symbol) == "FALLBACK":
                output.append({
                    "symbol": symbol,
                    "references": int(counts.get(symbol, 0)),
                    "priority": score,
                })
        return output
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("fallback_instruments failed: %s", exc)
        return []


async def pending_removal() -> list[dict]:
    try:
        client = redis_client.get_client()
        states = await _as_dict(await client.hgetall(config.INSTRUMENT_STATES_KEY))
        rows = await client.zrange(config.PENDING_REMOVAL_KEY, 0, -1, withscores=True)
        return [
            {
                "symbol": await _decode(symbol),
                "removal_at": int(score),
                "state": states.get(await _decode(symbol), "UNKNOWN"),
            }
            for symbol, score in rows or []
        ]
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("pending_removal failed: %s", exc)
        return []


async def instances() -> list[dict]:
    try:
        client = redis_client.get_client()
        health = await client.hgetall(config.HEALTH_HASH_KEY)
        output = []
        for market, payload in (health or {}).items():
            market = await _decode(market)
            try:
                info = json.loads(payload)
            except (TypeError, ValueError):
                continue
            output.append({"market": market, **info})
        return output
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("instances failed: %s", exc)
        return []
