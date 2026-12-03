import asyncio, json, statistics, time, urllib.request
import websockets

def env(p=".env"):
    o = {}
    for line in open(p):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1); o[k] = v
    return o

E = env()
KEY = E["API_KEY"]
ADMIN = E["ADMIN_API_KEYS"].split(":")[0]
BASE = "https://ohlcv-api-uat-2r464mi4sq-nw.a.run.app"
WSURL = f"wss://ohlcv-api-uat-2r464mi4sq-nw.a.run.app/ws/?api_key={KEY}"

SYMBOLS = ["AAPL.US", "MSFT.US", "NVDA.US", "GOOGL.US", "AMZN.US",
           "EURUSD.FOREX", "GBPUSD.FOREX", "USDJPY.FOREX",
           "BTC-USD.CC", "ETH-USD.CC", "AZN.LSE", "GSK.LSE"]

def admin(path, timeout=30):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": ADMIN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def health_latency():
    t = time.time()
    req = urllib.request.Request(BASE + "/health")
    with urllib.request.urlopen(req, timeout=30) as r:
        json.load(r)
    return time.time() - t

async def connect(retries=4):
    for i in range(retries):
        try:
            return await websockets.connect(WSURL, open_timeout=30, ping_interval=None, max_queue=64)
        except Exception:
            if i == retries - 1:
                raise
            await asyncio.sleep(2)

async def sub(ws, syms, timeout=30):
    await ws.send(json.dumps({"action": "subscribe", "symbols": syms}))
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if m.get("type") in ("subscribed", "error"):
            return m

async def reader(ws, seconds, stats):
    end = time.time() + seconds
    while time.time() < end:
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        except asyncio.TimeoutError:
            continue
        except Exception:
            stats["errors"] += 1
            return
        if m.get("type") == "quotes":
            stats["frames"] += 1
            stats["ticks"] += len(m.get("data") or [])
        elif m.get("type") == "error":
            stats["server_errors"] += 1

async def scenario_concurrency(n=30, seconds=30):
    print(f"\n=== A. Concurrency: {n} clients, {seconds}s ===")
    stats = {"frames": 0, "ticks": 0, "errors": 0, "server_errors": 0}
    t0 = time.time()
    sockets = await asyncio.gather(*[connect() for _ in range(n)])
    connect_s = time.time() - t0
    syms_per = [SYMBOLS[i % len(SYMBOLS)] for i in range(n)]
    acks = await asyncio.gather(*[sub(ws, [s]) for ws, s in zip(sockets, syms_per)])
    bad = [a for a in acks if a.get("type") != "subscribed"]
    print(f"  connected {len(sockets)} in {connect_s:.1f}s | acks ok={len(acks)-len(bad)} bad={len(bad)}")
    lat = []
    lat.append(health_latency())
    await asyncio.gather(*[reader(ws, seconds, stats) for ws in sockets])
    lat.append(health_latency())
    for ws in sockets:
        try: await ws.close()
        except Exception: pass
    print(f"  frames={stats['frames']} ticks={stats['ticks']} read_errors={stats['errors']} server_errors={stats['server_errors']}")
    print(f"  /health latency during load: {lat[1]:.2f}s")
    return stats

async def scenario_slow_consumer():
    print("\n=== B. Slow consumer: 1 idle reader + 1 active reader ===")
    slow = await connect(); await sub(slow, ["AAPL.US"])
    fast = await connect(); await sub(fast, ["AAPL.US"])
    stats = {"frames": 0, "ticks": 0, "errors": 0, "server_errors": 0}
    task = asyncio.create_task(reader(fast, 20, stats))
    await asyncio.sleep(22)
    await task
    print(f"  active reader got {stats['frames']} frames / {stats['ticks']} ticks (idle peer connected)")
    print(f"  /health latency: {health_latency():.2f}s")
    await slow.close(); await fast.close()

async def scenario_churn(rounds=20):
    print(f"\n=== C. Connect/disconnect churn: {rounds} rounds ===")
    errors = 0
    t0 = time.time()
    for i in range(rounds):
        try:
            ws = await connect(retries=2)
            await sub(ws, [SYMBOLS[i % len(SYMBOLS)]], timeout=20)
            await ws.close()
        except Exception:
            errors += 1
    print(f"  {rounds} cycles in {time.time()-t0:.1f}s | failures={errors}")
    print(f"  /health latency after churn: {health_latency():.2f}s")

async def scenario_monitoring_accuracy(n=10):
    print(f"\n=== D. Monitoring accuracy with {n} clients on 1 symbol ===")
    before = admin("/admin/ws/overview")
    sockets = [await connect() for _ in range(n)]
    for ws in sockets:
        await sub(ws, ["TSLA.US"])
    await asyncio.sleep(16)
    inst = admin("/admin/ws/instruments/TSLA.US")
    ov = admin("/admin/ws/overview")
    print(f"  TSLA refs={inst.get('references')} unique_clients={inst.get('unique_clients')} state={inst.get('state')}")
    print(f"  connections +{ov['connections']-before['connections']}  refs +{ov['subscription_references']-before['subscription_references']}")
    subs = admin("/health")["worker"]["markets"]["us"]["subscriptions"]
    print(f"  upstream us subs={subs} (expect +1 for TSLA)")
    for ws in sockets:
        await ws.close()
    await asyncio.sleep(5)
    after = admin("/admin/ws/overview")
    print(f"  after disconnect: connections {after['connections']} refs {after['subscription_references']}")

async def main():
    print("baseline health:", admin("/health")["status"])
    await scenario_concurrency()
    await scenario_slow_consumer()
    await scenario_churn()
    await scenario_monitoring_accuracy()
    print("\nfinal health:", admin("/health")["status"])

asyncio.run(asyncio.wait_for(main(), timeout=600))
