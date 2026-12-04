"""Read-only HUD extras: Jarvis service health, home-city weather, /static and /api/net (country-level flows).

Both handlers are sync, so Starlette runs them in its threadpool; each keeps a lock and a small cache.
Stdlib only (plus Starlette for the route objects).
"""
import hashlib
import http.client
import ipaddress
import json
import math
import os
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from array import array
from base64 import b64encode
from bisect import bisect_right
from pathlib import Path

from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent

SERVICES = ("jarvis-mcp", "jarvis-hud", "jarvis-alerts.timer", "cloudflared")
ERROR_LOG = "/home/jarvis/work/logs/jarvis-errors.log"
HEALTH_TTL = 10

from local_cfg import C as _C, CITY, DOMAIN  # noqa: E402
WEATHER_URL = (f"https://api.open-meteo.com/v1/forecast?latitude={_C['lat']}&longitude={_C['lon']}"
               "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
               "&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto")
WEATHER_TTL = 600
WEATHER_TIMEOUT = 4
WEATHER_RETRY = 60

# WMO weather codes, as Open-Meteo documents them
WMO = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Freezing fog",
       51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
       61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
       71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Rain showers", 81: "Rain showers",
       82: "Heavy showers", 85: "Snow showers", 86: "Snow showers", 95: "Thunderstorm", 96: "Thunderstorm, hail",
       99: "Thunderstorm, hail"}

_health_lock = threading.Lock()
_health = {"t": 0.0, "services": {}}
_weather_lock = threading.Lock()
_weather = {"t": 0.0, "last": None}


def service_state(unit: str) -> str:
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def errors_today(path: str = ERROR_LOG, today: str | None = None):
    """Count today's '===== YYYY-MM-DD ...' headers (same rule as the command center's collect.errors())."""
    today = today or time.strftime("%Y-%m-%d")
    try:
        with open(path, errors="ignore") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return 0
    except Exception:
        return None
    return sum(1 for line in lines if line.startswith("===== ") and line[6:16] == today)


def health() -> dict:
    with _health_lock:
        if time.time() - _health["t"] > HEALTH_TTL:
            _health.update(t=time.time(), services={u: service_state(u) for u in SERVICES})
        services = dict(_health["services"])
    return {"services": services, "errors_today": errors_today()}


def fetch_weather() -> dict:
    with urllib.request.urlopen(WEATHER_URL, timeout=WEATHER_TIMEOUT) as r:
        cur = json.loads(r.read())["current"]
    code = int(cur["weather_code"])
    return {"ok": True, "temp_f": cur["temperature_2m"], "feels_f": cur["apparent_temperature"],
            "humidity": cur["relative_humidity_2m"], "wind_mph": cur["wind_speed_10m"], "code": code,
            "label": WMO.get(code, "Unknown"), "updated": cur.get("time")}


NWS_URL = f"https://api.weather.gov/stations/{_C['nws_station']}/observations/latest"


