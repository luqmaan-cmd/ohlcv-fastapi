"""Downstream websocket feed.

Each API instance keeps a single Redis pub/sub listener and subscribes only to
the symbol channels its locally connected clients need.

Price backpressure is deliberate: quotes are coalesced to the latest tick per
symbol, so a slow consumer receives the newest price instead of a backlog of
stale ones. The bounded outbox carries control/ack frames only, and drops the
oldest frame when full so the newest ack is never lost.
"""

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Optional

from fastapi import WebSocket, WebSocketDisconnect

from realtime import analytics, config, redis_client

logger = logging.getLogger("ohlcv-api.hub")

FLUSH_INTERVAL_S = 0.25
MAX_OUTBOX = 1000
IDLE_PING_AFTER_S = 30.0
IDLE_TIMEOUT_S = 90.0


def parse_symbols(raw: Any) -> list[str]:
    """Accept "A.US,B.LSE" or ["A.US", "B.LSE"] and normalise."""
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    return [str(item).strip().upper() for item in items if str(item).strip()]


class Subscriber:
    """One downstream client connection with a bounded, coalescing outbox."""

    def __init__(self, websocket: WebSocket, client_id: str = "", label: str = "") -> None:
        self.ws = websocket
        self.client_id = client_id
        self.label = label
        self.connection_id = uuid.uuid4().hex
        self.symbols: set[str] = set()
        self.latest: dict[str, dict] = {}
        self.outbox: asyncio.Queue = asyncio.Queue(maxsize=MAX_OUTBOX)
        self.closed = False
        self.last_recv_at = time.monotonic()
        self.last_sent_at = time.monotonic()
        self.last_activity_at = time.monotonic()
        self._tokens = float(config.MAX_CONTROL_MESSAGES_PER_SECOND)
        self._token_ts = time.monotonic()

    def push(self, message: dict) -> None:
        try:
            self.outbox.put_nowait(message)
        except asyncio.QueueFull:
            try:
                self.outbox.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self.outbox.put_nowait(message)
            except asyncio.QueueFull:
                pass
            logger.warning("downstream outbox full; dropped oldest control frame")

    def allow_control(self) -> bool:
        """Token bucket limiting inbound control messages per connection."""
        rate = float(config.MAX_CONTROL_MESSAGES_PER_SECOND)
        now = time.monotonic()
        self._tokens = min(rate, self._tokens + (now - self._token_ts) * rate)
        self._token_ts = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True

    def offer(self, symbol: str, payload: dict) -> None:
        self.latest[symbol] = payload

    async def _send(self, message: dict) -> None:
        try:
            await asyncio.wait_for(
                self.ws.send_json(message),
                timeout=config.WS_SEND_TIMEOUT_SECONDS,
            )
            self.last_sent_at = time.monotonic()
            if message.get("type") != "ping":
                self.last_activity_at = self.last_sent_at
        except Exception:
            self.closed = True
            try:
                await self.ws.close(code=1011)
            except Exception:
                pass

    async def sender(self) -> None:
        while not self.closed:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            if self.closed:
                return
            while not self.outbox.empty() and not self.closed:
                await self._send(self.outbox.get_nowait())
            if self.latest and not self.closed:
                batch = list(self.latest.values())
                self.latest.clear()
                await self._send({"type": "quotes", "data": batch})
            if self.closed:
                return
            if time.monotonic() - self.last_sent_at >= IDLE_PING_AFTER_S:
                await self._send({"type": "ping"})
            idle_since = max(self.last_recv_at, self.last_activity_at)
            if time.monotonic() - idle_since >= IDLE_TIMEOUT_S:
                self.closed = True
                try:
                    await self.ws.close(code=1011)
                except Exception:
                    pass


