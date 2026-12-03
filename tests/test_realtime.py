import asyncio
import os
import time

import pytest

os.environ.setdefault("API_KEY", "primary-key")
os.environ.setdefault("API_KEYS", "uat-key:uat")

import main
from realtime import config, hub, redis_client, worker


class FakeRedis:
    def __init__(self):
        self.hashes = {}

    async def hset(self, name, key=None, value=None, mapping=None, items=None):
        bucket = self.hashes.setdefault(name, {})
        if mapping:
            bucket.update({k: str(v) for k, v in mapping.items()})
        if key is not None:
            bucket[key] = str(value)
        return 1

    async def hdel(self, name, *keys):
        bucket = self.hashes.get(name, {})
        removed = 0
        for k in keys:
            if k in bucket:
                del bucket[k]
                removed += 1
        return removed

    async def hmget(self, name, keys):
        bucket = self.hashes.get(name, {})
        return [bucket.get(k) for k in keys]

    async def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    async def hlen(self, name):
        return len(self.hashes.get(name, {}))

    async def scard(self, name):
        return len(self.hashes.get(name, {}))

    async def hscan_iter(self, name, match=None):
        for key, value in list(self.hashes.get(name, {}).items()):
            yield key, value

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.hashes:
                del self.hashes[key]
                removed += 1
        return removed

    async def exists(self, key):
        return 1 if key in self.hashes else 0

    async def set(self, key, value, ex=None):
        self.hashes.setdefault(key, {})["__value__"] = str(value)
        return True

    async def expire(self, key, ttl):
        return True


class FakeWs:
    def __init__(self):
        self.sent = []

    async def send(self, frame):
        self.sent.append(frame)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(redis_client, "get_client", lambda: client)
    return client


@pytest.mark.parametrize(
    "symbol,market",
    [
        ("AAPL.US", "us"),
        ("AZN.LSE", "eu"),
        ("GSK.LSE", "eu"),
        ("BTC-USD.CC", "crypto"),
        ("EURUSD.FOREX", "forex"),
    ],
)
def test_market_routing(symbol, market):
    assert config.market_for(symbol) == market


@pytest.mark.parametrize(
    "canonical,upstream",
    [
        ("AAPL.US", "AAPL"),
        ("AZN.LSE", "AZN.LSE"),
        ("BTC-USD.CC", "BTC-USD"),
        ("EURUSD.FOREX", "EURUSD"),
    ],
)
def test_symbol_translation_roundtrip(canonical, upstream):
    assert config.to_upstream_symbol(canonical) == upstream
    assert config.to_canonical_symbol(upstream, config.market_for(canonical)) == canonical


def test_normalise_us_quote_uses_bid_ask_midpoint():
    quote = worker._normalise(
        "AAPL.US", {"ap": 354.39, "bp": 354.2, "as": 200, "bs": 2, "t": 1000}, "us"
    )
    assert quote["bid"] == 354.2
    assert quote["ask"] == 354.39
    assert quote["close"] == pytest.approx((354.2 + 354.39) / 2)
    assert quote["bid_size"] == 2
    assert quote["ask_size"] == 200


def test_normalise_forex_maps_a_b_fields():
    quote = worker._normalise(
        "EURUSD.FOREX", {"a": 1.08697, "b": 1.08695, "t": 1000}, "forex"
    )
    assert quote["ask"] == 1.08697
    assert quote["bid"] == 1.08695
    assert quote["close"] == pytest.approx((1.08697 + 1.08695) / 2)


def test_normalise_crypto_mirrors_bid_ask_to_price():
    quote = worker._normalise("BTC-USD.CC", {"p": "59775.24", "t": 1000}, "crypto")
    assert quote["close"] == 59775.24
    assert quote["bid"] == quote["ask"] == quote["close"]


def test_normalise_rejects_frames_without_timestamp():
    assert worker._normalise("AAPL.US", {"ap": 1.0, "bp": 1.0}, "us") is None


def test_budget_reserve_and_release():
    async def scenario():
        budget = worker.SubscriptionBudget(limit=3)
        assert await budget.reserve(2) == 2
        assert budget.used == 2
        assert await budget.reserve(5) == 1
        assert budget.used == 3
        await budget.release(2)
        assert budget.used == 1

    run(scenario())


def test_fallback_marker_roundtrip(fake_redis):
    async def scenario():
        assert await redis_client.read_fallback(["AAA.US"]) == set()
        await redis_client.mark_fallback(["AAA.US"], ttl=60)
        assert await redis_client.read_fallback(["AAA.US"]) == {"AAA.US"}
        await redis_client.clear_fallback(["AAA.US"])
        assert await redis_client.read_fallback(["AAA.US"]) == set()

    run(scenario())


def test_fallback_marker_expires(fake_redis):
    async def scenario():
        await redis_client.mark_fallback(["OLD.US"], ttl=-5)
        assert await redis_client.read_fallback(["OLD.US"]) == set()

    run(scenario())


def test_reconcile_marks_fallback_when_cap_reached(fake_redis, monkeypatch):
    marked = {}
    states = []

    async def fake_mark(symbols, ttl):
        marked["symbols"] = list(symbols)

    async def fake_clear(symbols):
        marked["cleared"] = list(symbols)

    async def fake_state(sym, state, removal_at=None):
        states.append((sym, state))

    async def fake_refresh(syms):
        pass

    monkeypatch.setattr(worker.redis_client, "mark_fallback", fake_mark)
    monkeypatch.setattr(worker.redis_client, "clear_fallback", fake_clear)
    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", fake_refresh)

    async def scenario():
        conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=1))
        conn._ws = FakeWs()
        conn._wanted = {"AAPL.US": time.time() + 300, "MSFT.US": time.time() + 300}
        await conn._reconcile()
        return conn

    conn = run(scenario())
    assert len(conn._subscribed) == 1
    assert len(marked["symbols"]) == 1
    assert marked["symbols"][0] in {"AAPL.US", "MSFT.US"}
    assert (marked["symbols"][0], "FALLBACK") in states
    assert sum(1 for _, st in states if st == "LIVE") == 1
    assert sum(1 for _, st in states if st == "FALLBACK") == 1


def test_reconcile_clears_fallback_when_slot_granted(fake_redis, monkeypatch):
    cleared = []

    async def fake_mark(symbols, ttl):
        pass

    async def fake_clear(symbols):
        cleared.extend(symbols)

    monkeypatch.setattr(worker.redis_client, "mark_fallback", fake_mark)
    monkeypatch.setattr(worker.redis_client, "clear_fallback", fake_clear)

    async def scenario():
        conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=10))
        conn._ws = FakeWs()
        conn._wanted = {"AAPL.US": time.time() + 300}
        await conn._reconcile()
        return conn

    conn = run(scenario())
    assert conn._subscribed == {"AAPL"}
    assert cleared == ["AAPL.US"]