def fetch_weather_nws() -> dict:
    req = urllib.request.Request(NWS_URL, headers={"User-Agent": f"jarvis-hud ({DOMAIN})", "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:
        p = json.loads(r.read())["properties"]
    c2f = lambda v: None if v is None else round(v * 9 / 5 + 32, 1)
    t = c2f(p["temperature"]["value"])
    if t is None:
        raise ValueError("nws: no temperature")
    feels = c2f((p.get("heatIndex") or {}).get("value")) or c2f((p.get("windChill") or {}).get("value")) or t
    hum = (p.get("relativeHumidity") or {}).get("value")
    wind = (p.get("windSpeed") or {}).get("value")
    return {"ok": True, "temp_f": t, "feels_f": feels,
            "humidity": None if hum is None else round(hum), "wind_mph": None if wind is None else round(wind * 0.621371, 1),
            "code": -1, "label": p.get("textDescription") or "Unknown", "updated": p.get("timestamp"), "source": "NWS"}


def fetch_weather_any() -> dict:
    try:
        return fetch_weather()
    except Exception:
        return fetch_weather_nws()


def weather() -> dict:
    with _weather_lock:
        if time.time() - _weather["t"] > WEATHER_TTL:
            try:
                _weather["last"] = fetch_weather_any()
                _weather["t"] = time.time()
            except Exception:
                if _weather["last"] is not None:
                    _weather["last"] = {**_weather["last"], "ok": False, "stale": True}
                _weather["t"] = time.time() - WEATHER_TTL + WEATHER_RETRY  # retry a failure sooner than the TTL
        return dict(_weather["last"]) if _weather["last"] else {"ok": False}


def health_route(req):
    return JSONResponse(health())


def weather_route(req):
    return JSONResponse({**weather(), "city": CITY})


# ---------------------------------------------------------------- /api/lab
LAB_NODES = (("pve1", _C["pve1"]), ("pve2", _C["pve2"]))
_lab = {"t": 0.0, "last": None, "cpu": None}
_lab_lock = threading.Lock()


def _tcp_ms(ip, port=8006, timeout=0.6):
    import socket
    t = time.time()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return round((time.time() - t) * 1000, 1)
    except OSError:
        return None


def _pve_resources():
    tid, sec = os.environ.get("PVE_TOKEN_ID"), os.environ.get("PVE_TOKEN_SECRET")
    if not tid or not sec:
        return None
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    for ip in (_C["pve1"], _C["pve2"]):
        try:
            req = urllib.request.Request(f"https://{ip}:8006/api2/json/cluster/resources",
                                         headers={"Authorization": f"PVEAPIToken={tid}={sec}"})
            with urllib.request.urlopen(req, timeout=3, context=ctx) as r:
                return json.loads(r.read())["data"]
        except Exception:
            continue
    return None


def lab() -> dict:
    with _lab_lock:
        if _lab["last"] and time.time() - _lab["t"] < 4:
            return _lab["last"]
        with open("/proc/stat") as f:
            v = list(map(int, f.readline().split()[1:]))
        tot, idle = sum(v), v[3] + v[4]
        prev, _lab["cpu"] = _lab["cpu"], (tot, idle)
        cpu = round(100 * (1 - (idle - prev[1]) / (tot - prev[0])), 1) if prev and tot > prev[0] else None
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, val = line.split(":", 1)
                mem[k] = int(val.split()[0])
        st = os.statvfs("/")
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        nodes = []
        for name, ip in LAB_NODES:
            ms = _tcp_ms(ip)
            nodes.append({"name": name, "ip": ip, "online": ms is not None, "ms": ms})
        res = _pve_resources()
        if res:
            pct = lambda u, m: round(100 * u / m, 1) if m else None
            for n in nodes:
                r = next((x for x in res if x.get("type") == "node" and x.get("node") == n["name"]), None)
                if r:
                    n.update({"cpu": round(100 * r.get("cpu", 0), 1), "cpus": r.get("maxcpu"),
                              "mem": pct(r.get("mem", 0), r.get("maxmem")), "mem_total_gb": round(r.get("maxmem", 0) / 2**30, 1),
                              "disk": pct(r.get("disk", 0), r.get("maxdisk")), "uptime_s": r.get("uptime"), "status": r.get("status")})
                n["vms"] = [{"name": x.get("name"), "id": x.get("vmid"), "status": x.get("status")}
                            for x in res if x.get("type") in ("qemu", "lxc") and x.get("node") == n["name"]]
        vm = {"name": "jarvis", "ip": _C["vm"], "online": True, "cpu": cpu,
              "mem": round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1),
              "mem_total_gb": round(mem["MemTotal"] / 1048576, 1),
              "disk": round(100 * (1 - st.f_bavail / st.f_blocks), 1),
              "uptime_s": int(up), "load": round(os.getloadavg()[0], 2), "cpus": os.cpu_count()}
        _lab["last"] = {"nodes": nodes, "vm": vm, "services": health()["services"]}
        _lab["t"] = time.time()
        return _lab["last"]


def lab_route(req):
    return JSONResponse(lab(), headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- /api/net

GEO_DIR = HERE / "data" / "geoip"
MAP_FILE = HERE / "static" / "data" / "sa_map.json"
NET_TTL = 5
MAX_FLOWS = 12
ROUTER_TIMEOUT = 2      # per socket operation
ROUTER_DEADLINE = 3     # whole router request: connect, TLS, response and body
ROUTER_MAX_BODY = 8 * 2**20
LAN_NET = ipaddress.ip_network(_C["lan"])
ROUTER_ENV = ("MIKROTIK_HOST", "MIKROTIK_USER", "MIKROTIK_PASSWORD", "MIKROTIK_CERT_SHA256")
PROC_TCP = ("/proc/net/tcp", "/proc/net/tcp6")

_net_lock = threading.Lock()
_net = {"t": 0.0, "last": None}
_geo = {}


def log(msg: str):
    print(f"hud_ext: {msg[:200]}", file=sys.stderr)


def global_ip(text: str):
    """ipaddress object if text is a global unicast address (IPv4-mapped IPv6 unwrapped), else None."""
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip if ip.is_global and not ip.is_multicast else None


def _proc_addr(hexaddr: str):
    raw = bytes.fromhex(hexaddr)
    if len(raw) == 4:
        return str(ipaddress.IPv4Address(raw[::-1]))
    # tcp6: four 32-bit words, each in host (little-endian) order
    return str(ipaddress.IPv6Address(b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))))


