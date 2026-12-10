"""Jarvis HUD: live view of missions, agent activity, the PC screen and lab health.

Served on 127.0.0.1:8770. From the internet it is reached only through the Cloudflare Tunnel at hud.<domain>,
where Cloudflare Access logs the user in; every tunnelled request must carry a valid Access JWT (checked here too).
Requests without a Cloudflare header come from the VM itself (or an SSH port-forward) and are allowed.
"""
import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import jwt
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

import hud_ext
import tasks

MISSIONS = Path("/home/jarvis/missions")
HERE = Path(__file__).parent
TOKEN = os.environ["JARVIS_TOKEN"]
PCS = {"lenovo": (8766, os.environ.get("JARVIS_PC_TOKEN", "")),  # same table as server.py
       "victus": (8767, os.environ.get("JARVIS_PC_TOKEN_VICTUS", ""))}
TEAM = os.environ.get("HUD_ACCESS_TEAM", "")
AUD = os.environ.get("HUD_ACCESS_AUD", "")
JWKS = jwt.PyJWKClient(f"https://{TEAM}.cloudflareaccess.com/cdn-cgi/access/certs") if TEAM else None


def authorized(req: Request) -> bool:
    if "cf-connecting-ip" not in req.headers:
        return True  # local: on the VM or through an SSH port-forward
    if not (JWKS and AUD):
        return False  # fail closed until Cloudflare Access is configured
    tok = req.headers.get("cf-access-jwt-assertion") or req.cookies.get("CF_Authorization", "")
    try:
        key = JWKS.get_signing_key_from_jwt(tok).key
        jwt.decode(tok, key, algorithms=["RS256"], audience=AUD, issuer=f"https://{TEAM}.cloudflareaccess.com")
        return True
    except Exception:
        return False


def mcp_tool(name: str, args: dict) -> str:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    req = urllib.request.Request(
        "http://127.0.0.1:8765/mcp", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read())["result"]
    return "\n".join(c.get("text", "") for c in res.get("content", []))


def pc(path: str, payload: dict, timeout: float = 15, which: str = "lenovo"):
    port, token = PCS[which]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}" + path, data=json.dumps(payload).encode(), method="POST",
        headers={"Host": f"localhost:{port}", "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def pick(req) -> str:
    """The PC a request is about: ?pc=lenovo|victus (default lenovo)."""
    which = req.query_params.get("pc", "lenovo")
    if which not in PCS:
        raise ValueError("unknown pc")
    return which


_pc_cache = {}  # pc -> (checked_at, online)


def pc_online(which: str = "lenovo") -> bool:
    t, on = _pc_cache.get(which, (0.0, False))
    if time.time() - t > 10:
        try:
            on = bool(pc("/ping", {}, timeout=3, which=which).get("ok"))
        except Exception:
            on = False
        _pc_cache[which] = (time.time(), on)
    return on


def system() -> dict:
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0])
    du = shutil.disk_usage("/")
    load = Path("/proc/loadavg").read_text().split()[:3]
    up = float(Path("/proc/uptime").read_text().split()[0])
    return {
        "load": load, "cpus": os.cpu_count(),
        "mem_used_pct": round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"])),
        "disk_used_pct": round(100 * du.used / du.total), "uptime_h": round(up / 3600, 1),
    }


from local_cfg import CITY, DOMAIN, LAB, OWNER  # noqa: E402
LAB_HOSTS = LAB
_lab = {"t": 0.0, "data": {}}


def probe(host: str, port: int):
    """TCP connect time in ms, or None if unreachable."""
    t = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return round((time.perf_counter() - t) * 1000, 1)
    except OSError:
        return None


def lab() -> dict:
    if time.time() - _lab["t"] > 10:
        d = {k: probe(*v) for k, v in LAB_HOSTS.items()}
        d["tunnel"] = subprocess.run(["systemctl", "is-active", "--quiet", "cloudflared"]).returncode == 0
        _lab.update(t=time.time(), data=d)
    return _lab["data"]


CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'")


async def index(req):
    page = (HERE / "hud.html").read_text().replace("{{OWNER}}", OWNER).replace("{{CITY}}", CITY)
    return Response(page, media_type="text/html", headers={"Content-Security-Policy": CSP})


