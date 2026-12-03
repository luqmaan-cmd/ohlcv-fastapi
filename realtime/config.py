"""Configuration for the realtime websocket/Redis layer."""

import logging
import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger("ohlcv-api.config")


def _int_env(name: str, default: int, minimum: int = 1, maximum: int = 2**31 - 1) -> int:
    """Read an int env var, clamping out-of-range values and surviving garbage."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an integer; using default %d", name, raw, default)
        return default
    if value < minimum or value > maximum:
        clamped = max(minimum, min(value, maximum))
        logger.warning("%s=%d out of range [%d, %d]; clamping to %d", name, value, minimum, maximum, clamped)
        return clamped
    return value


def _bool_env(name: str, default: bool = False) -> bool:
    """Read a boolean env var, accepting common truthy spellings."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = _int_env("REDIS_PORT", 6379)
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")
REDIS_DB = _int_env("REDIS_DB", 0, minimum=0)
REDIS_TLS = _bool_env("REDIS_TLS", False)
REDIS_SSL_CA_CERT = os.getenv("REDIS_SSL_CA_CERT", "")

EODHD_WS_URL = "wss://ws.eodhistoricaldata.com/ws/{market}"
EODHD_WS_TOKEN = os.getenv("EODHD_WS_TOKEN") or os.getenv("EODHD_API_TOKEN", "")
EODHD_WS_MARKETS = tuple(
    m.strip()
    for m in os.getenv("EODHD_WS_MARKETS", "us,eu,crypto,forex").split(",")
    if m.strip()
)

MAX_UPSTREAM_SUBSCRIPTIONS = _int_env("MAX_UPSTREAM_SUBSCRIPTIONS", 550)
RETENTION_SECONDS = _int_env("WS_RETENTION_SECONDS", 24 * 60 * 60)
WS_MAX_RETAINED_PER_MARKET = _int_env("WS_MAX_RETAINED_PER_MARKET", 40)
WS_DEFER_SECONDS = _int_env("WS_DEFER_SECONDS", 300)
STALE_AFTER_SECONDS = _int_env("WS_STALE_SECONDS", 60)

MAX_SYMBOLS_PER_CONNECTION = _int_env("MAX_SYMBOLS_PER_CONNECTION", 250)
MAX_WS_CONNECTIONS_PER_INSTANCE = _int_env("MAX_WS_CONNECTIONS_PER_INSTANCE", 500)
MAX_CONTROL_MESSAGES_PER_SECOND = _int_env("MAX_CONTROL_MESSAGES_PER_SECOND", 10)

WS_RECONNECT_MAX_ATTEMPTS = _int_env("WS_RECONNECT_MAX_ATTEMPTS", 5)
WS_HEALTHY_DWELL_SECONDS = _int_env("WS_HEALTHY_DWELL_SECONDS", 60)
WS_HEARTBEAT_SECONDS = _int_env("WS_HEARTBEAT_SECONDS", 10)
WS_SEND_TIMEOUT_SECONDS = _int_env("WS_SEND_TIMEOUT_SECONDS", 10)
WS_CACHE_MAX_SYMBOLS = _int_env("WS_CACHE_MAX_SYMBOLS", 2000)
WS_INSTANCE_LEASE_SECONDS = _int_env("WS_INSTANCE_LEASE_SECONDS", 60)
WS_REPUBLISH_SECONDS = _int_env("WS_REPUBLISH_SECONDS", 15)
WS_CONNECTION_IDLE_SECONDS = _int_env("WS_CONNECTION_IDLE_SECONDS", 300)
WS_CACHE_SWEEP_SECONDS = _int_env("WS_CACHE_SWEEP_SECONDS", 60)
WORKER_HEALTH_PORT = _int_env("WORKER_HEALTH_PORT", _int_env("PORT", 8080))
WORKER_HEALTH_HOST = os.getenv("WORKER_HEALTH_HOST", "0.0.0.0")

QUOTE_HASH_KEY = "ws:quotes"
SLOTS_SET_KEY = "ws:slots"
REFCOUNT_HASH_KEY = "ws:refcount"
CONTROL_CHANNEL = "ws:control"
INSTANCE_PREFIX = "ws:instance"
FALLBACK_HASH_KEY = "ws:fallback"
HEALTH_HASH_KEY = "ws:health"
INTEREST_PREFIX = "ws:interest"

CLIENTS_SET_KEY = "ws:clients"
CONNECTIONS_SET_KEY = "ws:connections"
SUBSCRIBER_COUNTS_KEY = "ws:subscriber_counts"
INSTRUMENT_STATES_KEY = "ws:instrument_states"
PENDING_REMOVAL_KEY = "ws:pending_removal"
FALLBACK_PRIORITY_KEY = "ws:fallback:priority"


def client_key(client_id: str, part: str) -> str:
    return f"ws:client:{client_id}:{part}"


def connection_key(connection_id: str, part: str) -> str:
    return f"ws:connection:{connection_id}:{part}"


def instrument_key(instrument_id: str, part: str) -> str:
    return f"ws:instrument:{instrument_id}:{part}"


def channel_for(symbol: str) -> str:
    return f"ws:quotes:{symbol.upper()}"


US_QUOTE_MARKET = "us"
EU_QUOTE_MARKET = "eu"
CRYPTO_MARKET = "crypto"
FOREX_MARKET = "forex"

_STRIP_SUFFIXES = (".FOREX", ".CC", ".US")


def market_for(symbol: str) -> str:
    """Route an API symbol to the upstream market that carries it."""
    sym = symbol.upper()
    if sym.endswith(".CC"):
        return CRYPTO_MARKET
    if sym.endswith(".FOREX"):
        return FOREX_MARKET
    if sym.endswith(".US"):
        return US_QUOTE_MARKET
    return EU_QUOTE_MARKET


def to_upstream_symbol(symbol: str) -> str:
    """API symbol -> EODHD websocket symbol."""
    sym = symbol.upper()
    for suffix in _STRIP_SUFFIXES:
        if sym.endswith(suffix):
            return sym[: -len(suffix)]
    return sym


def to_canonical_symbol(upstream_symbol: str, market: str) -> str:
    """EODHD websocket symbol -> API symbol for the sending market."""
    sym = upstream_symbol.upper()
    if market == CRYPTO_MARKET and not sym.endswith(".CC"):
        return f"{sym}.CC"
    if market == FOREX_MARKET and not sym.endswith(".FOREX"):
        return f"{sym}.FOREX"
    if market == US_QUOTE_MARKET and "." not in sym:
        return f"{sym}.US"
    return sym