def parse_proc_tcp(text: str) -> set:
    """Remote global addresses of ESTABLISHED (01) sockets in a /proc/net/tcp{,6} dump, deduplicated."""
    out = set()
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) < 4 or f[3] != "01":
            continue
        try:
            ip = global_ip(_proc_addr(f[2].split(":")[0]))
        except ValueError:
            continue
        if ip is not None:
            out.add(ip)
    return out


def local_conns() -> list:
    ips = set()
    for path in PROC_TCP:
        try:
            with open(path) as fh:
                ips |= parse_proc_tcp(fh.read())
        except OSError:
            pass
    return list(ips)


def _strip_port(addr: str) -> str:
    addr = addr.strip()
    if addr.startswith("["):
        return addr[1:].split("]")[0]
    return addr.rsplit(":", 1)[0] if addr.count(":") == 1 else addr


def router_conns(env) -> list:
    """Destinations of LAN-originated connections from the RouterOS REST API, with a pinned TLS cert.

    Raises on any failure (missing env, bad pin, timeout, bad JSON). Basic auth is only sent after the pin matches.
    """
    host, user, pw, pin = (env.get(k, "") for k in ROUTER_ENV)
    if not (host and user and pw and pin):
        raise LookupError("router env incomplete")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # self-signed router cert; trust comes from the sha256 pin below
    deadline = time.monotonic() + ROUTER_DEADLINE

    def left():
        r = deadline - time.monotonic()
        if r <= 0:
            raise TimeoutError("router deadline")
        return min(r, ROUTER_TIMEOUT)

    conn = http.client.HTTPSConnection(host, timeout=ROUTER_TIMEOUT, context=ctx)
    try:
        conn.connect()
        conn.sock.settimeout(left())
        der = conn.sock.getpeercert(binary_form=True) or b""
        if hashlib.sha256(der).hexdigest() != pin.replace(":", "").strip().lower():
            raise PermissionError("router cert pin mismatch")
        auth = b64encode(f"{user}:{pw}".encode()).decode()
        conn.request("GET", "/rest/ip/firewall/connection?.proplist=dst-address,src-address",
                     headers={"Authorization": "Basic " + auth, "Accept": "application/json"})
        conn.sock.settimeout(left())
        resp = conn.getresponse()
        if resp.status != 200:
            raise ConnectionError(f"router http {resp.status}")
        body = bytearray()
        while True:  # read in chunks so a slow-dripping router cannot exceed the deadline
            conn.sock.settimeout(left())
            chunk = resp.read(65536)
            if not chunk:
                break
            body += chunk
            if len(body) > ROUTER_MAX_BODY:
                raise ValueError("router body too large")
        left()
        rows = json.loads(bytes(body))
    finally:
        conn.close()
    out = []
    for row in rows if isinstance(rows, list) else []:
        try:
            src = ipaddress.ip_address(_strip_port(str(row.get("src-address", ""))))
        except ValueError:
            continue
        dst = global_ip(_strip_port(str(row.get("dst-address", ""))))
        if src in LAN_NET and dst is not None:
            out.append(dst)
    return out