def state(req):  # sync: Starlette runs it in a thread, so the network probes don't block the loop
    ms = []
    for p in sorted(MISSIONS.glob("*/mission.json"), reverse=True)[:25]:
        m = json.loads(p.read_text())
        ms.append({k: m.get(k) for k in ("id", "name", "goal", "status", "stage", "created", "started",
                                          "finished", "cost_usd", "turns", "actions", "max_actions", "stop_reason")})
    today = time.strftime("%Y%m%d")
    spent = sum((m.get("cost_usd") or 0) for m in ms if m["id"].startswith(today))
    return JSONResponse({"missions": ms, "system": system(), "pc_online": pc_online(), "pcs": {n: pc_online(n) for n in PCS}, "today_cost_usd": spent,
                         "pending": pending_plugins(), "facts": pending_facts(), "lab": lab(), "heal": last_heal(), "now": time.time(),
                         "killswitch": json.loads(KILL.read_text()) if KILL.exists() else None,
                         "incidents": [{k: i[k] for k in ("id", "what", "unit", "created", "status")}
                                       for i in incidents() if i["status"] in ("open", "investigating")]})


def last_heal():
    f = Path("/var/lib/jarvis-alerts/heal.jsonl")
    lines = f.read_text().splitlines()[-1:] if f.exists() else []
    return json.loads(lines[0]) if lines else None


async def feed(req):
    mid = req.query_params.get("id", "")
    after = int(req.query_params.get("after", "0"))
    f = MISSIONS / Path(mid).name / "feed.jsonl"
    lines = f.read_text().splitlines() if f.exists() else []
    return JSONResponse({"items": [json.loads(x) for x in lines[after:after + 500]], "next": min(len(lines), after + 500)})


async def report(req):
    mid = Path(req.query_params.get("id", "")).name
    f = MISSIONS / mid / "workspace" / "REPORT.md"
    return JSONResponse({"text": f.read_text() if f.exists() else ""})


async def screen(req):
    try:
        r = pc("/screenshot", {"width": 960}, which=pick(req))
        import base64
        return Response(base64.b64decode(r["image_b64"]), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=503)


PLUGINS = Path("/opt/jarvis-mcp/plugins")


def plugin_file(name: str) -> Path:
    if not (re.fullmatch(r"[a-z0-9_]{1,40}\.py", name) or re.fullmatch(r"heal_[a-z0-9_-]{1,40}\.sh", name)):
        raise ValueError("bad plugin name")
    return PLUGINS / "pending" / name


def pending_plugins() -> list[dict]:
    files = [*(PLUGINS / "pending").glob("*.py"), *(PLUGINS / "pending").glob("heal_*.sh")]
    return [{"name": f.name, "bytes": f.stat().st_size, "modified": f.stat().st_mtime} for f in sorted(files)]


FACTS_PENDING = Path("/home/jarvis/work/glasses/pending_facts.json")  # written by server.py _remember
FACTS_MEMORY = Path("/home/jarvis/work/glasses/memory.json")  # what the glasses chat actually uses


def _facts(path: Path) -> list:
    try:
        return list(json.loads(path.read_text()))
    except (OSError, ValueError):
        return []


def pending_facts() -> list[dict]:
    return [{"fact": f} for f in _facts(FACTS_PENDING)]


def fact_action(kind: str, fact: str) -> str:
    """Approve (fact_ok: move into memory.json, newest 60) or discard (fact_no) one pending glasses fact."""
    # shortcut: no file lock with server.py; a fact proposed in the same few ms as a click can be dropped. Lock if that shows up.
    pending = _facts(FACTS_PENDING)
    if fact not in pending:
        raise ValueError("no such pending fact")
    FACTS_PENDING.write_text(json.dumps([f for f in pending if f != fact], indent=1))
    if kind == "fact_no":
        return f"Discarded: {fact}"
    memory = [f for f in _facts(FACTS_MEMORY) if f.lower() != fact.lower()] + [fact]
    FACTS_MEMORY.write_text(json.dumps(memory[-60:], indent=1))
    return f"Saved for the glasses chat: {fact}"


INCIDENTS = Path("/var/lib/jarvis-alerts/incidents.json")
KILL = Path("/var/lib/jarvis/killswitch")
HEALTH_CHECK = {"jarvis-mcp": "POST http://127.0.0.1:8765/mcp answers 401",
                "jarvis-hud": "GET http://127.0.0.1:8770/api/state answers 200",
                "cloudflared": f"POST https://jarvis.{DOMAIN}/mcp answers a 4xx from the Jarvis app (not 502/530)"}
