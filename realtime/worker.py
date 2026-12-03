"""Upstream market data worker.

Owns the single EODHD websocket connection, subscribes to instruments that API
instances have asked for, and fans every update into Redis so the API never
talks to the provider directly.
"""

import asyncio
import json
import logging
import random
import time

import websockets

from realtime import analytics, config, redis_client

logger = logging.getLogger("ohlcv-api.worker")

RECONNECT_BASE_S = 1.0
RECONNECT_MAX_S = 30.0
RECONCILE_INTERVAL_S = 5.0


def _num(value):
    """Coerce an EODHD numeric field to float, or None."""
    if value is None or value == "NA":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalise(symbol: str, msg: dict, market: str) -> dict | None:
    """Map an EODHD frame (trade or quote) onto the API's quote shape."""
    ts = msg.get("t")
    if not isinstance(ts, (int, float)):
        return None

    bid = _num(msg.get("bp", msg.get("b")))
    ask = _num(msg.get("ap", msg.get("a")))
    last = _num(msg.get("p"))

    price = last
    if price is None and bid is not None and ask is not None:
        price = (bid + ask) / 2
    if price is None:
        price = ask if ask is not None else bid
    if price is None:
        price = _num(msg.get("dd"))
    if price is None:
        return None

    if bid is None and ask is None:
        bid = ask = price

    return {
        "symbol": symbol.upper(),
        "timestamp": int(ts),
        "close": price,
        "open": _num(msg.get("o")),
        "high": _num(msg.get("h")),
        "low": _num(msg.get("l")),
        "adjusted_close": None,
        "volume": _num(msg.get("v")),
        "bid": bid,
        "ask": ask,
        "bid_size": _num(msg.get("bs")),
        "ask_size": _num(msg.get("as")),
        "source": "ws",
    }


