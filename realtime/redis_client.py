"""Shared async Redis access for the realtime layer.

Both the API instances and the upstream worker use these helpers: the API reads
cached quotes and publishes subscription interest, the worker writes quotes.
"""

import json
import logging
import time
from typing import Optional

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from realtime import config

logger = logging.getLogger("ohlcv-api.realtime")

_client: Optional[aioredis.Redis] = None


def get_client() -> aioredis.Redis:
    """Return a lazily created shared async Redis client."""
    global _client
    if _client is None:
        kwargs: dict = {
            "host": config.REDIS_HOST,
            "port": config.REDIS_PORT,
            "password": config.REDIS_PASSWORD or None,
            "db": config.REDIS_DB,
            "decode_responses": True,
            "socket_connect_timeout": 2,
            "socket_timeout": 2,
            "health_check_interval": 30,
            "retry_on_timeout": False,
            "retry": Retry(NoBackoff(), 0),
        }
        if config.REDIS_TLS:
            kwargs["ssl"] = True
            kwargs["ssl_cert_reqs"] = "required"
            if config.REDIS_SSL_CA_CERT:
                kwargs["ssl_ca_certs"] = config.REDIS_SSL_CA_CERT
        _client = aioredis.Redis(**kwargs)
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def ping() -> bool:
    """True when Redis is reachable, False otherwise (never raises)."""
    try:
        return bool(await get_client().ping())
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis ping failed: %s", exc)
        return False


async def read_quotes(symbols: list[str]) -> dict[str, dict]:
    """Read cached quotes for the given symbols in one round trip.

    Returns only entries whose stored timestamp is within the staleness budget,
    so callers can fall back to REST for the remainder.
    """
    if not symbols:
        return {}
    keys = [s.upper() for s in symbols]
    try:
        raw = await get_client().hmget(config.QUOTE_HASH_KEY, keys)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis read_quotes failed: %s", exc)
        return {}

    now_ms = int(__import__("time").time() * 1000)
    fresh: dict[str, dict] = {}
    for symbol, payload in zip(keys, raw):
        if not payload:
            continue
        try:
            quote = json.loads(payload)
        except (TypeError, ValueError):
            continue
        ts = quote.get("timestamp")
        if not isinstance(ts, (int, float)):
            continue
        if now_ms - int(ts) > config.STALE_AFTER_SECONDS * 1000:
            continue
        fresh[symbol] = quote
    return fresh


async def publish_want(symbols: list[str], ttl: int = 60) -> None:
    """Tell the worker these symbols are wanted for `ttl` seconds."""
    if not symbols:
        return
    message = json.dumps({"op": "want", "symbols": [s.upper() for s in symbols], "ttl": ttl})
    try:
        await get_client().publish(config.CONTROL_CHANNEL, message)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis publish_want failed: %s", exc)


async def publish_release(symbols: list[str]) -> None:
    """Tell the worker these symbols are no longer wanted, so retention starts now."""
    if not symbols:
        return
    message = json.dumps({"op": "release", "symbols": [s.upper() for s in symbols]})
    try:
        await get_client().publish(config.CONTROL_CHANNEL, message)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis publish_release failed: %s", exc)


async def mark_fallback(symbols: list[str], ttl: int) -> None:
    """Record that these symbols have no upstream slot, so REST serves them."""
    if not symbols:
        return
    expires = int(__import__("time").time()) + ttl
    mapping = {s.upper(): str(expires) for s in symbols}
    try:
        await get_client().hset(config.FALLBACK_HASH_KEY, mapping=mapping)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis mark_fallback failed: %s", exc)


async def clear_fallback(symbols: list[str]) -> None:
    """Drop the fallback marker once a symbol has a live upstream subscription."""
    if not symbols:
        return
    try:
        await get_client().hdel(config.FALLBACK_HASH_KEY, *[s.upper() for s in symbols])
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis clear_fallback failed: %s", exc)


async def read_fallback(symbols: list[str]) -> set[str]:
    """Symbols currently marked as fallback (no upstream slot), unexpired."""
    if not symbols:
        return set()
    keys = [s.upper() for s in symbols]
    try:
        raw = await get_client().hmget(config.FALLBACK_HASH_KEY, keys)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis read_fallback failed: %s", exc)
        return set()

    now = int(__import__("time").time())
    marked: set[str] = set()
    for symbol, expires in zip(keys, raw):
        if not expires:
            continue
        try:
            if int(expires) > now:
                marked.add(symbol)
        except (TypeError, ValueError):
            continue
    return marked


async def write_market_health(market: str, fields: dict, ttl: int) -> None:
    """Publish a market's health snapshot; the hash expires if the worker dies."""
    if ttl <= 0:
        return
    data = {k: "" if v is None else str(v) for k, v in fields.items()}
    try:
        client = get_client()
        await client.hset(config.HEALTH_HASH_KEY, market, json.dumps(data))
        await client.expire(config.HEALTH_HASH_KEY, ttl)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis write_market_health failed for %s: %s", market, exc)