REPAIR_GOAL = """REPAIR MISSION. Tier-1 self-healing gave up on {what} (systemd unit {unit}) after repeated restarts.
Recent log lines:
{log}

Find the root cause and fix it on this VM with the smallest change. You may restart or reconfigure {unit} and install
packages. Do not change other services, the router, Proxmox, or values in /etc/jarvis-mcp.env.
Healthy means: {check}. Verify that before finishing.
Then write a heal rule for next time: a bash script at /opt/jarvis-mcp/plugins/pending/heal_{unit}.sh that applies the
same fix idempotently, exits 0, and starts with a comment explaining the cause. Do not install it: the human approves
it in the HUD, after which tier 1 runs it automatically.
Team: skip architect and ops. builder diagnoses and fixes, tester verifies the health check, security reviews the heal
rule. REPORT.md: cause, fix, verification, and the heal rule."""


def incidents() -> list[dict]:
    return json.loads(INCIDENTS.read_text()) if INCIDENTS.exists() else []


def incident_action(kind: str, iid: str) -> str:
    items = incidents()
    inc = next((i for i in items if i["id"] == iid), None)
    if not inc:
        raise ValueError("no such incident")
    if kind == "dismiss":
        inc["status"] = "dismissed"
        text = f"Dismissed {inc['what']}"
    else:
        goal = REPAIR_GOAL.format(what=inc["what"], unit=inc["unit"], log=inc["log"][-3000:],
                                  check=HEALTH_CHECK.get(inc["unit"], "the service answers requests"))
        text = mcp_tool("mission_start", {"goal": goal, "name": f"Repair: {inc['what']}", "max_actions": 40})
        if text.startswith("Mission"):
            inc.update(status="investigating", mission=text.split()[1])
    INCIDENTS.write_text(json.dumps(items, indent=2))
    return text


async def plugin(req):
    try:
        return JSONResponse({"code": plugin_file(req.query_params.get("name", "")).read_text()})
    except (ValueError, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=404)


def approve(name: str) -> str:
    src = plugin_file(name)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    manifest = PLUGINS / "approved.json"
    approved = json.loads(manifest.read_text()) if manifest.exists() else {}
    approved[name] = digest
    tmp = Path("/tmp/jarvis-approved.json")
    tmp.write_text(json.dumps(approved, indent=2))
    # active/ and the manifest are root-owned; the HUD (user jarvis) installs them via sudo
    for cmd in (["install", "-m", "644", str(src), str(PLUGINS / "active" / name)],
                ["install", "-m", "644", str(tmp), str(manifest)],
                ["rm", "-f", str(src)],
                ["systemctl", "restart", "jarvis-mcp"]):
        subprocess.run(["sudo", *cmd], check=True)
    return f"Approved {name}. It is live in new Claude conversations."


async def action(req):
    if req.headers.get("x-hud") != "1":  # blocks cross-site form posts
        return JSONResponse({"error": "bad request"}, status_code=400)
    body = await req.json()
    kind = req.path_params["kind"]
    if kind == "approve":
        return JSONResponse({"text": approve(body["name"])})
    if kind == "reject":
        subprocess.run(["sudo", "rm", "-f", str(plugin_file(body["name"]))], check=True)
        return JSONResponse({"text": f"Rejected {body['name']}"})
    if kind in ("fact_ok", "fact_no"):
        try:
            return JSONResponse({"text": fact_action(kind, str(body["fact"]))})
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
    if kind == "start":
        return JSONResponse({"text": mcp_tool("mission_start", {"goal": body["goal"], "name": body.get("name", "")})})
    if kind == "kill":
        return JSONResponse({"text": mcp_tool("stop_everything", {"reason": "HUD button"})})
    if kind == "resume":
        KILL.unlink(missing_ok=True)
        return JSONResponse({"text": "Resumed. Missions and PC control are back on."})
    if kind in ("investigate", "dismiss"):
        return JSONResponse({"text": incident_action(kind, body["id"])})
    if kind == "forge":
        return JSONResponse({"text": mcp_tool("forge_tool", {"name": body["name"], "what_it_does": body["what"]})})
    if kind == "stop":
        return JSONResponse({"text": mcp_tool("mission_stop", {"mission_id": body["id"]})})
    return JSONResponse({"error": "unknown action"}, status_code=404)


# ---- Remote control (you driving the PC from the browser; no Claude involved, so no tokens) ----
from starlette.concurrency import run_in_threadpool


async def remote_page(req):
    return FileResponse(HERE / "remote.html", headers={"Cache-Control": "no-store"})


def rshot(req):
    try:
        w = max(480, min(1920, int(req.query_params.get("w", "1280"))))
    except ValueError:
        w = 1280
    try:
        r = pc("/screenshot", {"width": w}, which=pick(req))
        import base64
        return Response(base64.b64decode(r["image_b64"]), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=503)