def geo_table():
    """Lazy-load data/geoip/ipv4.bin into (starts, ends, ccs) and centroids.json."""
    if not _geo:
        starts, ends, ccs = array("I"), array("I"), bytearray()
        try:
            raw = (GEO_DIR / "ipv4.bin").read_bytes()
            for s, e, cc in struct.iter_unpack(">II2s", raw):
                starts.append(s)
                ends.append(e)
                ccs += cc
            cents = json.loads((GEO_DIR / "centroids.json").read_text())
        except (OSError, ValueError, struct.error) as e:
            log(f"geoip unavailable: {type(e).__name__}")
            cents = {}
        _geo.update(starts=starts, ends=ends, ccs=bytes(ccs), cents=cents)
    return _geo


def lookup_cc(ip, table=None):
    """Two-letter country code for an IPv4 address, or None (IPv6 and misses are unlocated)."""
    t = table or geo_table()
    if ip.version != 4:
        return None
    n = int(ip)
    i = bisect_right(t["starts"], n) - 1
    if i < 0 or n > t["ends"][i]:
        return None
    return t["ccs"][2 * i:2 * i + 2].decode("ascii")


def beacon():
    try:
        b = json.loads(MAP_FILE.read_text())["beacon"]
        return float(b["lat"]), float(b["lon"])
    except (OSError, ValueError, KeyError, TypeError):
        return _C.get("beacon_lat", _C["lat"]), _C.get("beacon_lon", _C["lon"])


def bearing_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    dlo = lo2 - lo1
    y = math.sin(dlo) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    brg = (math.degrees(math.atan2(y, x)) + 360) % 360
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return round(brg, 1), round(2 * 6371.0 * math.asin(math.sqrt(min(1.0, h))))


def aggregate(ips, source: str) -> dict:
    t = geo_table()
    home = beacon()
    counts, unlocated = {}, 0
    for ip in ips:
        cc = lookup_cc(ip, t)
        if cc and cc in t["cents"]:
            counts[cc] = counts.get(cc, 0) + 1
        else:
            unlocated += 1
    flows = []
    for cc, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_FLOWS]:
        lat, lon, name = t["cents"][cc][:3]
        brg, km = bearing_km(home, (lat, lon))
        flows.append({"cc": cc, "name": str(name), "lat": lat, "lon": lon, "bearing": brg, "km": km, "count": n})
    return {"source": source, "router_link": "online" if source == "router" else "offline",
            "updated": int(time.time()), "total": len(ips), "unlocated": unlocated, "flows": flows}


def net_snapshot(env=None) -> dict:
    env = os.environ if env is None else env
    if all(env.get(k) for k in ROUTER_ENV):
        try:
            return aggregate(router_conns(env), "router")
        except Exception as e:  # never echo the error to the client
            log(f"router link offline: {type(e).__name__}")
    return aggregate(local_conns(), "local")


def net() -> dict:
    """Cached snapshot. Only one caller refreshes at a time; others get the last result (or a local one) at once."""
    last = _net["last"]
    if last is not None and time.time() - _net["t"] <= NET_TTL:
        return last
    if not _net_lock.acquire(blocking=False):  # a refresh (maybe a slow router) is in flight
        return last if last is not None else aggregate(local_conns(), "local")
    try:
        if _net["last"] is None or time.time() - _net["t"] > NET_TTL:
            _net["last"] = net_snapshot()
            _net["t"] = time.time()
        return _net["last"]
    finally:
        _net_lock.release()


def net_route(req):
    return JSONResponse(net(), headers={"Cache-Control": "no-store"})


JOBS = Path.home() / "work" / "jobs"


def _proc_start(pid: int):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _tail(path: Path, n: int = 3) -> list:
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - 4096))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [l.strip()[:200] for l in lines if l.strip()][-n:]