def _patch_api(monkeypatch, quotes, rest, fallback):
    async def fake_publish(symbols, ttl=60):
        pass

    async def fake_read(symbols):
        return {s: quotes[s] for s in symbols if s in quotes}

    async def fake_read_fallback(symbols):
        return {s for s in symbols if s in fallback}

    async def fake_rest(symbols):
        return {s: rest[s] for s in symbols if s in rest}

    monkeypatch.setattr(main.realtime_cache, "publish_want", fake_publish)
    monkeypatch.setattr(main.realtime_cache, "read_quotes", fake_read)
    monkeypatch.setattr(main.realtime_cache, "read_fallback", fake_read_fallback)
    monkeypatch.setattr(main, "fetch_eodhd_realtime_multi", fake_rest)


def test_fetch_realtime_items_tags_cached_source(monkeypatch):
    quote = {"timestamp": int(time.time() * 1000), "close": 10.0, "source": "ws"}
    _patch_api(monkeypatch, {"AAPL.US": quote}, {}, set())

    items = run(main.fetch_realtime_items([("AAPL", "US")]))
    assert items[0].source == "ws"
    assert items[0].close == 10.0


def test_fetch_realtime_items_tags_rest_source(monkeypatch):
    rest = {"AAPL.US": {"code": "AAPL.US", "close": 11.0, "timestamp": 1000}}
    _patch_api(monkeypatch, {}, rest, set())

    items = run(main.fetch_realtime_items([("AAPL", "US")]))
    assert items[0].source == "rest"
    assert items[0].close == 11.0


def test_fetch_realtime_items_tags_fallback_source(monkeypatch):
    _patch_api(monkeypatch, {}, {}, {"AAPL.US"})

    items = run(main.fetch_realtime_items([("AAPL", "US")]))
    assert items[0].source == "fallback"
    assert items[0].close is None


def test_fetch_realtime_items_cached_wins_over_fallback(monkeypatch):
    quote = {"timestamp": int(time.time() * 1000), "close": 12.5, "source": "ws"}
    _patch_api(monkeypatch, {"AAPL.US": quote}, {}, {"AAPL.US"})

    items = run(main.fetch_realtime_items([("AAPL", "US")]))
    assert items[0].source == "ws"
    assert items[0].close == 12.5


# --------------------------------------------------------------------------
# Config: env overrides, garbage fallback, clamping
# --------------------------------------------------------------------------

def test_config_env_overrides_and_fallbacks(monkeypatch):
    import importlib

    monkeypatch.setenv("MAX_SYMBOLS_PER_CONNECTION", "42")
    monkeypatch.setenv("WS_RECONNECT_MAX_ATTEMPTS", "not-an-int")
    monkeypatch.setenv("MAX_CONTROL_MESSAGES_PER_SECOND", "0")
    try:
        reloaded = importlib.reload(config)
        assert reloaded.MAX_SYMBOLS_PER_CONNECTION == 42
        assert reloaded.WS_RECONNECT_MAX_ATTEMPTS == 5
        assert reloaded.MAX_CONTROL_MESSAGES_PER_SECOND == 1
        assert reloaded.MAX_UPSTREAM_SUBSCRIPTIONS == 550
    finally:
        monkeypatch.undo()
        importlib.reload(config)


# --------------------------------------------------------------------------
# Worker: capped retry, dwell window, budget release, send gating
# --------------------------------------------------------------------------

async def _noop(*args, **kwargs):
    return None


