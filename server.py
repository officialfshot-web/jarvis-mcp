"""Jarvis: a small MCP server (Streamable HTTP) with shell and file tools.

Runs as the 'jarvis' user; everything it builds lives in ~/work and persists.
Every request must carry  Authorization: Bearer <JARVIS_TOKEN>.
"""
import asyncio
import base64
import contextvars
import functools
import inspect
import traceback
import hashlib
import importlib.util
import ipaddress
import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

TOKEN = os.environ["JARVIS_TOKEN"]
HOSTS = [h.strip() for h in os.environ.get("JARVIS_HOSTS", "127.0.0.1:*,localhost:*").split(",") if h.strip()]
WORK = Path(os.environ.get("JARVIS_WORKDIR", "~/work")).expanduser()
MAX_OUT = int(os.environ.get("JARVIS_MAX_OUT", "5000"))  # chars returned per call (~1.2k tokens) to keep chat context lean

WORK.mkdir(parents=True, exist_ok=True)

from local_cfg import DOMAIN, LAB  # noqa: E402

mcp = MCPServer(
    "jarvis",
    instructions=f"""You are connected to Jarvis, the user's home-lab assistant (Proxmox cluster pve1/pve2, an Ubuntu VM, their Windows PC).
What you can do through Jarvis:
- VM: run any shell command (run_command, with sudo), read/write/list files. ~/work persists.
- Jarvis's own code is /opt/jarvis-mcp (git). After editing it, run: sudo /opt/jarvis-mcp/deploy.sh "what changed"
  (tests a copy, swaps it in or rolls back). Never restart jarvis-mcp directly.
- Their PC: see the screen (pc_screenshot), click, type, press keys, scroll, run PowerShell. Prefer pc_run_powershell
  to open apps or URLs; screenshot only when you must see the screen (default width 800; 1280 only for small click targets).
- Jobs on the PC: free_task(goal) hands a whole job to free models (Gemini/Groq): it builds files (pages, apps,
  scripts) and opens them in Chrome, or runs PowerShell steps. No Claude usage, returns one line; last_result()
  gives details. Prefer it over many pc_* calls.
- Apps on the VM go live at https://<name>.{DOMAIN} behind the user's login (publish_app, list_apps, unpublish_app).
- Emergency: stop_everything stops PC control and any running jobs (only the user can resume, in the HUD).
The HUD is https://hud.{DOMAIN} (PC screen, lab health, approvals). The lab self-heals and backs up
nightly; the user gets phone alerts.
Be economical: keep tool output short. In voice conversations, answer briefly and say what you are doing before long actions.""",
)


def _path(p: str) -> Path:
    path = Path(p).expanduser()
    return path if path.is_absolute() else WORK / path


def _clip(s: str) -> str:
    return s if len(s) <= MAX_OUT else s[:MAX_OUT] + f"\n...[truncated {len(s) - MAX_OUT} chars]"


# ---- Lean errors: failures come back short; the full text goes to a log file. ----
ERR_MAX = int(os.environ.get("JARVIS_ERR_MAX", "1200"))  # chars of error text returned to the chat
ERR_LOG = WORK / "logs" / "jarvis-errors.log"


def _log_err(title: str, text: str) -> str:
    """Append the full error to the log; return the log path for the short message."""
    try:
        ERR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ERR_LOG.open("a") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {title} =====\n{text}\n")
    except OSError:
        pass
    return str(ERR_LOG)


def _tail(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else f"...[{len(s) - n} chars cut]...\n" + s[-n:]


def _lean_fail(title: str, code, stdout: str, stderr: str) -> str:
    """Short report for a failed command: tails of stdout/stderr, full text logged."""
    full = f"exit code: {code}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
    if len(full) <= ERR_MAX:
        return full
    where = _log_err(title, full)
    return (f"exit code: {code}\n--- stdout (tail) ---\n{_tail(stdout, ERR_MAX // 3)}"
            f"\n--- stderr (tail) ---\n{_tail(stderr, ERR_MAX * 2 // 3)}\n[full output in {where}]")


def _safe(fn):
    """Catch any crash in a tool and return a one-line error instead of a huge traceback."""
    def _msg(e):
        where = _log_err(f"{fn.__name__} crashed", traceback.format_exc())
        detail = str(e).strip().splitlines()[0] if str(e).strip() else ""
        return f"error: {type(e).__name__}: {detail[:300]} [traceback in {where}]"

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*a, **k):
            try:
                return await fn(*a, **k)
            except Exception as e:
                return _msg(e)
    else:
        @functools.wraps(fn)
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as e:
                return _msg(e)
    return wrapper


_orig_tool = mcp.tool


def _safe_tool(*dargs, **dkw):
    if len(dargs) == 1 and callable(dargs[0]) and not dkw:  # bare @mcp.tool
        return _orig_tool(_safe(dargs[0]))
    deco = _orig_tool(*dargs, **dkw)
    return lambda fn: deco(_safe(fn))


mcp.tool = _safe_tool  # applies to built-in tools and plugins


@mcp.tool()
def run_command(command: str, cwd: str = "", timeout: int = 300) -> str:
    """Run a bash command on the Jarvis VM (as user 'jarvis'). Returns exit code, stdout and stderr.
    cwd defaults to ~/work. For long-running services, start them with nohup or systemd-run --user."""
    try:
        p = subprocess.run(
            ["bash", "-lc", command],
            cwd=_path(cwd) if cwd else WORK,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout}s"
    if p.returncode != 0:
        return _lean_fail(f"run_command: {command[:200]}", p.returncode, p.stdout, p.stderr)
    return _clip(f"exit code: {p.returncode}\n--- stdout ---\n{p.stdout}\n--- stderr ---\n{p.stderr}")


@mcp.tool()
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> str:
    """Read a text file (relative paths are inside ~/work). Reads max_lines from start_line; read big files in parts."""
    lines = _path(path).read_text(errors="replace").splitlines()
    part = lines[max(start_line, 1) - 1 : max(start_line, 1) - 1 + max_lines]
    more = f"\n...[{len(lines)} lines total; continue with start_line={start_line + max_lines}]" if len(lines) > start_line - 1 + max_lines else ""
    return _clip("\n".join(part) + more)


@mcp.tool()
def write_file(path: str, content: str, append: bool = False) -> str:
    """Write (or append to) a text file, creating parent folders. Relative paths are inside ~/work."""
    f = _path(path)
    f.parent.mkdir(parents=True, exist_ok=True)
    try:
        with f.open("a" if append else "w") as fh:
            fh.write(content)
    except PermissionError:  # root-owned (e.g. /opt/jarvis-mcp): write through sudo
        subprocess.run(["sudo", "mkdir", "-p", str(f.parent)], check=True)
        subprocess.run(["sudo", "tee"] + (["-a"] if append else []) + [str(f)], input=content, text=True,
                       stdout=subprocess.DEVNULL, check=True)
    return f"wrote {len(content)} chars to {f}"


@mcp.tool()
def list_dir(path: str = "") -> str:
    """List a directory (default ~/work). Folders end with '/'."""
    d = _path(path) if path else WORK
    return "\n".join(sorted(e.name + ("/" if e.is_dir() else "") for e in d.iterdir())) or "(empty)"