class SubscriptionBudget:
    """Shared cap on upstream subscriptions across every market connection."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._lock = asyncio.Lock()

    @property
    def used(self) -> int:
        return self._used

    async def reserve(self, wanted: int) -> int:
        async with self._lock:
            granted = min(wanted, max(0, self._limit - self._used))
            self._used += granted
            return granted

    async def release(self, count: int) -> None:
        async with self._lock:
            self._used = max(0, self._used - count)


class MarketConnection:
    """One upstream websocket connection for a single EODHD market."""

    def __init__(self, market: str, budget: SubscriptionBudget) -> None:
        self.market = market
        self._budget = budget
        self._wanted: dict[str, float] = {}
        self._subscribed: set[str] = set()
        self._retained: dict[str, float] = {}
        self._ws = None
        self._stop = asyncio.Event()
        self._status = "connecting"
        self._failures = 0
        self._last_error: str | None = None
        self._last_tick_at: float | None = None
        self._connected_at: float | None = None
        self._store_failures = 0
        self._stated_live: set[str] = set()
        self._fallback: set[str] = set()
        self._pending_add: list[str] = []
        self._limit_hit = False
        self._deferred: dict[str, float] = {}

    async def run(self) -> None:
        control = asyncio.create_task(self._control_loop())
        reconcile = asyncio.create_task(self._reconcile_loop())
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        try:
            await self._connection_loop()
        finally:
            control.cancel()
            reconcile.cancel()
            heartbeat.cancel()

    async def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            await redis_client.write_market_health(
                self.market,
                {
                    "status": self._status,
                    "failures": self._failures,
                    "subscriptions": len(self._subscribed),
                    "connected_at": self._connected_at,
                    "last_error": self._last_error,
                    "last_tick_at": self._last_tick_at,
                    "updated_at": time.time(),
                },
                ttl=config.WS_HEARTBEAT_SECONDS * 3,
            )
            await asyncio.sleep(config.WS_HEARTBEAT_SECONDS)

    async def _connection_loop(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            url = config.EODHD_WS_URL.format(market=self.market)
            failure: str | None = None
            try:
                async with websockets.connect(
                    f"{url}?api_token={config.EODHD_WS_TOKEN}",
                    ping_interval=20,
                    ping_timeout=20,
                    max_queue=1024,
                ) as ws:
                    self._ws = ws
                    self._connected_at = time.time()
                    self._status = "healthy"
                    if self._subscribed:
                        await self._budget.release(len(self._subscribed))
                        self._subscribed.clear()
                    logger.info("connected to EODHD websocket (%s)", self.market)
                    await self._load_durable_interest()
                    await self._pump(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure = str(exc)
                logger.warning("websocket error on %s: %s", self.market, exc)
            finally:
                self._ws = None

            if self._stop.is_set():
                return

            dwelled = (
                self._connected_at is not None
                and time.time() - self._connected_at >= config.WS_HEALTHY_DWELL_SECONDS
            )
            if dwelled:
                attempt = 0

            attempt += 1
            self._failures += 1
            self._last_error = failure or "connection closed"

            if attempt >= config.WS_RECONNECT_MAX_ATTEMPTS:
                self._status = "failed"
                logger.error(
                    "%s: giving up after %d reconnect attempts (%s); operator restart required",
                    self.market,
                    attempt,
                    self._last_error,
                )
                return

            self._status = "connecting"
            delay = min(RECONNECT_MAX_S, RECONNECT_BASE_S * (2 ** min(attempt - 1, 5)))
            delay += random.uniform(0, delay / 2)
            logger.warning("reconnecting %s in %.1fs", self.market, delay)
            await asyncio.sleep(delay)

    async def _load_durable_interest(self) -> None:
        """Seed desired symbols from durable interest so a lost PUBLISH self-heals."""
        expires = time.time() + config.WS_INSTANCE_LEASE_SECONDS
        for sym in await redis_client.read_interest():
            if config.market_for(sym) != self.market:
                continue
            self._wanted[sym] = max(expires, self._wanted.get(sym, 0.0))

    async def _pump(self, ws) -> None:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if "status_code" in msg:
                message = str(msg.get("message") or "")
                logger.info("upstream status: %s", message)
                if "limit" in message.lower():
                    self._limit_hit = True
                continue
            symbol = msg.get("s")
            if not symbol:
                continue
            quote = _normalise(
                config.to_canonical_symbol(symbol, self.market), msg, self.market
            )
            if quote is None:
                continue
            await self._store(quote)

    async def _store(self, quote: dict) -> None:
        client = redis_client.get_client()
        symbol = quote["symbol"]
        payload = json.dumps(quote)
        try:
            async with client.pipeline(transaction=False) as pipe:
                pipe.hset(config.QUOTE_HASH_KEY, symbol, payload)
                pipe.publish(config.channel_for(symbol), payload)
                await pipe.execute()
            self._last_tick_at = time.time()
            if self._store_failures and self._status == "degraded":
                self._status = "healthy"
            self._store_failures = 0
        except Exception as exc:  # pragma: no cover - network dependent
            self._store_failures += 1
            logger.error(
                "failed to store quote for %s (%d consecutive): %s",
                symbol,
                self._store_failures,
                exc,
            )
            if self._store_failures >= 3:
                self._status = "degraded"

    async def _control_loop(self) -> None:
        client = redis_client.get_client()
        while not self._stop.is_set():
            try:
                pubsub = client.pubsub()
                await pubsub.subscribe(config.CONTROL_CHANNEL)
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    try:
                        payload = json.loads(message["data"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    await self._apply_control(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - network dependent
                logger.warning("control listener error: %s", exc)
                await asyncio.sleep(2)

    async def _apply_control(self, payload: dict) -> None:
        op = payload.get("op")
        raw_symbols = payload.get("symbols", [])
        if op not in ("want", "release") or not isinstance(raw_symbols, list):
            return
        symbols = [
            str(s).upper()
            for s in raw_symbols
            if config.market_for(str(s)) == self.market
        ]
        if not symbols:
            return
        if op == "want":
            ttl = float(payload.get("ttl", 60))
            expires = time.time() + ttl
            for sym in symbols:
                self._wanted[sym] = max(expires, self._wanted.get(sym, 0.0))
            return
        still_wanted = set(await redis_client.read_interest())
        now = time.time()
        released = []
        for sym in symbols:
            if sym in still_wanted:
                continue
            self._wanted.pop(sym, None)
            upstream = config.to_upstream_symbol(sym)
            if upstream in self._subscribed and sym not in self._retained:
                deadline = now + config.RETENTION_SECONDS
                self._retained[sym] = deadline
                released.append(sym)
                await analytics.set_instrument_state(
                    sym, "RETAINED", removal_at=int(deadline)
                )
        if released:
            logger.info(
                "%s upstream release: %d retained %s",
                self.market,
                len(released),
                ",".join(released),
            )

    async def _reconcile_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - network dependent
                logger.warning("reconcile error: %s", exc)
            await asyncio.sleep(RECONCILE_INTERVAL_S)

    def _active(self) -> list[str]:
        now = time.time()
        return sorted(
            (sym for sym, exp in self._wanted.items() if exp > now),
            key=lambda s: self._wanted[s],
            reverse=True,
        )

    async def _reconcile(self) -> None:
        ws = self._ws
        if ws is None:
            return
        now = time.time()

        if self._limit_hit:
            self._limit_hit = False
            rejected = [s for s in self._pending_add if s in self._subscribed]
            self._pending_add = []
            if rejected:
                canon_rejected = [
                    config.to_canonical_symbol(s, self.market) for s in rejected
                ]
                cooldown = now + config.WS_DEFER_SECONDS
                self._subscribed.difference_update(rejected)
                await self._budget.release(len(rejected))
                await self._send(ws, "unsubscribe", rejected)
                await redis_client.mark_fallback(
                    canon_rejected, ttl=config.RETENTION_SECONDS
                )
                for symbol in canon_rejected:
                    await analytics.set_instrument_state(symbol, "FALLBACK")
                    self._deferred[config.to_upstream_symbol(symbol)] = cooldown
                self._fallback.update(canon_rejected)
                await analytics.refresh_fallback_priority(canon_rejected)
                self._stated_live.difference_update(canon_rejected)
                logger.warning(
                    "%s: upstream rejected %d symbols at the connection limit; "
                    "serving them from REST fallback for %ds",
                    self.market,
                    len(rejected),
                    config.WS_DEFER_SECONDS,
                )

        for sym in list(self._deferred):
            if self._deferred[sym] <= now:
                del self._deferred[sym]

        active = self._active()
        active_upstream = {
            config.to_upstream_symbol(sym)
            for sym in active
            if config.to_upstream_symbol(sym) not in self._deferred
        }

        wanted_add = sorted(active_upstream - self._subscribed)
        if wanted_add:
            granted = await self._budget.reserve(len(wanted_add))
            to_add = wanted_add[:granted]
            sent = await self._send(ws, "subscribe", to_add) if to_add else False
            if to_add and sent:
                self._subscribed.update(to_add)
                self._pending_add = list(to_add)
                canon = [config.to_canonical_symbol(s, self.market) for s in to_add]
                await redis_client.clear_fallback(canon)
                self._fallback.difference_update(canon)
            elif to_add:
                await self._budget.release(len(to_add))
            if granted < len(wanted_add):
                deferred = wanted_add[granted:]
                canon_deferred = [
                    config.to_canonical_symbol(s, self.market) for s in deferred
                ]
                await redis_client.mark_fallback(canon_deferred, ttl=config.RETENTION_SECONDS)
                for symbol in canon_deferred:
                    await analytics.set_instrument_state(symbol, "FALLBACK")
                self._fallback.update(canon_deferred)
                await analytics.refresh_fallback_priority(canon_deferred)
                logger.warning(
                    "%s: subscription cap reached, %d symbols on REST fallback",
                    self.market,
                    len(deferred),
                )

        for sym in list(self._wanted):
            if self._wanted[sym] <= now:
                del self._wanted[sym]
                if sym not in self._retained:
                    self._retained[sym] = now + config.RETENTION_SECONDS
                    await analytics.set_instrument_state(
                        sym, "RETAINED", removal_at=int(self._retained[sym])
                    )

        for sym in list(self._retained):
            if config.to_upstream_symbol(sym) in active_upstream:
                del self._retained[sym]
            elif self._retained[sym] <= now:
                del self._retained[sym]

        cap = config.WS_MAX_RETAINED_PER_MARKET
        if len(self._retained) > cap:
            overflow = sorted(self._retained, key=lambda s: self._retained[s])[
                : len(self._retained) - cap
            ]
            for sym in overflow:
                del self._retained[sym]

        keep = active_upstream | {
            config.to_upstream_symbol(sym) for sym in self._retained
        }
        to_remove = sorted(self._subscribed - keep)
        if to_remove:
            canon_remove = [
                config.to_canonical_symbol(s, self.market) for s in to_remove
            ]
            for symbol in canon_remove:
                await analytics.set_instrument_state(symbol, "REMOVING")
            sent = await self._send(ws, "unsubscribe", to_remove)
            if sent:
                self._subscribed.difference_update(to_remove)
                await self._budget.release(len(to_remove))
                for symbol in canon_remove:
                    await analytics.clear_instrument_state(symbol)

        live_upstream = active_upstream & self._subscribed
        canon_live = {
            config.to_canonical_symbol(s, self.market) for s in live_upstream
        }
        for symbol in canon_live - self._stated_live:
            await analytics.set_instrument_state(symbol, "LIVE")
        self._stated_live = canon_live

        active_canon = {
            config.to_canonical_symbol(s, self.market) for s in active_upstream
        }
        self._fallback &= active_canon - canon_live

    def owned_states(self) -> dict[str, tuple[str, int | None]]:
        """Authoritative upstream states this connection currently owns."""
        owned: dict[str, tuple[str, int | None]] = {
            sym: ("LIVE", None) for sym in self._stated_live
        }
        owned.update(
            {sym: ("RETAINED", int(deadline)) for sym, deadline in self._retained.items()}
        )
        owned.update({sym: ("FALLBACK", None) for sym in self._fallback})
        return owned

    async def _send(self, ws, action: str, symbols: list[str]) -> bool:
        if not symbols:
            return True
        frame = json.dumps({"action": action, "symbols": ",".join(symbols)})
        try:
            await ws.send(frame)
            logger.info(
                "%s upstream %s: %d symbols %s",
                self.market,
                action,
                len(symbols),
                ",".join(symbols),
            )
            return True
        except Exception as exc:  # pragma: no cover - network dependent
            logger.warning("failed to send %s on %s: %s", action, self.market, exc)
            return False


class UpstreamWorker:
    """Runs one upstream connection per market under a shared subscription cap."""

    def __init__(self) -> None:
        budget = SubscriptionBudget(config.MAX_UPSTREAM_SUBSCRIPTIONS)
        self._connections = [
            MarketConnection(market, budget) for market in config.EODHD_WS_MARKETS
        ]

    def health_snapshot(self) -> dict:
        """Minimal readiness payload for the container health probe."""
        markets = {
            c.market: {
                "status": c._status,
                "subscriptions": len(c._subscribed),
                "failures": c._failures,
            }
            for c in self._connections
        }
        healthy = any(m["status"] == "healthy" for m in markets.values())
        return {"status": "ok" if healthy else "degraded", "markets": markets}

    def owned_states(self) -> dict[str, tuple[str, int | None]]:
        """Authoritative upstream state across every market connection."""
        owned: dict[str, tuple[str, int | None]] = {}
        for connection in self._connections:
            owned.update(connection.owned_states())
        return owned

    async def run(self) -> None:
        janitor = asyncio.create_task(self._janitor_loop())
        tasks = {
            asyncio.create_task(c.run()): c.market for c in self._connections
        }
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            raise
        finally:
            janitor.cancel()
        for task, result in zip(tasks, results):
            if isinstance(result, BaseException):
                logger.error("market task %s exited with error: %s", tasks[task], result)
            else:
                logger.warning("market task %s exited", tasks[task])

    async def _janitor_loop(self) -> None:
        while True:
            try:
                removed = await redis_client.prune_quotes(
                    config.WS_CACHE_MAX_SYMBOLS, config.RETENTION_SECONDS
                )
                expired = await redis_client.prune_fallback()
                await redis_client.read_interest()
                reaped = await analytics.reap_stale_connections(
                    config.WS_CONNECTION_IDLE_SECONDS
                )
                orphaned = await analytics.reap_orphan_clients()
                stale_states = await analytics.reconcile_instrument_states(
                    self.owned_states()
                )
                stale_markets = await redis_client.prune_health_markets(
                    config.EODHD_WS_MARKETS
                )
                if removed or expired or reaped or orphaned or stale_states or stale_markets:
                    logger.info(
                        "janitor pruned %d quotes, %d fallback markers, %d stale "
                        "connections, %d orphaned client references, %d stale states, "
                        "%d stale markets",
                        removed,
                        expired,
                        reaped,
                        orphaned,
                        stale_states,
                        stale_markets,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - network dependent
                logger.warning("janitor error: %s", exc)
            await asyncio.sleep(config.WS_CACHE_SWEEP_SECONDS)


async def start_health_server(
    port: int, worker_instance: "UpstreamWorker", host: str = "0.0.0.0"
):
    """Minimal HTTP probe listener so Cloud Run can verify the worker is up."""

    async def handle(reader, writer):
        try:
            await asyncio.wait_for(reader.readline(), timeout=5)
            body = json.dumps(worker_instance.health_snapshot()).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    return await asyncio.start_server(handle, host, port)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    async def _run() -> None:
        worker_instance = UpstreamWorker()
        health = None
        if config.WORKER_HEALTH_PORT > 0:
            try:
                health = await start_health_server(
                    config.WORKER_HEALTH_PORT,
                    worker_instance,
                    config.WORKER_HEALTH_HOST,
                )
                logger.info(
                    "health listener on %s:%d",
                    config.WORKER_HEALTH_HOST,
                    config.WORKER_HEALTH_PORT,
                )
            except Exception as exc:
                logger.error("failed to start health listener: %s", exc)
        try:
            await worker_instance.run()
        finally:
            if health is not None:
                health.close()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