def test_connection_loop_gives_up_after_max_attempts(monkeypatch):
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("upstream down")

    async def nosleep(_):
        return None

    monkeypatch.setattr(worker.websockets, "connect", boom)
    monkeypatch.setattr(worker.asyncio, "sleep", nosleep)
    monkeypatch.setattr(worker.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(worker.config, "WS_RECONNECT_MAX_ATTEMPTS", 4)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    run(conn._connection_loop())

    assert calls["n"] == 4
    assert conn._status == "failed"
    assert conn._failures == 4


def test_short_lived_connection_does_not_reset_attempts(monkeypatch):
    class OkConn:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    async def nosleep(_):
        return None

    async def no_interest():
        return []

    monkeypatch.setattr(worker.websockets, "connect", lambda *a, **k: OkConn())
    monkeypatch.setattr(worker.asyncio, "sleep", nosleep)
    monkeypatch.setattr(worker.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(worker.redis_client, "read_interest", no_interest)
    monkeypatch.setattr(worker.config, "WS_RECONNECT_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(worker.config, "WS_HEALTHY_DWELL_SECONDS", 3600)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))

    async def short_pump(_ws):
        raise RuntimeError("closed immediately")

    monkeypatch.setattr(conn, "_pump", short_pump)
    run(conn._connection_loop())

    assert conn._failures == 3
    assert conn._status == "failed"


def test_reconnect_releases_budget_and_clears_subscriptions(monkeypatch):
    class OkConn:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    async def nosleep(_):
        return None

    async def no_interest():
        return []

    monkeypatch.setattr(worker.websockets, "connect", lambda *a, **k: OkConn())
    monkeypatch.setattr(worker.asyncio, "sleep", nosleep)
    monkeypatch.setattr(worker.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(worker.redis_client, "read_interest", no_interest)
    monkeypatch.setattr(worker.config, "WS_RECONNECT_MAX_ATTEMPTS", 1)

    budget = worker.SubscriptionBudget(limit=10)
    conn = worker.MarketConnection("us", budget)
    conn._subscribed = {"AAPL", "MSFT"}
    run(budget.reserve(2))
    seen = {}

    async def pump(_ws):
        seen["used"] = budget.used
        seen["subs"] = set(conn._subscribed)
        raise RuntimeError("drop")

    monkeypatch.setattr(conn, "_pump", pump)
    run(conn._connection_loop())

    assert seen["used"] == 0
    assert seen["subs"] == set()


def test_send_failure_does_not_commit_subscription(monkeypatch):
    async def failing_send(_ws, _action, _symbols):
        return False

    budget = worker.SubscriptionBudget(limit=10)
    conn = worker.MarketConnection("us", budget)
    conn._ws = FakeWs()
    conn._wanted = {"AAPL.US": time.time() + 300}
    monkeypatch.setattr(conn, "_send", failing_send)

    run(conn._reconcile())

    assert conn._subscribed == set()
    assert budget.used == 0


def test_load_durable_interest_filters_by_market(monkeypatch):
    async def interest():
        return ["AAPL.US", "EURUSD.FOREX", "AZN.LSE"]

    monkeypatch.setattr(worker.redis_client, "read_interest", interest)
    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    run(conn._load_durable_interest())
    assert set(conn._wanted) == {"AAPL.US"}


# --------------------------------------------------------------------------
# Hub: backpressure, caps, rate limiting
# --------------------------------------------------------------------------

class FakeClientWs:
    def __init__(self, hang=False):
        self.sent = []
        self.closed = []
        self.accepted = False
        self.hang = hang

    async def accept(self):
        self.accepted = True

    async def send_json(self, message):
        if self.hang:
            await asyncio.sleep(10)
        self.sent.append(message)

    async def close(self, code=1000, reason=None):
        self.closed.append(code)


def _hub_without_redis(monkeypatch):
    quote_hub = hub.QuoteHub()

    async def noop_async(*args, **kwargs):
        return None

    async def no_start(self):
        return None

    monkeypatch.setattr(quote_hub, "_ensure_started", no_start.__get__(quote_hub))
    monkeypatch.setattr(hub.redis_client, "publish_want", noop_async)
    monkeypatch.setattr(hub.redis_client, "touch_instance", noop_async)
    monkeypatch.setattr(hub.redis_client, "write_interest", noop_async)
    monkeypatch.setattr(hub.redis_client, "clear_interest", noop_async)
    return quote_hub


def test_send_timeout_closes_slow_subscriber(monkeypatch):
    monkeypatch.setattr(hub.config, "WS_SEND_TIMEOUT_SECONDS", 0.05)
    sub = hub.Subscriber(FakeClientWs(hang=True))
    run(sub._send({"type": "x"}))
    assert sub.closed is True


def test_closed_subscriber_stops_sender(monkeypatch):
    sub = hub.Subscriber(FakeClientWs())
    sub.closed = True
    run(asyncio.wait_for(sub.sender(), timeout=2))
    assert sub.closed is True


@pytest.mark.parametrize("limit", [2, 3])
def test_subscribe_enforces_symbol_cap(monkeypatch, limit):
    monkeypatch.setattr(hub.config, "MAX_SYMBOLS_PER_CONNECTION", limit)
    quote_hub = _hub_without_redis(monkeypatch)
    sub = hub.Subscriber(FakeClientWs())
    incoming = ["A.US", "B.US", "C.US", "D.US"][: limit + 1]

    added = run(quote_hub.subscribe(sub, incoming))

    assert len(added) == limit
    assert len(sub.symbols) == limit
    assert any("symbol limit" in m.get("message", "") for m in list(sub.outbox._queue))


def test_connection_cap_rejects_new_socket(monkeypatch):
    monkeypatch.setattr(hub.config, "MAX_WS_CONNECTIONS_PER_INSTANCE", 1)
    quote_hub = hub.QuoteHub()
    quote_hub._connections.add(hub.Subscriber(FakeClientWs()))
    ws = FakeClientWs()

    run(quote_hub.handle(ws))

    assert ws.accepted is True
    assert 1013 in ws.closed
    assert len(quote_hub._connections) == 1


def test_rate_limit_blocks_burst(monkeypatch):
    monkeypatch.setattr(hub.config, "MAX_CONTROL_MESSAGES_PER_SECOND", 1)
    sub = hub.Subscriber(FakeClientWs())
    assert sub.allow_control() is True
    assert sub.allow_control() is False


def test_push_drops_oldest_control_frame(monkeypatch):
    sub = hub.Subscriber(FakeClientWs())
    while not sub.outbox.full():
        sub.push({"type": "filler"})
    sub.push({"type": "newest"})
    assert sub.outbox.qsize() == hub.MAX_OUTBOX
    assert sub.outbox._queue[-1] == {"type": "newest"}


# --------------------------------------------------------------------------
# Health endpoint
# --------------------------------------------------------------------------

def _patch_health(monkeypatch, ping, markets, fallback):
    async def fake_ping():
        return ping

    async def fake_health():
        return markets

    async def fake_count():
        return fallback

    monkeypatch.setattr(main.realtime_cache, "ping", fake_ping)
    monkeypatch.setattr(main.realtime_cache, "read_health", fake_health)
    monkeypatch.setattr(main.realtime_cache, "count_fallback", fake_count)


def test_health_ok(monkeypatch):
    now = time.time()
    _patch_health(
        monkeypatch,
        True,
        {
            "us": {"status": "healthy", "updated_at": now, "subscriptions": 3},
            "crypto": {"status": "healthy", "updated_at": now, "subscriptions": 1},
        },
        0,
    )
    body = run(main.health())
    assert body["status"] == "ok"
    assert body["redis"] is True
    assert body["subscriptions"]["used"] == 4
    assert body["subscriptions"]["limit"] == config.MAX_UPSTREAM_SUBSCRIPTIONS


def test_health_degraded_when_market_failed(monkeypatch):
    now = time.time()
    _patch_health(
        monkeypatch,
        True,
        {
            "us": {"status": "failed", "updated_at": now, "subscriptions": 0},
            "crypto": {"status": "healthy", "updated_at": now, "subscriptions": 1},
        },
        2,
    )
    body = run(main.health())
    assert body["status"] == "degraded"
    assert body["fallback"] == 2


def test_health_down_when_redis_unreachable(monkeypatch):
    _patch_health(monkeypatch, False, {}, 0)
    body = run(main.health())
    assert body["status"] == "down"
    assert body["redis"] is False


def test_health_route_returns_200(monkeypatch):
    from fastapi.testclient import TestClient

    now = time.time()
    _patch_health(
        monkeypatch, True, {"us": {"status": "healthy", "updated_at": now}}, 0
    )
    client = TestClient(main.app)
    assert client.get("/health").status_code == 200


# --------------------------------------------------------------------------
# Cache janitor
# --------------------------------------------------------------------------

def test_prune_quotes_removes_stale_and_caps(fake_redis):
    import json as _json

    stale_ms = int((time.time() - 7200) * 1000)
    fresh_ms = int(time.time() * 1000)
    fake_redis.hashes[config.QUOTE_HASH_KEY] = {
        "OLD.US": _json.dumps({"timestamp": stale_ms}),
        "AAA.US": _json.dumps({"timestamp": fresh_ms - 2000}),
        "BBB.US": _json.dumps({"timestamp": fresh_ms}),
    }

    async def scenario():
        removed = await redis_client.prune_quotes(max_symbols=1, retention_seconds=3600)
        remaining = dict(fake_redis.hashes[config.QUOTE_HASH_KEY])
        return removed, remaining

    removed, remaining = run(scenario())
    assert "OLD.US" not in remaining
    assert len(remaining) == 1
    assert "BBB.US" in remaining
    assert removed == 2


def test_prune_fallback_removes_expired(fake_redis):
    now = int(time.time())
    fake_redis.hashes[config.FALLBACK_HASH_KEY] = {
        "OLD.US": str(now - 100),
        "NEW.US": str(now + 100),
    }

    async def scenario():
        return await redis_client.prune_fallback()

    removed = run(scenario())
    assert removed == 1
    assert "OLD.US" not in fake_redis.hashes[config.FALLBACK_HASH_KEY]
    assert "NEW.US" in fake_redis.hashes[config.FALLBACK_HASH_KEY]


# --------------------------------------------------------------------------
# Subscription analytics
# --------------------------------------------------------------------------

def test_client_id_is_stable_and_opaque():
    from realtime import analytics

    a = analytics.client_id_for_key("secret-key-1")
    b = analytics.client_id_for_key("secret-key-1")
    c = analytics.client_id_for_key("secret-key-2")
    assert a == b and a != c
    assert "secret-key-1" not in a
    assert len(a) == 16


def test_hub_records_subscribe_and_dedupes(monkeypatch):
    calls = {"sub": [], "unsub": []}

    async def rec(cid, conn, syms):
        calls["sub"].append((cid, list(syms)))
        return len(syms)

    async def unrec(cid, conn, syms):
        calls["unsub"].append((cid, list(syms)))
        return len(syms)

    monkeypatch.setattr(hub.analytics, "record_subscribe", rec)
    monkeypatch.setattr(hub.analytics, "record_unsubscribe", unrec)

    quote_hub = _hub_without_redis(monkeypatch)
    sub = hub.Subscriber(FakeClientWs(), client_id="cid1", label="primary")

    added = run(quote_hub.subscribe(sub, ["AAPL.US"]))
    assert added == ["AAPL.US"]
    assert calls["sub"] == [("cid1", ["AAPL.US"])]

    assert run(quote_hub.subscribe(sub, ["AAPL.US"])) == []
    assert len(calls["sub"]) == 1

    removed = run(quote_hub.unsubscribe(sub, ["AAPL.US"]))
    assert removed == ["AAPL.US"]
    assert calls["unsub"] == [("cid1", ["AAPL.US"])]


def test_reconcile_emits_live_and_fallback_states(monkeypatch):
    events = []

    async def set_state(sym, state, removal_at=None):
        events.append((sym, state))

    async def clear_state(sym):
        events.append((sym, "CLEARED"))

    async def refresh(syms):
        pass

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(worker.analytics, "set_instrument_state", set_state)
    monkeypatch.setattr(worker.analytics, "clear_instrument_state", clear_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", refresh)
    monkeypatch.setattr(worker.redis_client, "clear_fallback", noop)
    monkeypatch.setattr(worker.redis_client, "mark_fallback", noop)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=1))
    conn._ws = FakeWs()
    conn._wanted = {"AAPL.US": time.time() + 300, "MSFT.US": time.time() + 300}
    run(conn._reconcile())

    states = {state for _, state in events}
    assert "LIVE" in states
    assert "FALLBACK" in states


def test_reconcile_marks_retained_and_removing(monkeypatch):
    events = []

    async def set_state(sym, state, removal_at=None):
        events.append((sym, state))

    async def clear_state(sym):
        events.append((sym, "CLEARED"))

    async def refresh(syms):
        pass

    monkeypatch.setattr(worker.analytics, "set_instrument_state", set_state)
    monkeypatch.setattr(worker.analytics, "clear_instrument_state", clear_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", refresh)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    conn._ws = FakeWs()
    conn._wanted = {"AAPL.US": time.time() - 1}
    conn._subscribed = {"AAPL"}
    run(conn._reconcile())

    assert ("AAPL.US", "RETAINED") in events


def test_reconcile_marks_removing_when_retention_expires(monkeypatch):
    events = []

    async def set_state(sym, state, removal_at=None):
        events.append((sym, state))

    async def clear_state(sym):
        events.append((sym, "CLEARED"))

    async def refresh(syms):
        pass

    monkeypatch.setattr(worker.analytics, "set_instrument_state", set_state)
    monkeypatch.setattr(worker.analytics, "clear_instrument_state", clear_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", refresh)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    conn._ws = FakeWs()
    conn._wanted = {}
    conn._retained = {"AAPL.US": time.time() - 1}
    conn._subscribed = {"AAPL"}
    run(conn._reconcile())

    assert ("AAPL.US", "REMOVING") in events
    assert ("AAPL.US", "CLEARED") in events


# --------------------------------------------------------------------------
# Admin auth and endpoints
# --------------------------------------------------------------------------

def test_admin_requires_configured_keys(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "_ADMIN_KEY_SET", ())
    client = TestClient(main.app)
    assert client.get("/admin/ws/overview").status_code == 503


def test_admin_rejects_customer_key(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "_ADMIN_KEY_SET", (("admin", "admin-secret"),))
    client = TestClient(main.app)
    assert client.get("/admin/ws/overview", headers={"X-API-Key": "primary-key"}).status_code == 401


def test_admin_accepts_admin_key(monkeypatch):
    from fastapi.testclient import TestClient

    async def fake_overview():
        return {"clients": 1}

    monkeypatch.setattr(main, "_ADMIN_KEY_SET", (("admin", "admin-secret"),))
    monkeypatch.setattr(main.realtime_analytics, "overview", fake_overview)

    client = TestClient(main.app)
    resp = client.get("/admin/ws/overview", headers={"X-API-Key": "admin-secret"})
    assert resp.status_code == 200
    assert resp.json() == {"clients": 1}


def test_admin_endpoints_route_and_shape(monkeypatch):
    from fastapi.testclient import TestClient

    async def ret_list(*args, **kwargs):
        return [{"symbol": "AAPL.US", "references": 2}]

    async def ret_dict(*args, **kwargs):
        return {"symbol": "AAPL.US", "references": 2}

    monkeypatch.setattr(main, "_ADMIN_KEY_SET", (("admin", "admin-secret"),))
    monkeypatch.setattr(main.realtime_analytics, "overview", ret_dict)
    monkeypatch.setattr(main.realtime_analytics, "list_clients", ret_list)
    monkeypatch.setattr(main.realtime_analytics, "get_client", ret_dict)
    monkeypatch.setattr(main.realtime_analytics, "list_connections", ret_list)
    monkeypatch.setattr(main.realtime_analytics, "list_instruments", ret_list)
    monkeypatch.setattr(main.realtime_analytics, "get_instrument", ret_dict)
    monkeypatch.setattr(main.realtime_analytics, "capacity", ret_dict)
    monkeypatch.setattr(main.realtime_analytics, "fallback_instruments", ret_list)
    monkeypatch.setattr(main.realtime_analytics, "pending_removal", ret_list)
    monkeypatch.setattr(main.realtime_analytics, "instances", ret_list)

    client = TestClient(main.app)
    headers = {"X-API-Key": "admin-secret"}
    cases = [
        ("/admin/ws/overview", 200),
        ("/admin/ws/clients", 200),
        ("/admin/ws/clients/cid1", 200),
        ("/admin/ws/connections", 200),
        ("/admin/ws/instruments", 200),
        ("/admin/ws/instruments/AAPL.US", 200),
        ("/admin/ws/capacity", 200),
        ("/admin/ws/fallback", 200),
        ("/admin/ws/pending-removal", 200),
        ("/admin/ws/instances", 200),
    ]
    for path, expected in cases:
        assert client.get(path, headers=headers).status_code == expected, path


def test_admin_instruments_supports_sort_and_filter(monkeypatch):
    from fastapi.testclient import TestClient

    rows = [
        {"symbol": "BBB.US", "references": 1, "state": "LIVE"},
        {"symbol": "AAA.US", "references": 5, "state": "FALLBACK"},
    ]

    async def fake_list():
        return list(rows)

    monkeypatch.setattr(main, "_ADMIN_KEY_SET", (("admin", "admin-secret"),))
    monkeypatch.setattr(main.realtime_analytics, "list_instruments", fake_list)

    client = TestClient(main.app)
    headers = {"X-API-Key": "admin-secret"}

    body = client.get("/admin/ws/instruments?sort=references&order=desc", headers=headers).json()
    assert [r["symbol"] for r in body["data"]] == ["AAA.US", "BBB.US"]

    body = client.get("/admin/ws/instruments?state=fallback", headers=headers).json()
    assert [r["symbol"] for r in body["data"]] == ["AAA.US"]


# --------------------------------------------------------------------------
# Worker health listener and Redis TLS
# --------------------------------------------------------------------------

async def _read_health(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: worker\r\n\r\n")
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    return raw


def test_worker_health_snapshot_shape():
    w = worker.UpstreamWorker()
    snap = w.health_snapshot()
    assert snap["status"] in ("ok", "degraded")
    assert set(snap["markets"]) == set(config.EODHD_WS_MARKETS)
    for info in snap["markets"].values():
        assert {"status", "subscriptions", "failures"} <= set(info)


def test_worker_health_server_returns_200():
    async def scenario():
        w = worker.UpstreamWorker()
        server = await worker.start_health_server(0, w)
        port = server.sockets[0].getsockname()[1]
        try:
            return await _read_health(port)
        finally:
            server.close()

    raw = run(scenario())
    assert raw.startswith(b"HTTP/1.1 200 OK")
    body = raw.split(b"\r\n\r\n", 1)[1]
    assert b"markets" in body


def test_health_snapshot_reports_healthy_market():
    w = worker.UpstreamWorker()
    w._connections[0]._status = "healthy"
    assert w.health_snapshot()["status"] == "ok"


def test_redis_tls_config_from_env(monkeypatch):
    import importlib

    monkeypatch.setenv("REDIS_TLS", "true")
    monkeypatch.setenv("REDIS_SSL_CA_CERT", "/etc/ssl/ca.pem")
    try:
        reloaded = importlib.reload(config)
        assert reloaded.REDIS_TLS is True
        assert reloaded.REDIS_SSL_CA_CERT == "/etc/ssl/ca.pem"
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_worker_health_port_defaults_to_platform_port(monkeypatch):
    import importlib

    monkeypatch.delenv("WORKER_HEALTH_PORT", raising=False)
    monkeypatch.setenv("PORT", "9090")
    try:
        reloaded = importlib.reload(config)
        assert reloaded.WORKER_HEALTH_PORT == 9090
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_redis_client_uses_ssl_when_enabled(monkeypatch):
    captured = {}

    def fake_redis(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(config, "REDIS_TLS", True)
    monkeypatch.setattr(config, "REDIS_SSL_CA_CERT", "/tmp/ca.pem")
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(redis_client.aioredis, "Redis", fake_redis)

    redis_client.get_client()
    monkeypatch.setattr(redis_client, "_client", None)

    assert captured["ssl"] is True
    assert captured["ssl_cert_reqs"] == "required"
    assert captured["ssl_ca_certs"] == "/tmp/ca.pem"


def test_redis_client_omits_ssl_by_default(monkeypatch):
    captured = {}

    def fake_redis(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(config, "REDIS_TLS", False)
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(redis_client.aioredis, "Redis", fake_redis)

    redis_client.get_client()
    monkeypatch.setattr(redis_client, "_client", None)

    assert "ssl" not in captured


def test_receive_only_client_is_not_closed_by_idle_timeout():
    sub = hub.Subscriber(FakeClientWs())
    sub.last_recv_at = time.monotonic() - (hub.IDLE_TIMEOUT_S + 60)
    sub.last_sent_at = time.monotonic()

    async def scenario():
        try:
            await asyncio.wait_for(sub.sender(), timeout=0.6)
            return "closed"
        except asyncio.TimeoutError:
            return "still open"

    assert run(scenario()) == "still open"
    assert sub.closed is False


class _IdlePubSub:
    """PubSub whose listen() ends immediately, like redis-py with no channels."""

    def __init__(self):
        self.listen_calls = 0

    async def listen(self):
        self.listen_calls += 1
        if False:
            yield None

    async def subscribe(self, *channels):
        return None

    async def unsubscribe(self, *channels):
        return None

    async def aclose(self):
        return None


def test_listen_does_not_busy_loop_without_channels():
    quote_hub = hub.QuoteHub()
    pubsub = _IdlePubSub()
    quote_hub._pubsub = pubsub

    async def scenario():
        task = asyncio.create_task(quote_hub._listen())
        await asyncio.sleep(0.6)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    run(scenario())
    assert pubsub.listen_calls == 0


def test_retained_symbol_returns_to_live_when_resubscribed(monkeypatch):
    events = []

    async def set_state(sym, state, removal_at=None):
        events.append((sym, state))

    async def clear_state(sym):
        pass

    async def refresh(syms):
        pass

    monkeypatch.setattr(worker.analytics, "set_instrument_state", set_state)
    monkeypatch.setattr(worker.analytics, "clear_instrument_state", clear_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", refresh)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    conn._ws = FakeWs()
    conn._subscribed = {"AAPL"}
    conn._wanted = {"AAPL.US": time.time() + 300}

    run(conn._reconcile())
    assert ("AAPL.US", "LIVE") in events

    events.clear()
    run(conn._reconcile())
    assert events == []


class _ReapRedis:
    def __init__(self, connections, metadata):
        self.connections = list(connections)
        self.hashes = metadata
        self.deleted = []
        self.sremoved = []

    async def sscan_iter(self, name, match=None):
        for conn in self.connections:
            yield conn

    async def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    async def smembers(self, name):
        return set()

    async def delete(self, *keys):
        self.deleted.extend(keys)
        return len(keys)

    async def srem(self, name, *members):
        self.sremoved.extend(members)
        return 1

    async def scard(self, name):
        return 0


def test_reap_stale_connections_removes_idle_only(monkeypatch):
    from realtime import analytics

    now = int(time.time())
    client = _ReapRedis(
        connections=["fresh-conn", "dead-conn", "never-seen"],
        metadata={
            analytics.config.connection_key("fresh-conn", "metadata"): {
                "client_id": "c1",
                "last_activity": str(now - 5),
            },
            analytics.config.connection_key("dead-conn", "metadata"): {
                "client_id": "c2",
                "last_activity": str(now - 4000),
            },
        },
    )
    monkeypatch.setattr(analytics.redis_client, "get_client", lambda: client)

    reaped = run(analytics.reap_stale_connections(max_idle_seconds=300))

    assert reaped == 2
    assert "dead-conn" in client.sremoved
    assert "never-seen" in client.sremoved
    assert "fresh-conn" not in client.sremoved


def test_touch_connections_marks_activity(monkeypatch):
    from realtime import analytics

    written = {}

    added = {}

    class FakePipe:
        def __init__(self):
            self.ops = []
            self.sadds = []

        def hset(self, name, key=None, value=None, mapping=None):
            self.ops.append((name, key, value))

        def sadd(self, name, *values):
            self.sadds.append((name, values))

        async def execute(self):
            for name, key, value in self.ops:
                written.setdefault(name, {})[key] = value
            for name, values in self.sadds:
                added.setdefault(name, set()).update(values)
            return []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeClient:
        def pipeline(self, transaction=False):
            return FakePipe()

    monkeypatch.setattr(analytics.redis_client, "get_client", lambda: FakeClient())

    run(analytics.touch_connections({"c1": ["conn-1", "conn-2"]}))

    assert analytics.config.connection_key("conn-1", "metadata") in written
    assert analytics.config.connection_key("conn-2", "metadata") in written
    assert added[analytics.config.CONNECTIONS_SET_KEY] == {"conn-1", "conn-2"}
    assert added[analytics.config.CLIENTS_SET_KEY] == {"c1"}
    assert added[analytics.config.client_key("c1", "connections")] == {"conn-1", "conn-2"}


def test_janitor_calls_reaper(monkeypatch):
    calls = {}

    async def fake_prune_quotes(*args):
        return 0

    async def fake_prune_fallback():
        return 0

    async def fake_read_interest():
        return []

    async def fake_reap(max_idle):
        calls["max_idle"] = max_idle
        return 1

    monkeypatch.setattr(worker.redis_client, "prune_quotes", fake_prune_quotes)
    monkeypatch.setattr(worker.redis_client, "prune_fallback", fake_prune_fallback)
    monkeypatch.setattr(worker.redis_client, "read_interest", fake_read_interest)
    monkeypatch.setattr(worker.analytics, "reap_stale_connections", fake_reap)

    async def scenario():
        up = worker.UpstreamWorker()
        task = asyncio.create_task(up._janitor_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    run(scenario())
    assert calls.get("max_idle") == config.WS_CONNECTION_IDLE_SECONDS


class _OrphanRedis:
    def __init__(self, clients, connection_counts):
        self.clients = list(clients)
        self.connection_counts = connection_counts
        self.deleted = []

    async def sscan_iter(self, name, match=None):
        for c in self.clients:
            yield c

    async def scard(self, name):
        for cid, count in self.connection_counts.items():
            if name == config.client_key(cid, "connections"):
                return count
        return 0

    async def delete(self, *keys):
        self.deleted.extend(keys)
        return len(keys)


def test_reap_orphan_clients_purges_only_disconnected(monkeypatch):
    from realtime import analytics

    client = _OrphanRedis(
        clients=["orphan", "live"],
        connection_counts={"orphan": 0, "live": 2},
    )
    purged_ids = []

    async def fake_eval(script, keys, args):
        purged_ids.extend(args)
        return 40

    monkeypatch.setattr(analytics.redis_client, "get_client", lambda: client)
    monkeypatch.setattr(analytics, "_eval", fake_eval)

    released = run(analytics.reap_orphan_clients())

    assert purged_ids == ["orphan"]
    assert released == 40
    assert config.client_key("orphan", "metadata") in client.deleted
    assert config.client_key("live", "metadata") not in client.deleted


# --------------------------------------------------------------------------
# Instrument state reconciliation
# --------------------------------------------------------------------------

def test_owned_states_reports_live_retained_fallback():
    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=10))
    conn._stated_live = {"AAPL.US"}
    conn._retained = {"MSFT.US": 1700000000.0}
    conn._fallback = {"TSLA.US"}

    assert conn.owned_states() == {
        "AAPL.US": ("LIVE", None),
        "MSFT.US": ("RETAINED", 1700000000),
        "TSLA.US": ("FALLBACK", None),
    }


def test_worker_owned_states_merges_markets(monkeypatch):
    monkeypatch.setattr(config, "EODHD_WS_MARKETS", ("us", "crypto"))
    up = worker.UpstreamWorker()
    up._connections[0]._stated_live = {"AAPL.US"}
    up._connections[1]._stated_live = {"BTC-USD.CC"}

    owned = up.owned_states()

    assert owned["AAPL.US"] == ("LIVE", None)
    assert owned["BTC-USD.CC"] == ("LIVE", None)


def test_fallback_pruned_when_symbol_no_longer_active():
    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=1))
    conn._ws = FakeWs()
    conn._fallback = {"OLD.US"}
    conn._wanted = {}
    conn._subscribed = set()

    async def noop(*args, **kwargs):
        return None

    async def fake_send(*args, **kwargs):
        return True

    import types
    conn._send = fake_send
    run(conn._reconcile())
    assert conn._fallback == set()


class _StateRedis:
    def __init__(self, states):
        self.hashes = {config.INSTRUMENT_STATES_KEY: dict(states)}

    async def hgetall(self, name):
        return dict(self.hashes.get(name, {}))


def test_reconcile_instrument_states_removes_stale(monkeypatch):
    from realtime import analytics

    client = _StateRedis({"STALE.US": "RETAINED", "AAPL.US": "LIVE"})
    cleared = []

    async def fake_clear(symbol):
        cleared.append(symbol)
        client.hashes[config.INSTRUMENT_STATES_KEY].pop(symbol, None)

    async def fake_set(symbol, state, removal_at=None):
        client.hashes[config.INSTRUMENT_STATES_KEY][symbol] = state

    monkeypatch.setattr(analytics.redis_client, "get_client", lambda: client)
    monkeypatch.setattr(analytics, "clear_instrument_state", fake_clear)
    monkeypatch.setattr(analytics, "set_instrument_state", fake_set)

    removed = run(
        analytics.reconcile_instrument_states(
            {"AAPL.US": ("LIVE", None), "MSFT.US": ("RETAINED", 123)}
        )
    )

    assert removed == 1
    assert cleared == ["STALE.US"]
    assert client.hashes[config.INSTRUMENT_STATES_KEY] == {
        "AAPL.US": "LIVE",
        "MSFT.US": "RETAINED",
    }


def test_reconcile_instrument_states_skips_unchanged(monkeypatch):
    from realtime import analytics

    client = _StateRedis({"AAPL.US": "LIVE"})
    writes = []

    async def fake_set(symbol, state, removal_at=None):
        writes.append((symbol, state))

    async def fake_clear(symbol):
        writes.append((symbol, "CLEARED"))

    monkeypatch.setattr(analytics.redis_client, "get_client", lambda: client)
    monkeypatch.setattr(analytics, "clear_instrument_state", fake_clear)
    monkeypatch.setattr(analytics, "set_instrument_state", fake_set)

    run(analytics.reconcile_instrument_states({"AAPL.US": ("LIVE", None)}))

    assert writes == []


def test_janitor_reconciles_instrument_states(monkeypatch):
    calls = {}

    async def fake_prune_quotes(*args):
        return 0

    async def fake_prune_fallback():
        return 0

    async def fake_read_interest():
        return []

    async def fake_reap(max_idle):
        return 0

    async def fake_orphans():
        return 0

    async def fake_reconcile(owned):
        calls["owned"] = dict(owned)
        return 2

    monkeypatch.setattr(worker.redis_client, "prune_quotes", fake_prune_quotes)
    monkeypatch.setattr(worker.redis_client, "prune_fallback", fake_prune_fallback)
    monkeypatch.setattr(worker.redis_client, "read_interest", fake_read_interest)
    monkeypatch.setattr(worker.analytics, "reap_stale_connections", fake_reap)
    monkeypatch.setattr(worker.analytics, "reap_orphan_clients", fake_orphans)
    monkeypatch.setattr(worker.analytics, "reconcile_instrument_states", fake_reconcile)

    async def scenario():
        up = worker.UpstreamWorker()
        up._connections[0]._stated_live = {"AAPL.US"}
        task = asyncio.create_task(up._janitor_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    run(scenario())
    assert calls["owned"].get("AAPL.US") == ("LIVE", None)


def test_normalise_us_trade_mirrors_bid_ask_to_last_price():
    quote = worker._normalise(
        "AAPL.US",
        {"s": "AAPL", "p": 348.51, "v": 20, "ms": "open", "t": 1796294205135},
        "us",
    )
    assert quote["close"] == 348.51
    assert quote["bid"] == quote["ask"] == 348.51
    assert quote["bid_size"] is None
    assert quote["ask_size"] is None
    assert quote["volume"] == 20


def test_normalise_eu_trade_mirrors_bid_ask():
    quote = worker._normalise("AZN.LSE", {"p": 14474, "t": 1000}, "eu")
    assert quote["close"] == 14474
    assert quote["bid"] == quote["ask"] == 14474


def test_trade_markets_are_us_eu_crypto_forex(monkeypatch):
    import importlib

    monkeypatch.delenv("EODHD_WS_MARKETS", raising=False)
    try:
        reloaded = importlib.reload(config)
        assert reloaded.EODHD_WS_MARKETS == ("us", "eu", "crypto", "forex")
        assert reloaded.market_for("AAPL.US") == "us"
        assert reloaded.market_for("AZN.LSE") == "eu"
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_read_health_filters_unconfigured_markets(fake_redis, monkeypatch):
    import json as _json

    now = time.time()
    fake_redis.hashes[config.HEALTH_HASH_KEY] = {
        "us": _json.dumps({"status": "healthy", "updated_at": now}),
        "us-quote": _json.dumps({"status": "healthy", "updated_at": now}),
    }
    monkeypatch.setattr(config, "EODHD_WS_MARKETS", ("us", "eu", "crypto", "forex"))

    health = run(redis_client.read_health())

    assert "us" in health
    assert "us-quote" not in health


def test_prune_health_markets_removes_stale(fake_redis, monkeypatch):
    fake_redis.hashes[config.HEALTH_HASH_KEY] = {
        "us": "{}",
        "us-quote": "{}",
        "eu-quote": "{}",
    }
    monkeypatch.setattr(config, "EODHD_WS_MARKETS", ("us", "eu", "crypto", "forex"))

    removed = run(
        redis_client.prune_health_markets(("us", "eu", "crypto", "forex"))
    )

    assert removed == 2
    assert set(fake_redis.hashes[config.HEALTH_HASH_KEY]) == {"us"}


# --------------------------------------------------------------------------
# Prompt release on unsubscribe
# --------------------------------------------------------------------------

def test_unsubscribe_publishes_release_when_refcount_hits_zero(monkeypatch):
    releases = []

    async def fake_release(symbols):
        releases.append(list(symbols))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(hub.redis_client, "publish_release", fake_release)
    monkeypatch.setattr(hub.redis_client, "clear_interest", noop)
    monkeypatch.setattr(hub.analytics, "record_unsubscribe", noop)
    monkeypatch.setattr(hub.analytics, "record_subscribe", noop)

    quote_hub = _hub_without_redis(monkeypatch)
    sub = hub.Subscriber(FakeClientWs(), client_id="c1")
    run(quote_hub.subscribe(sub, ["AAPL.US"]))
    run(quote_hub.unsubscribe(sub, ["AAPL.US"]))

    assert releases == [["AAPL.US"]]


def test_unsubscribe_does_not_release_while_other_local_client_holds(monkeypatch):
    releases = []

    async def fake_release(symbols):
        releases.append(list(symbols))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(hub.redis_client, "publish_release", fake_release)
    monkeypatch.setattr(hub.redis_client, "clear_interest", noop)
    monkeypatch.setattr(hub.analytics, "record_unsubscribe", noop)
    monkeypatch.setattr(hub.analytics, "record_subscribe", noop)

    quote_hub = _hub_without_redis(monkeypatch)
    a = hub.Subscriber(FakeClientWs(), client_id="c1")
    b = hub.Subscriber(FakeClientWs(), client_id="c2")
    run(quote_hub.subscribe(a, ["AAPL.US"]))
    run(quote_hub.subscribe(b, ["AAPL.US"]))
    run(quote_hub.unsubscribe(a, ["AAPL.US"]))

    assert releases == []


def test_control_loop_release_moves_symbol_to_retained(monkeypatch):
    states = []

    async def fake_state(sym, state, removal_at=None):
        states.append((sym, state))

    async def fake_interest():
        return []

    monkeypatch.setattr(worker.redis_client, "read_interest", fake_interest)
    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    conn._wanted = {"AAPL.US": time.time() + 600}
    conn._subscribed = {"AAPL"}

    payload = {"op": "release", "symbols": ["AAPL.US"]}
    run(conn._apply_control(payload))

    assert "AAPL.US" not in conn._wanted
    assert "AAPL.US" in conn._retained
    assert ("AAPL.US", "RETAINED") in states


def test_control_loop_release_ignored_when_still_wanted(monkeypatch):
    states = []

    async def fake_state(sym, state, removal_at=None):
        states.append((sym, state))

    async def fake_interest():
        return ["AAPL.US"]

    monkeypatch.setattr(worker.redis_client, "read_interest", fake_interest)
    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)

    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    conn._wanted = {"AAPL.US": time.time() + 600}
    conn._subscribed = {"AAPL"}

    run(conn._apply_control({"op": "release", "symbols": ["AAPL.US"]}))

    assert "AAPL.US" in conn._wanted
    assert conn._retained == {}
    assert states == []


def test_control_loop_want_extends_wanted(monkeypatch):
    conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=5))
    before = time.time()
    run(conn._apply_control({"op": "want", "symbols": ["AAPL.US"], "ttl": 120}))
    assert conn._wanted["AAPL.US"] >= before + 110


def test_reconcile_demotes_rejected_symbols_to_fallback(monkeypatch):
    marked = {}
    states = []

    async def fake_mark(symbols, ttl):
        marked["symbols"] = list(symbols)

    async def fake_state(sym, state, removal_at=None):
        states.append((sym, state))

    async def fake_refresh(syms):
        pass

    monkeypatch.setattr(worker.redis_client, "mark_fallback", fake_mark)
    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)
    monkeypatch.setattr(worker.analytics, "refresh_fallback_priority", fake_refresh)

    async def scenario():
        conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=10))
        conn._ws = FakeWs()
        await conn._budget.reserve(1)
        conn._subscribed = {"AAPL"}
        conn._pending_add = ["AAPL"]
        conn._limit_hit = True
        await conn._reconcile()
        return conn

    conn = run(scenario())
    assert conn._subscribed == set()
    assert conn._budget.used == 0
    assert marked["symbols"] == ["AAPL.US"]
    assert ("AAPL.US", "FALLBACK") in states
    assert "AAPL" in conn._deferred
    assert conn._ws is not None


def test_reconcile_skips_deferred_symbols(monkeypatch):
    async def fake_mark(symbols, ttl):
        pass

    async def fake_state(sym, state, removal_at=None):
        pass

    monkeypatch.setattr(worker.redis_client, "mark_fallback", fake_mark)
    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)

    async def scenario():
        conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=10))
        conn._ws = FakeWs()
        conn._wanted = {"AAPL.US": time.time() + 300}
        conn._deferred = {"AAPL": time.time() + 300}
        await conn._reconcile()
        return conn

    conn = run(scenario())
    assert conn._subscribed == set()
    assert not any("AAPL" in frame for frame in conn._ws.sent)