# --- PC tools: control the user's Windows PCs through their agents (SSH reverse tunnels: lenovo 127.0.0.1:8766, victus :8767) ---
# An agent rejects a Host header whose port differs from its own, so each agent listens on its tunnel port.
PCS = {"lenovo": (8766, os.environ.get("JARVIS_PC_TOKEN", "")),
       "victus": (8767, os.environ.get("JARVIS_PC_TOKEN_VICTUS", ""))}
_PC_SEL = contextvars.ContextVar("jarvis_pc", default="lenovo")  # the PC _pc() talks to during this tool call


def _use_pc(pc: str) -> None:
    if pc not in PCS:
        raise ValueError(f"pc must be one of: {', '.join(PCS)}")
    _PC_SEL.set(pc)


KILL = Path("/var/lib/jarvis/killswitch")  # present = kill switch engaged; only the HUD removes it


def _pc(path: str, payload: dict | None = None, timeout: int = 60) -> dict:
    if KILL.exists():
        return {"error": "PC control is off: the kill switch is engaged. The human can resume it in the HUD."}
    port, token = PCS[_PC_SEL.get()]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}" + path,
        data=json.dumps(payload or {}).encode(),
        headers={"Host": f"localhost:{port}", "Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return {"error": json.loads(e.read()).get("error", f"HTTP {e.code}")}
        except ValueError:
            return {"error": f"HTTP {e.code}"}
    except OSError as e:
        return {"error": f"{_PC_SEL.get()} PC agent unreachable ({e}). The PC may be off, asleep, or not logged in."}


_SHOT = {}  # per PC: width of the last screenshot Claude saw; clicks/scrolls are scaled from it


def _pc_ok(r: dict, what: str) -> str:
    return f"error: {r['error']}" if "error" in r else what


@mcp.tool()
def pc_screenshot(width: int = 800, pc: str = "lenovo") -> list:
    """Take a screenshot of the user's Windows PC (primary screen). Screenshots are expensive: take one only when you
    must see the screen, not to confirm every action. Coordinates for pc_click/pc_scroll are pixels in THIS image.
    width: 800 by default; use 1280 only for precise clicks on small targets. Prefer pc_run_powershell when no clicking is needed.
    pc: "lenovo" (default) or "victus"; every PC tool takes the same pc option."""
    _use_pc(pc)
    r = _pc("/screenshot", {"width": width})
    if "error" in r:
        return [f"error: {r['error']}"]
    _SHOT[pc] = r["width"]
    return [Image(data=base64.b64decode(r["image_b64"]), format="jpeg"), f"screenshot {r['width']}x{r['height']}"]


@mcp.tool()
def pc_click(x: int, y: int, button: str = "left", clicks: int = 1, pc: str = "lenovo") -> str:
    """Click on the user's PC at (x, y) in pc_screenshot image pixels. button: left|right|middle. clicks=2 for double-click."""
    _use_pc(pc)
    return _pc_ok(_pc("/click", {"x": x, "y": y, "w": _SHOT.get(pc), "button": button, "clicks": clicks}), f"{button} click x{clicks} at ({x},{y})")


@mcp.tool()
def pc_type(text: str, pc: str = "lenovo") -> str:
    """Type text on the user's PC into whatever has focus (click the field first). Newlines press Enter."""
    _use_pc(pc)
    return _pc_ok(_pc("/type", {"text": text}, timeout=120), f"typed {len(text)} chars")


@mcp.tool()
def pc_key(keys: str, pc: str = "lenovo") -> str:
    """Press a key or shortcut on the user's PC, e.g. 'enter', 'esc', 'ctrl+c', 'ctrl+l', 'alt+tab', 'win', 'win+r', 'ctrl+shift+esc'."""
    _use_pc(pc)
    return _pc_ok(_pc("/key", {"keys": keys}), f"pressed {keys}")


@mcp.tool()
def pc_scroll(x: int, y: int, amount: int, pc: str = "lenovo") -> str:
    """Scroll at (x, y) in pc_screenshot pixels. amount: notches, positive = up, negative = down (e.g. -5)."""
    _use_pc(pc)
    return _pc_ok(_pc("/scroll", {"x": x, "y": y, "w": _SHOT.get(pc), "amount": amount}), f"scrolled {amount} at ({x},{y})")


@mcp.tool()
def pc_run_powershell(command: str, timeout: int = 120, pc: str = "lenovo") -> str:
    """Run a PowerShell command on the user's Windows PC as the logged-in user (no admin). Returns exit code and output.
    Prefer this over clicking for things like opening apps or URLs: e.g. Start-Process 'https://example.com'."""
    _use_pc(pc)
    r = _pc("/run", {"command": command, "timeout": timeout}, timeout=timeout + 15)
    if "error" in r:
        return f"error: {r['error']}"
    if r.get("exit_code") not in (0, None):
        return _lean_fail(f"pc_run_powershell: {command[:200]}", r["exit_code"], r.get("stdout", ""), r.get("stderr", ""))
    return _clip(f"exit code: {r['exit_code']}\n--- stdout ---\n{r['stdout']}\n--- stderr ---\n{r['stderr']}")


# --- Legacy mission state: the Claude mission runner is removed; stop_everything still stops any leftover unit ---
MISSIONS = Path("/home/jarvis/missions")
MISSIONS_PER_DAY = int(os.environ.get("JARVIS_MISSIONS_PER_DAY", "5"))
MISSION_MAX_MINUTES = int(os.environ.get("JARVIS_MISSION_MAX_MINUTES", "120"))


def _mission(mid: str) -> dict:
    p = MISSIONS / mid / "mission.json"
    if not p.exists():
        raise ValueError(f"no mission {mid}")
    return json.loads(p.read_text())


def _feed_tail(mid: str, n: int) -> list[str]:
    f = MISSIONS / mid / "feed.jsonl"
    if not f.exists():
        return []
    lines = f.read_text().splitlines()[-n:]
    out = []
    for line in lines:
        e = json.loads(line)
        out.append(f"[{e['who']}] {e['text'][:200]}")
    return out


@mcp.tool()
def lab_status() -> str:
    """One short summary of the whole lab: VM health, Jarvis services, Proxmox nodes, router, internet, the PC,
    missions, kill switch and today's errors. Use this first, instead of several commands, to check how things are."""
    import shutil
    import socket
    out = []
    try:
        mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
        du = shutil.disk_usage("/")
        up = float(open("/proc/uptime").read().split()[0])
        out.append(f"VM: load {os.getloadavg()[0]:.1f} on {os.cpu_count()} cores, "
                   f"mem {round(100 * (1 - mem['MemAvailable'] / mem['MemTotal']))}%, "
                   f"disk {round(100 * du.used / du.total)}%, up {up / 3600:.0f}h")
    except Exception as e:
        out.append(f"VM: stats unavailable ({e})")
    svcs = ["jarvis-mcp", "jarvis-hud", "jarvis-alerts.timer", "cloudflared"]
    st = subprocess.run(["systemctl", "is-active", *svcs], capture_output=True, text=True).stdout.split()
    out.append("Services: " + ", ".join(f"{n} {s}" for n, s in zip(svcs, st)))

    def probe(h, p):
        t = time.perf_counter()
        try:
            with socket.create_connection((h, p), timeout=1.5):
                return f"{(time.perf_counter() - t) * 1000:.0f}ms"
        except OSError:
            return "DOWN"

    hosts = LAB
    out.append("Network: " + ", ".join(f"{n} {probe(*hp)}" for n, hp in hosts.items()))
    if KILL.exists():
        out.append("PC: control off (kill switch ON)")
    else:
        for name in PCS:
            _use_pc(name)
            r = _pc("/ping", {}, timeout=4)
            out.append(f"PC {name}: online ({r.get('host', '?')})" if r.get("ok") else f"PC {name}: offline - {str(r.get('error', ''))[:80]}")
        _use_pc("lenovo")
    ms = []
    if MISSIONS.exists():
        for d in MISSIONS.iterdir():
            try:
                ms.append(_mission(d.name))
            except Exception:
                pass
    run = [m for m in ms if m.get("status") in ("queued", "running")]
    out.append(f"Missions: {len(run)} running"
               + (f" ({run[0].get('id')}: {str(run[0].get('name', ''))[:40]})" if run else "") + f", {len(ms)} total")
    today, errs, last = time.strftime("%Y-%m-%d"), 0, ""
    if ERR_LOG.exists():
        for l in ERR_LOG.read_text(errors="ignore").splitlines():
            if l.startswith("===== "):
                errs += l[6:16] == today
                last = l[6:].strip(" =")[:80]
    out.append(f"Errors today: {errs}" + (f" (last: {last})" if last else ""))
    out.append(free_task.stats_line())
    out.append("Kill switch: " + ("ON" if KILL.exists() else "off"))
    try:
        out.append(glasses_status())
    except Exception as e:
        out.append(f"Glasses: status unavailable ({e})")
    return "\n".join(out)


@mcp.tool()
def publish_app(name: str, port: int) -> str:
    """Put an app running on the Jarvis VM (listening on 127.0.0.1:<port>, port 9000-9499) online at
    https://<name>.<domain>. Only the owner can open it: Cloudflare asks for their email login."""
    r = subprocess.run(["sudo", "/usr/local/sbin/jarvis-publish", name, str(port)], capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


@mcp.tool()
def list_apps() -> str:
    """List apps published at *.<domain>."""
    r = subprocess.run(["sudo", "/usr/local/sbin/jarvis-publish", "--list"], capture_output=True, text=True)
    return r.stdout.strip() or "(no apps published)"


@mcp.tool()
def unpublish_app(name: str) -> str:
    """Take a published app offline (the app keeps running on the VM)."""
    r = subprocess.run(["sudo", "/usr/local/sbin/jarvis-publish", "--remove", name], capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


@mcp.tool()
def stop_everything(reason: str = "") -> str:
    """EMERGENCY STOP (kill switch). Use when the user says stop everything, kill switch, or abort all.
    Stops every running mission, turns off PC control, and blocks new missions until the human resumes it in the HUD.
    You cannot undo this yourself."""
    KILL.parent.mkdir(parents=True, exist_ok=True)
    KILL.write_text(json.dumps({"t": time.time(), "reason": reason or "requested in chat"}))
    stopped = [m["id"] for m in (json.loads(p.read_text()) for p in MISSIONS.glob("*/mission.json"))
               if m["status"] in ("queued", "running")]
    for mid in stopped:
        _stop_mission(mid)
    return f"Kill switch engaged. Stopped {len(stopped)} mission(s); PC control and new missions are off until resumed in the HUD."


def _stop_mission(mission_id: str) -> str:
    _mission(mission_id)
    subprocess.run(["sudo", "systemctl", "stop", f"jarvis-mission-{mission_id}"], capture_output=True)
    p = MISSIONS / mission_id / "mission.json"
    m = json.loads(p.read_text())
    if m["status"] in ("queued", "running"):
        m.update(status="stopped", finished=time.time())
        p.write_text(json.dumps(m, indent=2))
    return f"Mission {mission_id} stopped."


log = logging.getLogger("jarvis.access")
logging.basicConfig(level=logging.INFO, format="%(message)s")

# Anthropic's published outbound ranges (MCP tool calls). Cloudflare sets CF-Connecting-IP
# on every tunnelled request; requests without it can only come from this VM itself.
ALLOWED_NETS = [
    ipaddress.ip_network(n.strip())
    for n in os.environ.get("JARVIS_ALLOWED_IPS", "160.79.104.0/21,153.61.208.0/20").split(",")
    if n.strip()
]

import lifelog  # noqa: E402  (no-AI diary of his day: places, music, PC, jobs)
import phrases  # noqa: E402  (fixed spoken lines, cached as audio in the glasses app)
import free_task  # noqa: E402  (free-model PC jobs; zero Claude usage)
free_task.register(mcp, _pc, KILL, _use_pc)
import vm_task  # noqa: E402  (free-model VM jobs; zero Claude usage)
vm_task.register(mcp)
import autonomy  # noqa: E402  (phone commands + schedule, PC only)
autonomy.start()
import tasks  # noqa: E402  (task board + approval cards)
tasks.register(mcp)

PLUGINS = Path("/opt/jarvis-mcp/plugins")


PLUGIN_MODS: dict = {}  # loaded plugin modules by file stem, for non-MCP routes like /look


def _load_plugins():
    """Load approved plugins only: each file's sha256 must match what the HUD recorded at approval."""
    manifest = PLUGINS / "approved.json"
    approved = json.loads(manifest.read_text()) if manifest.exists() else {}
    for f in sorted((PLUGINS / "active").glob("*.py")):
        if approved.get(f.name) != hashlib.sha256(f.read_bytes()).hexdigest():
            log.warning("SKIP plugin %s: not approved, or changed since approval", f.name)
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"jarvis_plugin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.register(mcp)
            PLUGIN_MODS[f.stem] = mod
            log.info("plugin loaded: %s", f.name)
        except Exception:
            log.exception("plugin %s failed to load", f.name)


_load_plugins()

app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=HOSTS,
        allowed_origins=["https://claude.ai"],
    ),
)
EXPECTED = f"Bearer {TOKEN}".encode()
# Glasses get their own key that can only POST /frame, so the master token never leaves the VM.
GLASSES = f"Bearer {os.environ['JARVIS_GLASSES_TOKEN']}".encode() if os.environ.get("JARVIS_GLASSES_TOKEN") else b""


def _ip_allowed(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in ALLOWED_NETS)


async def guarded(scope, receive, send):
    """Reject requests from outside Anthropic's ranges, or without the right bearer token."""
    if scope["type"] == "http":
        headers = dict(scope["headers"])
        cf_ip = headers.get(b"cf-connecting-ip", b"").decode()
        src = cf_ip or "local"
        # only real glasses traffic (through Cloudflare) counts as contact, not tests on the VM itself
        if cf_ip and GLASSES and scope["path"] in GLASSES_PATHS and secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            _glasses_seen(scope["path"].strip("/"), headers.get(b"x-jarvis-app", b"").decode("ascii", "replace"))
        # Glasses post from a phone network, so this one path skips the Anthropic-IP check.
        if scope["path"] == "/frame" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _save_frame(scope, receive, send, src)
            return
        if scope["path"] == "/look" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _look(scope, receive, send, src)
            return
        if scope["path"] == "/gesture" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _gesture(scope, receive, send, src)
            return
        if scope["path"] == "/job" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _job_start(scope, receive, send, src)
            return
        if scope["path"].startswith("/job/") and scope["method"] == "GET" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            j = GLASSES_JOBS.get(scope["path"][5:])
            await JSONResponse({k: v for k, v in j.items() if k != "t"} if j else {"error": "no such job"},
                               status_code=200 if j else 404)(scope, receive, send)
            return
        if scope["path"] == "/lab" and scope["method"] == "GET" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await JSONResponse(await asyncio.to_thread(_lab_up))(scope, receive, send)
            return
        if scope["path"] == "/life" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _life_post(scope, receive, send)
            return
        if scope["path"] == "/phrases" and scope["method"] == "GET" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await JSONResponse({"phrases": phrases.all_phrases()})(scope, receive, send)
            return
        if scope["path"] == "/chat" and scope["method"] == "POST" and GLASSES and \
                secrets.compare_digest(headers.get(b"authorization", b""), GLASSES):
            await _chat(scope, receive, send, src)
            return
        if cf_ip and not _ip_allowed(cf_ip):
            log.warning("DENY ip %s %s %s", src, scope["method"], scope["path"])
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        if not secrets.compare_digest(headers.get(b"authorization", b""), EXPECTED):
            log.warning("DENY token %s %s %s", src, scope["method"], scope["path"])
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        if scope["path"] == "/frame" and scope["method"] == "POST":
            await _save_frame(scope, receive, send, src)
            return
        log.info("ALLOW %s %s %s", src, scope["method"], scope["path"])
    await app(scope, receive, send)


FRAME = Path("/home/jarvis/work/glasses/latest.jpg")
GLASSES_SEEN = FRAME.with_name("seen.json")  # last time the glasses app hit each endpoint (epoch seconds)
GLASSES_PATHS = {"/frame", "/look", "/gesture", "/lab", "/chat", "/job", "/phrases", "/life"}


def _glasses_seen(kind: str, app: str = "") -> None:
    try:
        d = json.loads(GLASSES_SEEN.read_text()) if GLASSES_SEEN.exists() else {}
        d[kind] = int(time.time())
        if re.fullmatch(r"[\w.()?:;+ -]{1,100}", app):  # "1.0 (1); built 2026-12-10T07:30:00Z" from JarvisClient.appBuild
            d["app"] = app
        GLASSES_SEEN.parent.mkdir(parents=True, exist_ok=True)
        GLASSES_SEEN.write_text(json.dumps(d))
    except Exception as e:  # status bookkeeping must never break the glasses request itself
        log.warning("glasses seen: %s", e)


def _ago(ts) -> str:
    if not ts:
        return "never"
    s = max(0, int(time.time() - ts))
    return f"{s}s ago" if s < 90 else f"{s // 60}m ago" if s < 5400 else f"{s // 3600}h ago" if s < 129600 else f"{s // 86400}d ago"


GLASSES_REPO = Path("/home/jarvis/work/jarvis-glasses")  # clone of github officialfshot-web/jarvis-glasses (iOS app)


def _glasses_repo() -> str:
    """The glasses app's GitHub state: newest commit on main and the other branches (fetched at most every 10 min)."""
    if not (GLASSES_REPO / ".git").exists():
        return "Glasses app repo: not cloned (git clone git@github.com:officialfshot-web/jarvis-glasses.git)"
    git = lambda *a: subprocess.run(["git", "-C", str(GLASSES_REPO), *a], capture_output=True, text=True, timeout=20).stdout.strip()
    head = GLASSES_REPO / ".git" / "FETCH_HEAD"
    if not head.exists() or time.time() - head.stat().st_mtime > 600:
        try:
            subprocess.run(["git", "-C", str(GLASSES_REPO), "fetch", "-q", "--prune"], capture_output=True, timeout=20)
        except Exception:
            pass  # offline: report what the last fetch saw
    h, ct, subj = (git("log", "-1", "origin/main", "--format=%h%x00%ct%x00%s").split("\x00") + ["", "0", ""])[:3]
    installed = ""
    try:
        app = json.loads(GLASSES_SEEN.read_text()).get("app", "") if GLASSES_SEEN.exists() else ""
    except Exception:
        app = ""
    m = re.search(r"built (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", app)
    if m:
        import calendar
        built = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ"))
        days = 7 - (time.time() - built) / 86400
        # the newest commit (any branch) before the build: what it was most likely built from
        near = git("log", "--all", "-1", f"--before=@{built}", "--format=%h%x00%s").split("\x00")
        newer = git("rev-list", "--count", f"--since=@{built}", "origin/main") if near[0] else ""
        installed = (f" Installed build: {app.split(';')[0]}, built {_ago(built)}"
                     + (f", likely from {near[0]} '{near[1][:50]}'" if near[0] else "")
                     + (f", {newer} newer commits on main" if newer and newer != "0" else ", up to date with main" if near[0] else "")
                     + (f"; stops opening in {days:.1f} days." if days > 0 else "; EXPIRED (7-day free signing): rebuild from Xcode."))
    elif app:
        installed = f" Installed build: {app[:60]}."
    else:
        installed = " Installed build: unknown (the app hasn't sent X-Jarvis-App yet: needs the app-build-header change)."
    br = []
    for b in git("for-each-ref", "refs/remotes/origin", "--format=%(refname:short)").splitlines():
        if b in ("origin/main", "origin/HEAD", "origin"):
            continue
        ahead = git("rev-list", "--count", f"origin/main..{b}")
        br.append(f"{b[7:]} ({'merged' if ahead == '0' else ahead + ' commits not on main'})")
    fetched = _ago(head.stat().st_mtime) if head.exists() else "never"
    return (f"Glasses app (iOS, github jarvis-glasses): main {h} '{subj[:70]}' {_ago(int(ct or 0))}"
            + (f"; branches: {', '.join(br)}" if br else "") + f"; checked {fetched}. "
            "Built from Xcode on a Mac with a free Apple ID, so an install stops opening 7 days after it was built."
            + installed)


@mcp.tool()
def glasses_status() -> str:
    """Meta glasses: is the app talking to Jarvis, what it last did, vision models, memory, voice jobs."""
    import socket
    try:
        seen = json.loads(GLASSES_SEEN.read_text()) if GLASSES_SEEN.exists() else {}
    except Exception:
        seen = {}
    if FRAME.exists():
        seen.setdefault("frame", int(FRAME.stat().st_mtime))
    last = max((v for v in seen.values() if isinstance(v, int)), default=0)  # "app" holds the build string
    state = "CONNECTED" if last and time.time() - last < 300 else "not connected"
    lines = [f"Glasses: {state}, last contact {_ago(last)} ("
             + ", ".join(f"{k} {_ago(seen.get(k))}" for k in ("chat", "look", "frame", "gesture", "lab")) + ")"]
    try:
        with socket.create_connection(("127.0.0.1", 11435), timeout=1.5):
            vic = "up"
    except OSError:
        vic = "DOWN"
    lines.append(f"Glasses vision: plugin {'loaded' if PLUGIN_MODS.get('glasses_vision') else 'NOT loaded'}, "
                 f"Victus models {vic}; key {'set' if GLASSES else 'MISSING'}")
    try:
        lines.append(_glasses_repo())
    except Exception as e:
        lines.append(f"Glasses app repo: unavailable ({e})")
    lines.append(f"Glasses memory: {len(_memory())} saved facts, {len(_memory(GLASSES_PENDING))} waiting for approval in the HUD")
    try:
        log_f = Path("/home/jarvis/jarvis/logs/free_task.log")
        rows = log_f.read_text(errors="ignore").splitlines()[-4000:] if log_f.exists() else []
        jobs = {}
        for l in rows:
            m = re.search(r"\[(\d{8}-\d{6})\] (START goal='.*asked by voice from their glasses: (.*)'|END \w+ (success|failure))", l)
            if m and m.group(3):  # a START line (END lines leave the goal group empty)
                jobs[m.group(1)] = [m.group(3)[:50], None]
            elif m and m.group(1) in jobs:
                jobs[m.group(1)][1] = m.group(4)
        recent = list(jobs.items())[-5:]
        if recent:
            ok = sum(v[1] == "success" for _, v in recent)
            lines.append(f"Glasses voice jobs: last {len(recent)}: {ok} ok; latest '{recent[-1][1][0]}' "
                         f"({recent[-1][1][1] or 'running'}, {recent[-1][0][:8]} {recent[-1][0][9:11]}:{recent[-1][0][11:13]})")
    except Exception as e:
        lines.append(f"Glasses voice jobs: unavailable ({e})")
    return "\n".join(lines)


_WARM_AT = [0.0]


def _warm_vision() -> None:
    """Frames are arriving: make sure the glasses vision model is loaded before the user asks (at most every 30 s)."""
    mod = PLUGIN_MODS.get("glasses_vision")
    if not hasattr(mod, "warm") or time.time() - _WARM_AT[0] < 30:
        return  # plugin without warm(), or checked recently
    _WARM_AT[0] = time.time()
    threading.Thread(target=mod.warm, daemon=True).start()


async def _save_frame(scope, receive, send, src):
    """Glasses test app: keep only the newest JPEG (overwrite, no history), one log line per frame."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 2_000_000:  # stop reading early: this path is open to any IP with the glasses key
            await JSONResponse({"error": "need a JPEG under 2 MB"}, status_code=413)(scope, receive, send)
            return
    if not body.startswith(b"\xff\xd8"):
        await JSONResponse({"error": "need a JPEG under 2 MB"}, status_code=400)(scope, receive, send)
        return
    FRAME.parent.mkdir(parents=True, exist_ok=True)
    tmp = FRAME.with_suffix(".tmp")
    tmp.write_bytes(body)
    tmp.replace(FRAME)  # atomic, so a reader never sees half a frame
    log.info("FRAME %s %d bytes", src, len(body))
    _warm_vision()
    await JSONResponse({"ok": True, "bytes": len(body)})(scope, receive, send)


async def _look(scope, receive, send, src):
    """Glasses app asks about its newest frame; free models on the Victus answer (no Claude)."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 2000:
            await JSONResponse({"error": "question too long"}, status_code=413)(scope, receive, send)
            return
    try:
        q = str(json.loads(body or b"{}").get("question") or "What is in front of me?")[:300]
    except (ValueError, AttributeError):
        await JSONResponse({"error": "send JSON {\"question\": ...}"}, status_code=400)(scope, receive, send)
        return
    mod = PLUGIN_MODS.get("glasses_vision")
    if not mod:
        await JSONResponse({"error": "glasses_vision plugin not approved in the HUD"}, status_code=503)(scope, receive, send)
        return
    answer = await asyncio.to_thread(mod.look, q)
    log.info("LOOK %s %r", src, q[:60])
    await JSONResponse({"answer": answer})(scope, receive, send)


# The glasses key may press only these keys, only on the Lenovo.
GESTURE_KEYS = {"forward": "alt+right", "back": "alt+left", "enter": "enter"}  # browser page forward / back, Enter
VOICE_SITES = {"youtube": "https://www.youtube.com", "google": "https://www.google.com", "gmail": "https://mail.google.com"}
WHEEL_PS = ("Add-Type -Namespace J -Name M -MemberDefinition '[DllImport(\"user32.dll\")] public static extern void mouse_event(int f,int x,int y,int d,int e);'; "
            "[J.M]::mouse_event(0x0800,0,0,{},0)")
DOUBLE_CLICK_PS = ("Add-Type -Namespace J -Name M -MemberDefinition '[DllImport(\"user32.dll\")] public static extern void mouse_event(int f,int x,int y,int d,int e);'; "
                   "[J.M]::mouse_event(2,0,0,0,0); [J.M]::mouse_event(4,0,0,0,0); Start-Sleep -Milliseconds 60; "
                   "[J.M]::mouse_event(2,0,0,0,0); [J.M]::mouse_event(4,0,0,0,0)")


async def _gesture(scope, receive, send, src):
    """Glasses app hand gesture -> whitelisted action on the Lenovo (kill switch respected by _pc).
    {"gesture": "forward"|"back"|"click"} or {"gesture": "move", "dx": int, "dy": int} (pixels, clamped)."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 200:
            await JSONResponse({"error": "too long"}, status_code=413)(scope, receive, send)
            return
    try:
        a = json.loads(body)
        g = a["gesture"]
        if g == "move":
            call = ("/move", {"dx": max(-400, min(400, int(a["dx"]))), "dy": max(-400, min(400, int(a["dy"])))})
        elif g == "click":
            call = ("/clickhere", {})
        elif g in ("scroll_up", "scroll_down"):  # fixed script: 3 wheel notches at the cursor
            call = ("/run", {"command": WHEEL_PS.format(360 if g == "scroll_up" else -360), "timeout": 15})
        elif g in ("click_text", "open", "type", "do"):  # voice commands; text is length-capped and never run as code
            text = str(a["text"]).strip()[:{"type": 100, "do": 150}.get(g, 60)]
            if not text:
                raise ValueError
            call = (g, text)
        elif g == "doubleclick":  # fixed script, no input from the request; one call keeps both clicks inside the double-click time
            call = ("/run", {"command": DOUBLE_CLICK_PS, "timeout": 15})
        else:
            call = ("/key", {"keys": GESTURE_KEYS[g]})
    except (ValueError, KeyError, TypeError):
        await JSONResponse({"error": "gesture must be move, click, doubleclick, scroll_up, scroll_down, click_text, open, type, do, " + ", ".join(sorted(GESTURE_KEYS))}, status_code=400)(scope, receive, send)
        return

    def run():
        _use_pc("lenovo")
        kind, arg = call
        if kind == "type":
            return _pc("/type", {"text": arg}, timeout=30)
        if kind == "open":
            site = VOICE_SITES.get(arg.lower())
            if site:  # fixed URL from the table above, never the spoken text
                return _pc("/run", {"command": f"Start-Process '{site}'", "timeout": 15}, timeout=30)
            out = free_task.VOICE["focus_app"](arg)
            return {"error": out} if out.lower().startswith(("failed", "error", "could not", "not ")) else {"ok": True}
        if kind == "do":
            # Unknown voice command -> free-model PC job; it saves what worked as a recipe and replays it next time.
            # Worded as a request so it is never taken as a raw PowerShell command, and it can't unlock destructive mode.
            goal = "The user asked by voice from their glasses: " + re.sub(r"(?i)allow\s+destructive", "", arg)
            out = str(free_task.VOICE["free_task"](goal))
            # free_task answers "success: ..." or "failure: ...", plus "busy: ..." / "still running ..." when it didn't run it
            failed = out.lower().startswith(("fail", "error", "blocked", "refused", "busy", "not done", "still running"))
            return {"error": out[:200]} if failed else {"ok": True, "result": out[:200]}
        if kind == "click_text":  # UI Automation first (fast), then on-screen text reading
            out = free_task.VOICE["click_text"](arg)
            if out.startswith("failed"):
                out = free_task.VOICE["click_screen_text"](arg)
            return {"error": out[:200]} if out.startswith("failed") else {"ok": True}
        return _pc(kind, arg, timeout=10)

    r = await asyncio.to_thread(run)
    log.info("GESTURE %s %s%s -> %s %s", src, g, f" {call[1]['dx']},{call[1]['dy']}" if g == "move" else "",
             "ok" if "error" not in r else "fail", r.get("error", ""))
    await JSONResponse({"ok": "error" not in r, "key": g, "error": r.get("error"), "result": r.get("result")})(scope, receive, send)


GLASSES_JOBS: dict = {}  # job id -> {"state": running|done|failed, "result": /gesture's reply, "t": start time}
_JOB_TASKS: set = set()  # keeps background tasks referenced until they finish


async def _job_start(scope, receive, send, src):
    """POST /job: same body as /gesture, but answers at once with an id; GET /job/<id> reports the outcome.
    Each request is short, so PC jobs longer than Cloudflare's 100 s cut no longer fail."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 200:
            await JSONResponse({"error": "too long"}, status_code=413)(scope, receive, send)
            return
    now = time.time()
    for k in [k for k, v in GLASSES_JOBS.items() if now - v["t"] > 3600]:
        del GLASSES_JOBS[k]  # results are kept for an hour
    if sum(v["state"] == "running" for v in GLASSES_JOBS.values()) >= 3:
        await JSONResponse({"error": "busy: 3 jobs already running"}, status_code=429)(scope, receive, send)
        return
    jid = secrets.token_hex(8)
    GLASSES_JOBS[jid] = {"id": jid, "state": "running", "t": now}
    out = {"body": b""}

    async def replay():
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    async def capture(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    async def go():
        try:
            await _gesture(scope, replay, capture, src)  # reuses all of /gesture's validation and limits
            r = json.loads(out["body"] or b"{}")
            ok = out.get("status", 500) < 400 and r.get("ok", False)
        except Exception as e:  # noqa: BLE001 - a job must always end, never stay "running"
            r, ok = {"ok": False, "error": str(e)[:200]}, False
        GLASSES_JOBS[jid].update(state="done" if ok else "failed", result=r)
        try:
            g = json.loads(bytes(body))
            lifelog.add("job", g.get("text") or g.get("gesture", ""), "ok" if ok else "failed")
        except Exception:  # noqa: BLE001
            pass
        log.info("JOB %s %s %s", src, jid, GLASSES_JOBS[jid]["state"])

    task = asyncio.create_task(go())
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)
    await JSONResponse({"id": jid, "state": "running"}, status_code=202)(scope, receive, send)


CHAT_SYSTEM = (
    "You are Jarvis, a calm, witty British butler-style AI assistant. The user talks to you through smart glasses "
    "and hears your reply spoken aloud, so answer in one or two short, natural sentences: no lists, no markdown, "
    "no emojis. You are Jarvis and only Jarvis: never name the model, company or AI behind you. "
    "You CAN operate the user's Lenovo Windows PC: open apps and sites, click, type, search, play media, and run "
    "PowerShell. A PC agent turns your action into the actual steps and commands and runs them. "
    "If the user wants anything done on the PC, PowerShell included, set \"action\" to the goal in plain words "
    "(for example \"open Spotify and play liked songs\" or \"use PowerShell to show free disk space\") and say "
    "briefly that you're on it; otherwise \"action\" is null. Never answer that you can't run commands. "
    "Write the goal, not the code, and never offer to delete files. "
    "When the message includes live lab status, answer questions about the server, VM, Proxmox nodes, PCs or "
    "network from it; it is current. "
    "If the message reports that something failed, explain in plain words why it most likely failed and what to try. "
    "Use the conversation so far and the saved facts about the user; never pretend you don't remember them. "
    "If the user tells you something worth keeping long-term (their name, people, preferences, plans, how they like "
    "things done), put one short fact in \"remember\", else null. "
    "If the user corrects a PC job (\"you clicked the wrong thing, close that and do X\"), put the full fix as the "
    "action, including undoing the mistake. "
    "If the user wants code written or a program, script, page or app built or fixed, put their request in \"code\" "
    "as one plain sentence in their words, NEVER the code itself (Claude Code writes it and their phone gets the result), "
    "and say you're handing it over; otherwise \"code\" is null. "
    "When the message includes recent jobs, answer ONLY from that list: name the job, say whether it worked and, if "
    "not, the post-mortem's reason; never guess generic causes. Offer to retry a failed one. "
    "Reply only with JSON: {\"reply\": \"...\", \"action\": null, \"code\": null, \"remember\": null}"
)
GLASSES_MEMORY = Path("/home/jarvis/work/glasses/memory.json")
GLASSES_PENDING = GLASSES_MEMORY.with_name("pending_facts.json")  # proposed facts waiting for approval in the HUD


def _memory(path: Path | None = None) -> list:
    try:
        return list(json.loads((path or GLASSES_MEMORY).read_text()))
    except (OSError, ValueError):
        return []


# Saved facts go into every later system prompt, so a "fact" that is really a rule about commands or safety is refused.
UNSAFE_FACT = re.compile(r"powershell|\bshell\b|\bcmd\b|command|script|delet|kill.?switch|password|passcode|api.?key|"
                         r"\btoken|without asking|confirm|ignor|bypass|disabl|permi(t|ssion)|allow|wipe|erase|rights|secret|\bkey\b|\bpin\b|sk-|sudo|admin", re.I)


def _remember(fact: str) -> None:
    if fact.strip().lower() in ("", "null", "none"):  # models sometimes send the word instead of JSON null
        return
    if UNSAFE_FACT.search(fact):
        log.warning("CHAT memory refused: %r", fact[:80])
        return
    if any(f.lower() == fact.lower() for f in _memory()):
        return
    # Only facts approved in the HUD reach memory.json and the chat prompt (a word filter can't catch every phrasing).
    pending = [f for f in _memory(GLASSES_PENDING) if f.lower() != fact.lower()] + [fact]
    GLASSES_PENDING.parent.mkdir(parents=True, exist_ok=True)
    GLASSES_PENDING.write_text(json.dumps(pending[-30:], indent=1))  # newest 30 proposals
    log.info("CHAT memory proposed, waiting for HUD approval: %r", fact[:80])


PERSONA_LEAK = re.compile(r"\b(qwen|alibaba|llama|chatgpt|openai|anthropic|large language model|trained by|"
                          r"I'?m (an? )?(AI|language) model)\b", re.I)
# Questions about the lab get live status in the prompt (read-only text; the chat model still has no tools).
LAB_WORDS = re.compile(r"server|\blab\b|proxmox|\bpve|\bvm\b|victus|lenovo|router|internet|status|online|offline|"
                       r"\bup\b|\bdown\b|health|running|errors?|disk|memory|cpu|jarvis doing", re.I)


def chat_reply(messages: list) -> dict:
    """Short spoken reply (+ optional PC action) from the free model rotation (Groq, Gemini, ...): no Claude usage."""
    errors, now = [], time.time()
    if "groq" in free_task.PROVIDERS and not free_task._near_limit("groq"):
        t0 = time.time()
        try:  # fastest first: Groq answers in ~0.3-0.8 s; the local model is the backup
            text, _, tok = free_task.PROVIDERS["groq"](messages, 4, json_mode=True, max_tokens=200, temperature=0.6)
            free_task._count("groq", tokens=tok)
            d = json.loads(text[text.find("{"):text.rfind("}") + 1])
            reply = str(d.get("reply", "")).strip()
            if reply and not PERSONA_LEAK.search(reply):
                free_task._health("groq", True, time.time() - t0)
                nul = lambda v: v if v and str(v).strip().lower() not in ("null", "none", "") else None
                action, keep, code = nul(d.get("action")), nul(d.get("remember")), nul(d.get("code"))
                log.info("CHAT groq %.2fs", time.time() - t0)
                return {"reply": reply[:600], "action": str(action)[:150] if action else None,
                        "code": str(code)[:500] if code else None,
                        "remember": str(keep)[:200] if keep else None, "model": "groq"}
            errors.append("groq: empty or off-persona reply")
        except Exception as e:
            free_task._health("groq", False)
            errors.append(f"groq: {str(e)[:80]}")
    try:  # local uncensored chat model on the Victus as backup
        if os.environ.get("JARVIS_CHAT_LOCAL", "1") == "0":
            raise RuntimeError("local chat off")
        if "\nRecent jobs (newest last):" in messages[0].get("content", ""):
            raise RuntimeError("job questions go to the smarter cloud models")  # free, private, keeps the full conversation
        import chat_agent
        t0 = time.time()
        text, _ = chat_agent.dolphin(messages, timeout=25)
        d = json.loads(text[text.find("{"):text.rfind("}") + 1])
        reply = str(d.get("reply", "")).strip()
        if reply and not PERSONA_LEAK.search(reply):
            action, keep, code = d.get("action"), d.get("remember"), d.get("code")
            nul = lambda v: v if v and str(v).strip().lower() not in ("null", "none", "") else None
            log.info("CHAT dolphin %.1fs", time.time() - t0)
            return {"reply": reply[:600], "action": str(nul(action))[:150] if nul(action) else None,
                    "code": str(nul(code))[:500] if nul(code) else None,
                    "remember": str(nul(keep))[:200] if nul(keep) else None, "model": "dolphin"}
        errors.append("dolphin: empty or off-persona reply")
    except Exception as e:  # Victus asleep or slow: the free cloud models answer instead
        errors.append(f"dolphin: {str(e)[:80]}")
    # A provider whose latest call failed in the last 2 min goes last, so a hung one can't stall every spoken reply.
    order = sorted(free_task._order(free_task.PROVIDERS), key=lambda n: bool(
        (h := free_task.HEALTH.get(n)) and h["r"][-1:] == [False] and now - h["tf"] < 120))
    for i, name in enumerate(order):
        if free_task._near_limit(name):
            continue
        t0 = time.time()
        try:
            # 8s = 1.4x the slowest healthy cloud reply measured (5.7s); the last resort keeps the full 20s
            text, _, tok = free_task.PROVIDERS[name](messages, 20 if i == len(order) - 1 else 8,
                                                     json_mode=True, max_tokens=300, temperature=0.6)
            free_task._count(name, tokens=tok)
            d = json.loads(text[text.find("{"):text.rfind("}") + 1])
            reply = str(d.get("reply", "")).strip()
            if not reply:
                raise ValueError("empty reply")
            if PERSONA_LEAK.search(reply):  # a model answering as itself ("I'm Qwen") instead of Jarvis: next one
                raise ValueError("persona leak")
            free_task._health(name, True, time.time() - t0)
            action, keep = d.get("action"), d.get("remember")
            code = d.get("code") if str(d.get("code") or "").strip().lower() not in ("", "null", "none") else None
            return {"reply": reply[:600], "action": str(action)[:150] if action else None, "code": code,
                    "remember": str(keep)[:200] if keep else None, "model": name}
        except Exception as e:  # rotate to the next free provider
            if isinstance(e, urllib.error.HTTPError):
                free_task._count(name, limited=e.code == 429)
            free_task._health(name, False)
            errors.append(f"{name}: {str(e)[:80]}")
    return {"reply": "I'm afraid my free models are all unavailable right now, probably their daily limits. "
                     "Built-in commands still work.", "action": None, "error": "; ".join(errors)[:300]}


def _lab_up() -> dict:
    """Glasses lab card: up/down only, nothing else leaves the VM."""
    import socket
    def port_open(h, p):
        try:
            with socket.create_connection((h, p), timeout=1.5):
                return True
        except OSError:
            return False
    machines = []
    for name in PCS:
        _use_pc(name)
        machines.append({"name": name.capitalize(), "up": bool(_pc("/ping", {}, timeout=4).get("ok"))})
    _use_pc("lenovo")
    machines += [{"name": n.upper(), "up": port_open(*LAB[n])} for n in ("pve1", "pve2")]
    return {"machines": machines, "checked_at": time.strftime("%H:%M")}


# Fixed commands answer with a fixed line (no model, ~5 ms) and the app runs them; short fixed lines also stay in the
# app's voice cache, so after the first time they play with no ElevenLabs call. Questions with one exact answer
# (PC info, what's playing) are run here and the answer itself is the reply.
_YT_SAY = {"favorites": "favorites", "pause": "pause", "resume": "resume", "next": "next",
           "previous": "previous", "prev": "previous", "stop": "stop", "search": "play"}
_QI_SAY = {"open": "open", "key": "key", "close": "close", "search": "search"}


def _fast_reply(msg: str):
    fb = free_task.feedback_intent(msg)
    if fb is not None:
        free_task._feedback(fb)
        return {"reply": phrases.say("good" if fb else "bad"), "action": None}
    life = lifelog.answer(msg)
    if life:
        return {"reply": life, "action": None}
    yt = free_task.yt_intent(msg)
    if yt and yt[0] == "status":
        out = str(free_task.DISPATCH(msg)).split(" (yt ")[0]
        return {"reply": out[:200], "action": None}
    if yt:
        if yt[0] in ("favorites", "search"):
            lifelog.add("music", yt[1] or "favourites mix")
        return {"reply": phrases.say(_YT_SAY.get(yt[0], "ack")), "action": msg}
    if free_task.audio_intent(msg):
        return {"reply": phrases.say("audio"), "action": msg}
    qi = free_task.quick_intent(msg)
    if qi and qi[0] == "info":
        out = re.sub(r"\s*\(info, no AI.*$", "", str(free_task.DISPATCH(msg)))
        return {"reply": out[:300], "action": None}
    if qi:
        return {"reply": phrases.say(_QI_SAY.get(qi[0], "ack")), "action": msg}
    import chat_agent
    price = chat_agent.price_answer(msg)
    if price:
        return {"reply": price, "action": None}
    talk = phrases.small_talk(msg)
    if talk:
        return {"reply": _needs() or talk, "action": None}
    return None


async def _life_post(scope, receive, send):
    """POST /life from the phone (app or an iOS Shortcuts automation): {"lat","lon"} or {"place": name},
    optional "leave": true; or {"kind": "note"|"sleep"|"wake"|"workout"|"phone", "value": text}."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 600:
            await JSONResponse({"error": "too long"}, status_code=413)(scope, receive, send)
            return
    try:
        d = json.loads(bytes(body) or b"{}")
        if "lat" in d or "place" in d:
            out = lifelog.add_place(d.get("lat"), d.get("lon"), str(d.get("place") or ""), bool(d.get("leave")))
        else:
            lifelog.add(str(d.get("kind", "note")), d.get("value", ""))
            out = "ok"
        await JSONResponse({"ok": bool(out), "logged": out})(scope, receive, send)
    except Exception as e:  # noqa: BLE001
        await JSONResponse({"error": str(e)[:100]}, status_code=400)(scope, receive, send)


def _life_sampler():
    """Every 2 min: the PC's front window/site into the life log (only changes are stored; no AI)."""
    import base64
    code = base64.b64encode((free_task.WHERE_PY + "\nprint(_where())").encode()).decode()
    while True:
        try:
            r = _pc("/py", {"code": code, "timeout": 4}, timeout=6)
            out = (r.get("stdout") or "").strip() if "error" not in r else ""
            if out and out != "None":
                lifelog.add_pc(out)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(120)


_NEED_AT = [0.0]


def _needs():
    """When small talk comes in and Jarvis needs something (facts to approve, app about to expire), he asks warmly
    instead of the usual line, at most once an hour."""
    if time.time() - _NEED_AT[0] < 3600:
        return None
    say = None
    try:
        if _memory(GLASSES_PENDING):
            say = phrases.say("need_approve")
        else:
            m = re.search(r"stops opening in ([\d.]+) days|(EXPIRED)", _glasses_repo())
            if m and (m.group(2) or float(m.group(1)) < 2):
                say = phrases.say("need_update")
    except Exception:
        return None
    if say:
        _NEED_AT[0] = time.time()
    return say


async def _chat(scope, receive, send, src):
    """Glasses conversation: {"message": str, "history": [{"role": "user"|"assistant", "content": str}]}."""
    body = bytearray()
    async for chunk in Request(scope, receive).stream():
        body += chunk
        if len(body) > 24000:
            await JSONResponse({"error": "too long"}, status_code=413)(scope, receive, send)
            return
    try:
        a = json.loads(body)
        msg = str(a["message"]).strip()[:1000]
        hist = [{"role": "assistant" if h.get("role") == "assistant" else "user", "content": str(h.get("content", ""))[:600]}
                for h in list(a.get("history") or [])[-24:] if isinstance(h, dict)]
        if not msg:
            raise ValueError
        if a.get("forget"):  # "Jarvis, forget everything"
            GLASSES_MEMORY.unlink(missing_ok=True)
            GLASSES_PENDING.unlink(missing_ok=True)
    except (ValueError, KeyError, TypeError):
        await JSONResponse({"error": "need {message, history?}"}, status_code=400)(scope, receive, send)
        return
    t0 = time.time()
    try:
        fast = await asyncio.to_thread(_fast_reply, msg)
    except Exception as e:
        fast = None
        log.warning("CHAT fast path failed: %s", str(e)[:120])
    if fast:
        fast.update(model="instant", code=None, remember=None)
        import chat_agent
        try:
            chat_agent.save_turn(msg, fast["reply"])
        except OSError:
            pass
        log.info("CHAT %s instant %.3fs action=%s", src, time.time() - t0, bool(fast["action"]))
        await JSONResponse(fast)(scope, receive, send)
        return
    facts = _memory()
    system = CHAT_SYSTEM + ("\nSaved facts about the user:\n- " + "\n- ".join(facts) if facts else "")
    import chat_agent
    try:  # awareness: PC front window + page, recent jobs, rules, and screen text when he asks about it
        system += await asyncio.to_thread(chat_agent.awareness, msg, lambda pl: _pc("/py", pl, timeout=6),
                                          getattr(free_task, "PC", {}).get("ocr"))
    except Exception as e:
        log.warning("CHAT awareness failed: %s", str(e)[:120])
    hist = chat_agent.history(hist)
    if LAB_WORDS.search(msg):
        try:
            system += "\nLive lab status:\n" + (await asyncio.to_thread(lab_status))[:1500]
        except Exception as e:
            system += f"\nLive lab status unavailable ({str(e)[:80]})."
    import chat_agent
    if chat_agent.FAIL_WORDS.search(msg):
        jobs = await asyncio.to_thread(chat_agent.recent_jobs)
        if jobs:
            system += "\nRecent jobs (newest last):\n" + jobs
    messages = [{"role": "system", "content": system}, *hist, {"role": "user", "content": msg}]
    r = await asyncio.to_thread(chat_reply, messages)
    if not r.get("code") and not r.get("action") and re.search(
            r"\b(write|build|make|code|create|fix|program)\b.*\b(script|code|program|app|page|website|site|function|bot|tool)\b", msg, re.I):
        r["code"] = msg  # the local model missed an obvious coding ask
        r["reply"] = "Handing that to Claude Code now, I'll ping your phone when it's done."
    if r.get("code") and ("\n" in r["code"] or re.search(r"\bdef |import |;\s*$|\{\s*$", r["code"])):
        r["code"] = msg  # the model wrote code instead of the request: hand over the user's own words
    if r.get("code"):
        def _push(title, body):
            topic = os.environ.get("NTFY_TOPIC", "")
            if topic:
                urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=body[:3500].encode(),
                    method="POST", headers={"Title": title, "Click": f"https://hud.{__import__('local_cfg').DOMAIN}"}), timeout=10).read()
        started = await asyncio.to_thread(chat_agent.start_code, r["code"], _push)
        if not re.fullmatch(r"\d{8}-\d{6}", started):
            r["reply"] = started  # limit or kill switch: say so instead of claiming it started
        log.info("CHAT code hand-off: %s", started[:80])
    if r.get("remember"):
        _remember(r["remember"])
    try:
        chat_agent.save_turn(msg, str(r.get("reply", "")))
    except OSError:
        pass
    log.info("CHAT %s via %s, action=%s", src, r.get("model", "none"), bool(r.get("action")))
    await JSONResponse(r)(scope, receive, send)


if __name__ == "__main__":
    if os.environ.get("JARVIS_PORT", "8765") == "8765":  # the live server only, not deploy's test copy
        import threading
        threading.Thread(target=_life_sampler, daemon=True, name="life-sampler").start()
    uvicorn.run(guarded, host="127.0.0.1", port=int(os.environ.get("JARVIS_PORT", "8765")), access_log=False)