async def remote_input(req):
    if req.headers.get("x-hud") != "1":  # blocks cross-site form posts
        return JSONResponse({"error": "bad request"}, status_code=400)
    kind = req.path_params["kind"]
    try:
        b = await req.json()
        if kind == "click":
            btn = b.get("button", "left")
            payload = {"x": int(b["x"]), "y": int(b["y"]), "w": int(b["w"]),
                       "button": btn if btn in ("left", "right", "middle") else "left",
                       "clicks": max(1, min(3, int(b.get("clicks", 1))))}
        elif kind == "scroll":
            payload = {"x": int(b["x"]), "y": int(b["y"]), "w": int(b["w"]), "amount": max(-20, min(20, int(b["amount"])))}
        elif kind == "type":
            payload = {"text": str(b["text"])[:2000]}
        elif kind == "key":
            payload = {"keys": str(b["keys"])[:40]}
        else:
            return JSONResponse({"error": "unknown input"}, status_code=404)
        r = await run_in_threadpool(pc, "/" + kind, payload, 15, pick(req))
        if isinstance(r, dict) and "error" in r:
            return JSONResponse({"error": str(r["error"])[:200]}, status_code=502)
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=503)


async def card_route(req):
    """GET: one-button confirm page (phone push opens it); POST: answer the card (idempotent)."""
    verb = req.path_params["verb"]
    try:
        cid = int(req.path_params["cid"])
    except ValueError:
        return JSONResponse({"error": "bad card id"}, status_code=400)
    if verb not in ("approve", "decline"):
        return JSONResponse({"error": "bad action"}, status_code=400)
    con = tasks.connect()
    c = tasks._row(con, "cards", cid)
    if not c:
        return JSONResponse({"error": "no such card"}, status_code=404)
    if req.method == "GET":
        import html
        msg = (f"<form method=post><p>{html.escape(c['action'])}: {html.escape(c['why'] or '')}</p>"
               f"<button style='font-size:2em'>{verb.title()}</button></form>" if c["status"] == "pending"
               else f"<p>Card already {c['status']}.</p>")
        return Response(f"<!doctype html><meta name=viewport content='width=device-width'>{msg}"
                        f"<p><a href='/'>HUD</a></p>", media_type="text/html")
    origin = req.headers.get("origin")
    if origin and origin.split("//")[-1] != req.headers.get("host"):
        return JSONResponse({"error": "cross-site"}, status_code=403)
    if c["status"] == "pending":
        c = tasks.card_answer(con, cid, "approved" if verb == "approve" else "declined")
    if "text/html" in req.headers.get("accept", ""):
        return Response(f"<!doctype html><meta name=viewport content='width=device-width'><p>Card {c['status']}."
                        f"</p><p><a href='/'>HUD</a></p>", media_type="text/html")
    return JSONResponse({"id": cid, "status": c["status"]})


async def feed_sse(req):
    """Server-Sent Events: every event after ?after= (or the browser's Last-Event-ID), then live ones."""
    try:
        after = int(req.headers.get("last-event-id") or req.query_params.get("after") or 0)
    except ValueError:
        return JSONResponse({"error": "bad after"}, status_code=400)

    async def gen():
        nonlocal after
        con, quiet = tasks.connect(), 0.0
        while not await req.is_disconnected():
            tasks.expire_due(con)
            evs = tasks.events_after(con, after)
            for e in evs:
                after = e["id"]
                yield f"id: {e['id']}\nevent: {e['kind']}\ndata: {e['json']}\n\n"
            quiet = 0.0 if evs else quiet + 1
            if quiet >= 30:
                quiet = 0.0
                yield ": keepalive\n\n"
            await asyncio.sleep(1)  # shortcut: polls SQLite each second; fine for one user

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app = Starlette(routes=[
    Route("/", index), Route("/api/state", state), Route("/api/feed", feed), Route("/api/report", report),
    Route("/api/screen", screen), Route("/remote", remote_page), Route("/api/rshot", rshot),
    Route("/api/remote/{kind}", remote_input, methods=["POST"]), Route("/api/plugin", plugin), Route("/api/action/{kind}", action, methods=["POST"]),
    Route("/feed", feed_sse),
    Route("/cards/{cid}/{verb}", card_route, methods=["GET", "POST"]),
    *hud_ext.ROUTES,
])


async def guarded(scope, receive, send):
    if scope["type"] == "http" and not authorized(Request(scope)):
        await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
        return
    await app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(guarded, host="127.0.0.1", port=8770, access_log=False)