def test_reconcile_caps_retained_symbols(monkeypatch):
    unsubscribed = []

    async def fake_state(sym, state, removal_at=None):
        pass

    async def fake_clear_state(sym):
        pass

    async def fake_clear(symbols):
        pass

    async def scenario():
        conn = worker.MarketConnection("us", worker.SubscriptionBudget(limit=10))
        conn._ws = FakeWs()
        await conn._budget.reserve(3)
        now = time.time()
        conn._retained = {
            "AAA.US": now + 100,
            "BBB.US": now + 200,
            "CCC.US": now + 300,
        }
        conn._subscribed = {"AAA", "BBB", "CCC"}

        async def fake_send(ws, action, symbols):
            if action == "unsubscribe":
                unsubscribed.extend(symbols)
            return True

        conn._send = fake_send
        monkeypatch.setattr(config, "WS_MAX_RETAINED_PER_MARKET", 2)
        await conn._reconcile()
        return conn

    monkeypatch.setattr(worker.analytics, "set_instrument_state", fake_state)
    monkeypatch.setattr(worker.analytics, "clear_instrument_state", fake_clear_state)
    monkeypatch.setattr(worker.redis_client, "clear_fallback", fake_clear)

    conn = run(scenario())
    assert len(conn._retained) == 2
    assert "AAA.US" not in conn._retained
    assert unsubscribed == ["AAA"]


def test_pings_do_not_count_as_activity_for_idle_timeout():
    sub = hub.Subscriber(FakeClientWs())
    stale = time.monotonic() - (hub.IDLE_TIMEOUT_S + 60)
    sub.last_recv_at = stale
    sub.last_activity_at = stale
    sub.last_sent_at = time.monotonic() - (hub.IDLE_PING_AFTER_S + 1)

    async def scenario():
        try:
            await asyncio.wait_for(sub.sender(), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        return sub.closed

    assert run(scenario()) is True