class QuoteHub:
    """Routes Redis symbol channels to the connections that asked for them."""

    def __init__(self) -> None:
        self.instance_id = uuid.uuid4().hex
        self._subs: dict[str, set[Subscriber]] = {}
        self._channels: dict[str, int] = {}
        self._connections: set[Subscriber] = set()
        self._pubsub = None
        self._task: Optional[asyncio.Task] = None
        self._interest_task: Optional[asyncio.Task] = None

    async def _ensure_started(self) -> None:
        if self._task is None or self._task.done():
            if self._pubsub is not None:
                try:
                    await self._pubsub.aclose()
                except Exception as exc:
                    logger.warning("failed to close stale pubsub: %s", exc)
            self._pubsub = redis_client.get_client().pubsub()
            self._task = asyncio.create_task(self._listen())
        if self._interest_task is None or self._interest_task.done():
            self._interest_task = asyncio.create_task(self._interest_loop())

    async def _interest_loop(self) -> None:
        """Renew the instance lease and re-publish wants so a lost PUBLISH heals."""
        while True:
            try:
                await redis_client.touch_instance(
                    self.instance_id, config.WS_INSTANCE_LEASE_SECONDS
                )
                symbols = sorted(self._subs.keys())
                if symbols:
                    await redis_client.write_interest(
                        self.instance_id, symbols, config.WS_INSTANCE_LEASE_SECONDS
                    )
                    await redis_client.publish_want(
                        symbols, ttl=config.WS_INSTANCE_LEASE_SECONDS
                    )
                local: dict[str, list[str]] = {}
                for sub in list(self._connections):
                    if not sub.closed:
                        local.setdefault(sub.client_id, []).append(sub.connection_id)
                if local:
                    await analytics.touch_connections(local)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("interest refresh error: %s", exc)
            await asyncio.sleep(config.WS_REPUBLISH_SECONDS)

    async def _listen(self) -> None:
        while True:
            pubsub = self._pubsub
            if pubsub is None:
                return
            if not self._channels:
                await asyncio.sleep(0.25)
                continue
            try:
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    await self._fanout(message.get("channel", ""), message.get("data"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("hub listener error: %s", exc)
                await asyncio.sleep(1)

    async def _fanout(self, channel: str, raw: Any) -> None:
        if not channel.startswith("ws:quotes:"):
            return
        symbol = channel.split(":", 2)[2]
        subscribers = self._subs.get(symbol)
        if not subscribers:
            return
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return
        payload = dict(payload)
        payload["market"] = config.market_for(symbol)
        for subscriber in list(subscribers):
            subscriber.offer(symbol, payload)

    async def subscribe(self, subscriber: Subscriber, symbols: list[str]) -> list[str]:
        await self._ensure_started()
        added = [sym for sym in dict.fromkeys(symbols) if sym not in subscriber.symbols]
        if not added:
            return []

        limit = config.MAX_SYMBOLS_PER_CONNECTION
        room = limit - len(subscriber.symbols)
        if room <= 0:
            subscriber.push({
                "type": "error",
                "message": f"symbol limit {limit} exceeded",
            })
            return []
        if len(added) > room:
            subscriber.push({
                "type": "error",
                "message": f"symbol limit {limit} exceeded",
            })
            added = added[:room]

        for symbol in added:
            subscriber.symbols.add(symbol)
            self._subs.setdefault(symbol, set()).add(subscriber)

        new_channels = []
        for symbol in added:
            channel = config.channel_for(symbol)
            if not self._channels.get(channel):
                new_channels.append(channel)
            self._channels[channel] = self._channels.get(channel, 0) + 1
        if new_channels:
            pubsub = self._pubsub
            if pubsub is not None:
                try:
                    await pubsub.subscribe(*new_channels)
                except Exception as exc:
                    logger.warning("channel subscribe failed: %s", exc)

        await redis_client.touch_instance(
            self.instance_id, config.WS_INSTANCE_LEASE_SECONDS
        )
        await redis_client.write_interest(
            self.instance_id, added, config.WS_INSTANCE_LEASE_SECONDS
        )
        await redis_client.publish_want(added, ttl=config.WS_INSTANCE_LEASE_SECONDS)
        await analytics.record_subscribe(
            subscriber.client_id, subscriber.connection_id, added
        )
        return added

    async def unsubscribe(self, subscriber: Subscriber, symbols: list[str]) -> list[str]:
        removed = [sym for sym in symbols if sym in subscriber.symbols]
        if not removed:
            return []
        stale = []
        dropped = []
        for symbol in removed:
            subscriber.symbols.discard(symbol)
            peers = self._subs.get(symbol)
            if peers:
                peers.discard(subscriber)
                if not peers:
                    self._subs.pop(symbol, None)
                    dropped.append(symbol)
            channel = config.channel_for(symbol)
            remaining = self._channels.get(channel, 0) - 1
            if remaining <= 0:
                self._channels.pop(channel, None)
                stale.append(channel)
            else:
                self._channels[channel] = remaining
        if stale and self._pubsub is not None:
            try:
                await self._pubsub.unsubscribe(*stale)
            except Exception as exc:
                logger.warning("channel unsubscribe failed: %s", exc)
        if dropped:
            await redis_client.clear_interest(self.instance_id, dropped)
            await redis_client.publish_release(dropped)
        await analytics.record_unsubscribe(
            subscriber.client_id, subscriber.connection_id, removed
        )
        return removed

    async def disconnect(self, subscriber: Subscriber) -> None:
        await self.unsubscribe(subscriber, list(subscriber.symbols))
        await analytics.remove_connection(subscriber.client_id, subscriber.connection_id)

    async def close(self) -> None:
        interest = self._interest_task
        self._interest_task = None
        if interest is not None:
            interest.cancel()
            try:
                await interest
            except asyncio.CancelledError:
                pass
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._pubsub is not None:
            try:
                await self._pubsub.aclose()
            except Exception as exc:
                logger.warning("failed to close pubsub: %s", exc)
            self._pubsub = None

    async def handle(self, websocket: WebSocket, client_id: str = "", label: str = "") -> None:
        if len(self._connections) >= config.MAX_WS_CONNECTIONS_PER_INSTANCE:
            await websocket.accept()
            await websocket.close(code=1013)
            logger.warning("connection limit reached; rejecting new subscriber")
            return

        await websocket.accept()
        subscriber = Subscriber(websocket, client_id=client_id, label=label)
        self._connections.add(subscriber)
        await analytics.register_connection(
            subscriber.client_id, subscriber.connection_id, self.instance_id, label
        )
        sender = asyncio.create_task(subscriber.sender())
        try:
            while True:
                try:
                    message = await websocket.receive_json()
                except (TypeError, ValueError):
                    subscriber.push({"type": "error", "message": "invalid JSON"})
                    continue
                subscriber.last_recv_at = time.monotonic()
                await analytics.touch_connection(
                    subscriber.client_id, subscriber.connection_id
                )
                if not subscriber.allow_control():
                    subscriber.push({"type": "error", "message": "rate limited"})
                    continue
                if not isinstance(message, dict):
                    subscriber.push({"type": "error", "message": "invalid message"})
                    continue

                action = str(message.get("action", "")).lower()
                symbols = parse_symbols(message.get("symbols") or message.get("symbol"))

                if action == "subscribe":
                    if not symbols:
                        subscriber.push({"type": "error", "message": "symbols required"})
                        continue
                    added = await self.subscribe(subscriber, symbols)
                    cached = await redis_client.read_quotes(symbols)
                    for symbol, payload in cached.items():
                        payload = dict(payload)
                        payload["market"] = config.market_for(symbol)
                        subscriber.offer(symbol, payload)
                    subscriber.push({
                        "type": "subscribed",
                        "symbols": added,
                        "markets": {sym: config.market_for(sym) for sym in added},
                    })
                elif action == "unsubscribe":
                    removed = await self.unsubscribe(subscriber, symbols)
                    subscriber.push({"type": "unsubscribed", "symbols": removed})
                elif action == "ping":
                    subscriber.push({"type": "pong"})
                else:
                    subscriber.push({"type": "error", "message": "unknown action"})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("downstream websocket error: %s", exc)
        finally:
            await self.disconnect(subscriber)
            sender.cancel()
            try:
                await sender
            except asyncio.CancelledError:
                pass


hub = QuoteHub()