def jobs() -> list:
    """Background jobs started with ~/.local/bin/bgjob, running first, then newest."""
    out = []
    for p in JOBS.glob("*.json"):
        try:
            j = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        log, exit_file = Path(j["log"]), p.with_suffix(".exit")
        if _proc_start(j["pid"]) == j.get("pstart"):
            status, end = "running", time.time()
        else:
            code = exit_file.read_text().strip() if exit_file.exists() else None
            status = "done" if code == "0" else f"failed ({code})" if code else "ended"
            end = log.stat().st_mtime if log.exists() else j["started"]
        out.append({"name": j["name"], "status": status, "started": j["started"],
                    "elapsed_s": int(end - j["started"]), "tail": _tail(log)})
    return sorted(out, key=lambda j: (j["status"] != "running", -j["started"]))[:6]


def jobs_route(req):
    return JSONResponse({"jobs": jobs()}, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- /api/learning
DATA = Path.home() / "work" / "data"


def learning(now=None, rows=None, memory=None, days=14) -> dict:
    """Alert decisions made alone (local memory) vs by asking a free model, the daily judge-call rate,
    and the newest labels the memory learned (autonomy.py writes college.jsonl and embed_memory.json)."""
    now = now or time.time()
    if rows is None:
        try:
            rows = [json.loads(l) for l in (DATA / "college.jsonl").read_text().splitlines() if '"judge"' in l]
        except (OSError, ValueError):
            rows = []
    if memory is None:
        try:
            memory = json.loads((DATA / "embed_memory.json").read_text())
        except (OSError, ValueError):
            memory = {}
    rows = [r for r in rows if r.get("cap") == "judge"]
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)) - (days - 1) * 86400  # midnight, days-1 ago
    per = [{"n": 0, "model": 0} for _ in range(days)]
    for r in rows:
        i = int((r.get("t", 0) - day0) // 86400)
        if 0 <= i < days:
            per[i]["n"] += 1
            per[i]["model"] += r.get("by") == "model"
    ex = memory.get("ex", [])
    return {"alone": sum(r.get("by") == "local" for r in rows), "model": sum(r.get("by") == "model" for r in rows),
            "days": per, "examples": len(ex), "taps": memory.get("taps", 0),
            "labels": [{k: e.get(k) for k in ("t", "y", "src", "x")} for e in ex[-5:][::-1]]}


def learning_route(req):
    return JSONResponse(learning(), headers={"Cache-Control": "no-store"})


ROUTES = [Route("/api/health", health_route), Route("/api/learning", learning_route), Route("/api/weather", weather_route), Route("/api/net", net_route), Route("/api/lab", lab_route), Route("/api/jobs", jobs_route),
          Mount("/static", StaticFiles(directory=HERE / "static", check_dir=False), name="static")]


if __name__ == "__main__":  # self-check: venv/bin/python hud_ext.py (reads nothing from disk)
    now = time.mktime((2026, 12, 4, 15, 0, 0, 0, 0, -1))
    R = [{"t": now - 3600, "cap": "judge", "by": "model"}, {"t": now - 60, "cap": "judge", "by": "local"},
         {"t": now - 86400, "cap": "judge", "by": "model"}, {"t": now - 30 * 86400, "cap": "judge", "by": "local"},
         {"t": now, "cap": "job", "by": "model"}]
    M = {"taps": 2, "ex": [{"t": 1, "y": 1, "src": "tap", "x": "a", "v": [1]}, {"t": 2, "y": 0, "src": "judge", "x": "b", "v": [1]}]}
    d = learning(now, R, M)
    assert (d["alone"], d["model"], d["examples"], d["taps"]) == (2, 2, 2, 2), d
    assert d["days"][-1] == {"n": 2, "model": 1} and d["days"][-2] == {"n": 1, "model": 1} and len(d["days"]) == 14
    assert d["labels"][0] == {"t": 2, "y": 0, "src": "judge", "x": "b"} and "v" not in d["labels"][1]
    assert learning(now, [], {})["days"][0] == {"n": 0, "model": 0}
    print("hud_ext self-check ok")
