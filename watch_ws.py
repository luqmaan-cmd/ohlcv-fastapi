"""Live WebSocket monitoring dashboard for a deployed environment.

Polls the admin analytics endpoints and redraws in place, so you can watch
clients, connections and upstream capacity change while you open and close
WebSocket subscriptions.

Usage:
    python watch_ws.py                      # UAT, 2s refresh
    python watch_ws.py --interval 1
    python watch_ws.py --base https://host --key admin-...
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app"


def load_env(path=".env"):
    values = {}
    if not os.path.exists(path):
        return values
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def fetch(base, path, key, timeout=10):
    req = urllib.request.Request(base + path, headers={"X-API-Key": key})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def fetch_public(base, path, timeout=10):
    with urllib.request.urlopen(urllib.request.Request(base + path), timeout=timeout) as resp:
        return json.load(resp)


def clear():
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def bar(used, limit, width=40):
    filled = 0 if not limit else int(round(width * used / limit))
    filled = max(0, min(width, filled))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def render(base, key, previous):
    health = fetch_public(base, "/health")
    overview = fetch(base, "/admin/ws/overview", key)
    capacity = fetch(base, "/admin/ws/capacity", key)
    connections = fetch(base, "/admin/ws/connections", key)
    instruments = fetch(base, "/admin/ws/instruments?limit=10", key)

    lines = []
    lines.append(f"  {base}")
    lines.append(f"  {time.strftime('%H:%M:%S')}   health={health.get('status')}  "
                 f"redis={health.get('redis')}  worker_age={health['worker'].get('age_s')}s")

    markets = health.get("worker", {}).get("markets", {})
    upstream = {m: int(v.get("subscriptions") or 0) for m, v in markets.items()}
    lines.append("")
    lines.append("  upstream markets")
    for market, info in markets.items():
        lines.append(f"    {market:10} {info.get('status','?'):9} subs={upstream[market]}")

    used = capacity.get("occupied", 0)
    limit = capacity.get("limit", 0)
    lines.append("")
    lines.append(f"  capacity  {bar(used, limit)}  {used}/{limit}  "
                 f"retained={capacity.get('retained', 0)} "
                 f"fallback={capacity.get('fallback', 0)}")

    lines.append("")
    lines.append("  clients / connections")
    lines.append(f"    clients={overview.get('clients', 0)}  "
                 f"connections={overview.get('connections', 0)}  "
                 f"references={overview.get('subscription_references', 0)}  "
                 f"instruments={overview.get('unique_instruments', 0)}")

    states = overview.get("states") or {}
    if states:
        lines.append("    states: " + "  ".join(f"{k}={v}" for k, v in sorted(states.items())))

    rows = instruments.get("data", [])
    if rows:
        lines.append("")
        lines.append("  live instruments (actively subscribed)")
        lines.append(f"    {'symbol':14} {'refs':>5} {'clients':>8}  state")
        for row in rows:
            lines.append(f"    {row.get('symbol',''):14} {row.get('references',0):>5} "
                         f"{row.get('clients',0):>8}  {row.get('state','')}")

    conns = connections.get("data", [])
    if conns:
        lines.append("")
        lines.append("  active connections")
        for row in conns[:8]:
            lines.append(f"    {(row.get('client_id') or '-')[:12]:12} "
                         f"{(row.get('connection_id') or '')[:8]:8} "
                         f"symbols={row.get('symbols',0)}")

    snapshot = (overview.get("clients"), overview.get("connections"),
                overview.get("subscription_references"), used)
    if previous:
        deltas = [b - a for a, b in zip(previous, snapshot)]
        lines.append("")
        lines.append(f"  change since last refresh: clients {deltas[0]:+d}  "
                     f"connections {deltas[1]:+d}  refs {deltas[2]:+d}  "
                     f"occupied {deltas[3]:+d}")

    clear()
    print("\n".join(lines))
    return snapshot


def main():
    env = load_env()
    admin = env.get("ADMIN_API_KEYS", "").split(":")[0]

    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--key", default=admin)
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()

    if not args.key:
        print("No admin key. Set ADMIN_API_KEYS in .env or pass --key.")
        return 1

    previous = None
    try:
        while True:
            try:
                previous = render(args.base, args.key, previous)
            except urllib.error.HTTPError as exc:
                clear()
                print(f"{time.strftime('%H:%M:%S')}  HTTP {exc.code} - check the admin key")
            except Exception as exc:
                clear()
                print(f"{time.strftime('%H:%M:%S')}  error: {type(exc).__name__}: {exc}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