async def read_health() -> dict[str, dict]:
    """Return the last health snapshot per configured market."""
    try:
        raw = await get_client().hgetall(config.HEALTH_HASH_KEY)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis read_health failed: %s", exc)
        return {}
    allowed = set(config.EODHD_WS_MARKETS)
    health: dict[str, dict] = {}
    for market, payload in (raw or {}).items():
        name = market.decode() if isinstance(market, bytes) else str(market)
        if allowed and name not in allowed:
            continue
        try:
            health[name] = json.loads(payload)
        except (TypeError, ValueError):
            continue
    return health


async def prune_health_markets(markets) -> int:
    """Remove health snapshots for markets that are no longer configured."""
    try:
        client = get_client()
        raw = await client.hgetall(config.HEALTH_HASH_KEY)
        allowed = set(markets)
        stale = [
            name
            for name in (raw or {})
            if (name.decode() if isinstance(name, bytes) else str(name)) not in allowed
        ]
        if stale:
            await client.hdel(config.HEALTH_HASH_KEY, *stale)
        return len(stale)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis prune_health_markets failed: %s", exc)
        return 0


async def count_fallback() -> int:
    """Number of symbols currently marked for REST fallback."""
    try:
        return int(await get_client().hlen(config.FALLBACK_HASH_KEY))
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis count_fallback failed: %s", exc)
        return 0


def _interest_key(instance_id: str) -> str:
    return f"{config.INTEREST_PREFIX}:{instance_id}"


def _instance_key(instance_id: str) -> str:
    return f"{config.INSTANCE_PREFIX}:{instance_id}"


async def touch_instance(instance_id: str, ttl: int) -> None:
    """Renew this API instance's lease so its interest is considered live."""
    try:
        await get_client().set(_instance_key(instance_id), "1", ex=ttl)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis touch_instance failed for %s: %s", instance_id, exc)


async def write_interest(instance_id: str, symbols: list[str], ttl: int) -> None:
    """Durably record that this instance wants these symbols for `ttl` seconds."""
    if not symbols or ttl <= 0:
        return
    key = _interest_key(instance_id)
    expires = int(time.time()) + ttl
    mapping = {s.upper(): str(expires) for s in symbols}
    try:
        client = get_client()
        await client.hset(key, mapping=mapping)
        await client.expire(key, ttl)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis write_interest failed for %s: %s", instance_id, exc)


async def clear_interest(instance_id: str, symbols: list[str]) -> None:
    """Remove symbols this instance no longer wants; delete the key when empty."""
    key = _interest_key(instance_id)
    try:
        client = get_client()
        if symbols:
            await client.hdel(key, *[s.upper() for s in symbols])
        if await client.hlen(key) == 0:
            await client.delete(key)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis clear_interest failed for %s: %s", instance_id, exc)


async def read_interest() -> list[str]:
    """All live desired symbols across live instances, pruning orphaned keys."""
    try:
        client = get_client()
        now = int(time.time())
        symbols: set[str] = set()
        prefix = f"{config.INTEREST_PREFIX}:"
        async for key in client.scan_iter(match=f"{prefix}*"):
            instance_id = key[len(prefix):]
            if not instance_id:
                continue
            if not await client.exists(_instance_key(instance_id)):
                await client.delete(key)
                continue
            raw = await client.hgetall(key)
            for symbol, expires in (raw or {}).items():
                name = symbol.decode() if isinstance(symbol, bytes) else str(symbol)
                try:
                    if int(expires) > now:
                        symbols.add(name.upper())
                except (TypeError, ValueError):
                    continue
        return sorted(symbols)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis read_interest failed: %s", exc)
        return []


async def prune_quotes(max_symbols: int, retention_seconds: int) -> int:
    """Drop cached quotes older than `retention_seconds`, then cap by age."""
    try:
        client = get_client()
        cutoff_ms = int(time.time() * 1000) - retention_seconds * 1000
        entries: list[tuple[int, str]] = []
        removed = 0
        async for symbol, payload in client.hscan_iter(config.QUOTE_HASH_KEY):
            name = symbol.decode() if isinstance(symbol, bytes) else str(symbol)
            try:
                ts = int(json.loads(payload).get("timestamp"))
            except (TypeError, ValueError, AttributeError):
                ts = 0
            if ts and ts < cutoff_ms:
                await client.hdel(config.QUOTE_HASH_KEY, name)
                removed += 1
            else:
                entries.append((ts, name))
        if max_symbols > 0 and len(entries) > max_symbols:
            entries.sort()
            for _, name in entries[: len(entries) - max_symbols]:
                await client.hdel(config.QUOTE_HASH_KEY, name)
                removed += 1
        return removed
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis prune_quotes failed: %s", exc)
        return 0


async def prune_fallback() -> int:
    """Remove expired fallback markers."""
    try:
        client = get_client()
        now = int(time.time())
        raw = await client.hgetall(config.FALLBACK_HASH_KEY)
        expired: list[str] = []
        for symbol, expires in (raw or {}).items():
            name = symbol.decode() if isinstance(symbol, bytes) else str(symbol)
            try:
                if int(expires) <= now:
                    expired.append(name)
            except (TypeError, ValueError):
                expired.append(name)
        if expired:
            await client.hdel(config.FALLBACK_HASH_KEY, *expired)
        return len(expired)
    except Exception as exc:  # pragma: no cover - network dependent
        logger.warning("Redis prune_fallback failed: %s", exc)
        return 0
