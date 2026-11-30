"""Jarvis: a small MCP server (Streamable HTTP) with shell and file tools.

Runs as the 'jarvis' user; everything it builds lives in ~/work and persists.
Every request must carry  Authorization: Bearer <JARVIS_TOKEN>.
"""
import base64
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
import time
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

TOKEN = os.environ["JARVIS_TOKEN"]
HOSTS = [h.strip() for h in os.environ.get("JARVIS_HOSTS", "127.0.0.1:*,localhost:*").split(",") if h.strip()]
WORK = Path(os.environ.get("JARVIS_WORKDIR", "~/work")).expanduser()
MAX_OUT = int(os.environ.get("JARVIS_MAX_OUT", "5000"))  # chars returned per call (~1.2k tokens) to keep chat context lean

WORK.mkdir(parents=True, exist_ok=True)

mcp = MCPServer(
    "jarvis",
    instructions="""You are connected to Jarvis, the user's home-lab assistant (Proxmox cluster pve1/pve2, an Ubuntu VM, their Windows PC).
What you can do through Jarvis:
- VM: run any shell command (run_command, with sudo), read/write/list files. ~/work persists.
- Jarvis's own code is /opt/jarvis-mcp (git). After editing it, run: sudo /opt/jarvis-mcp/deploy.sh "what changed"
  (tests a copy, swaps it in or rolls back). Never restart jarvis-mcp directly.
- Their PC: see the screen (pc_screenshot), click, type, press keys, scroll, run PowerShell. Prefer pc_run_powershell
  to open apps or URLs; screenshot only when you must see the screen (default width 800; 1280 only for small click targets).
- Build things: mission_start sends an autonomous team (architect, builder, tester, security, ops) that plans, builds,
  tests and deploys on the VM; follow it with mission_status/mission_list. Apps they build go live at
  https://<name>.example.com behind the user's login (publish_app, list_apps, unpublish_app).
- New abilities: forge_tool asks the team to write a new Jarvis tool; it goes live after the user approves it in the HUD.
- Emergency: stop_everything stops all missions and PC control (only the user can resume, in the HUD).
The HUD is https://hud.example.com (missions live, PC screen, lab health, approvals). The lab self-heals and backs up
nightly; the user gets phone alerts.
Be economical: missions use the user's Claude plan, so start one only when they ask for something to be built,
and keep tool output short. In voice conversations, answer briefly and say what you are doing before long actions.""",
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
    with f.open("a" if append else "w") as fh:
        fh.write(content)
    return f"wrote {len(content)} chars to {f}"


@mcp.tool()
def list_dir(path: str = "") -> str:
    """List a directory (default ~/work). Folders end with '/'."""
    d = _path(path) if path else WORK
    return "\n".join(sorted(e.name + ("/" if e.is_dir() else "") for e in d.iterdir())) or "(empty)"


# --- PC tools: control the user's Windows PC through its agent (SSH reverse tunnel to 127.0.0.1:8766) ---
PC_TOKEN = os.environ.get("JARVIS_PC_TOKEN", "")


KILL = Path("/var/lib/jarvis/killswitch")  # present = kill switch engaged; only the HUD removes it


def _pc(path: str, payload: dict | None = None, timeout: int = 60) -> dict:
    if KILL.exists():
        return {"error": "PC control is off: the kill switch is engaged. The human can resume it in the HUD."}
    req = urllib.request.Request(
        "http://127.0.0.1:8766" + path,
        data=json.dumps(payload or {}).encode(),
        headers={"Host": "localhost:8766", "Authorization": f"Bearer {PC_TOKEN}", "Content-Type": "application/json"},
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
        return {"error": f"PC agent unreachable ({e}). The PC may be off, asleep, or not logged in."}


_SHOT = {"w": None}  # width of the last screenshot Claude saw; clicks/scrolls are scaled from it


def _pc_ok(r: dict, what: str) -> str:
    return f"error: {r['error']}" if "error" in r else what


@mcp.tool()
def pc_screenshot(width: int = 800) -> list:
    """Take a screenshot of the user's Windows PC (primary screen). Screenshots are expensive: take one only when you
    must see the screen, not to confirm every action. Coordinates for pc_click/pc_scroll are pixels in THIS image.
    width: 800 by default; use 1280 only for precise clicks on small targets. Prefer pc_run_powershell when no clicking is needed."""
    r = _pc("/screenshot", {"width": width})
    if "error" in r:
        return [f"error: {r['error']}"]
    _SHOT["w"] = r["width"]
    return [Image(data=base64.b64decode(r["image_b64"]), format="jpeg"), f"screenshot {r['width']}x{r['height']}"]


@mcp.tool()
def pc_click(x: int, y: int, button: str = "left", clicks: int = 1) -> str:
    """Click on the user's PC at (x, y) in pc_screenshot image pixels. button: left|right|middle. clicks=2 for double-click."""
    return _pc_ok(_pc("/click", {"x": x, "y": y, "w": _SHOT["w"], "button": button, "clicks": clicks}), f"{button} click x{clicks} at ({x},{y})")


@mcp.tool()
def pc_type(text: str) -> str:
    """Type text on the user's PC into whatever has focus (click the field first). Newlines press Enter."""
    return _pc_ok(_pc("/type", {"text": text}, timeout=120), f"typed {len(text)} chars")


@mcp.tool()
def pc_key(keys: str) -> str:
    """Press a key or shortcut on the user's PC, e.g. 'enter', 'esc', 'ctrl+c', 'ctrl+l', 'alt+tab', 'win', 'win+r', 'ctrl+shift+esc'."""
    return _pc_ok(_pc("/key", {"keys": keys}), f"pressed {keys}")


@mcp.tool()
def pc_scroll(x: int, y: int, amount: int) -> str:
    """Scroll at (x, y) in pc_screenshot pixels. amount: notches, positive = up, negative = down (e.g. -5)."""
    return _pc_ok(_pc("/scroll", {"x": x, "y": y, "w": _SHOT["w"], "amount": amount}), f"scrolled {amount} at ({x},{y})")


@mcp.tool()
def pc_run_powershell(command: str, timeout: int = 120) -> str:
    """Run a PowerShell command on the user's Windows PC as the logged-in user (no admin). Returns exit code and output.
    Prefer this over clicking for things like opening apps or URLs: e.g. Start-Process 'https://example.com'."""
    r = _pc("/run", {"command": command, "timeout": timeout}, timeout=timeout + 15)
    if "error" in r:
        return f"error: {r['error']}"
    if r.get("exit_code") not in (0, None):
        return _lean_fail(f"pc_run_powershell: {command[:200]}", r["exit_code"], r.get("stdout", ""), r.get("stderr", ""))
    return _clip(f"exit code: {r['exit_code']}\n--- stdout ---\n{r['stdout']}\n--- stderr ---\n{r['stderr']}")


# --- Missions: an autonomous Claude Code team (architect, builder, tester, security, ops) ---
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
def mission_start(goal: str, name: str = "", max_actions: int = 100) -> str:
    """Start an autonomous mission. A team of Claude agents (architect -> builder -> tester -> security -> ops)
    plans, builds, tests, reviews and (if needed) runs it on the Jarvis VM, unattended. Describe the goal in plain
    words, including what done looks like. max_actions caps the team's commands/edits (at most 250; use less for
    small jobs). Returns the mission id; check with mission_status. Watch live on the HUD."""
    return _start_mission(goal, name, max_actions)


FORGE_GOAL = """Build a new tool for the Jarvis MCP server, as a plugin file.
Write it ONLY to /opt/jarvis-mcp/plugins/pending/{name}.py. Never write to plugins/active and never restart services:
the human reviews and approves it in the HUD.
Contract: the file defines `def register(mcp):` and, inside it, one or more functions decorated with `@mcp.tool()`.
Each tool has type hints and a clear docstring (Claude reads it to decide when to use the tool), returns a str,
returns "error: ..." instead of raising on expected failures (crashes are caught and logged automatically), and keeps output under 5,000 characters.
Use the standard library, or packages already installed in /opt/jarvis-mcp/venv. Read /opt/jarvis-mcp/server.py
to match how existing tools are written.
Also write tests/test_{name}.py in the workspace that loads the plugin with a small fake `mcp` object and calls the
tool functions; run them with /opt/jarvis-mcp/venv/bin/python.
What the tool must do: {what}
Done = the plugin is in plugins/pending, tests pass, security says SHIP, and REPORT.md says what the tool does and
any risk the human should weigh before approving. No ops step."""


@mcp.tool()
def forge_tool(name: str, what_it_does: str) -> str:
    """Ask the engineering team to build a NEW Jarvis tool (a plugin) when Jarvis lacks a capability.
    It runs as a mission. The tool is NOT installed until the human approves it in the HUD; after approval it
    appears in new conversations. name: short snake_case, e.g. 'weather' or 'proxmox_vms'."""
    name = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_")[:40] or "tool"
    return _start_mission(FORGE_GOAL.format(name=name, what=what_it_does), f"Forge: {name}")


def _start_mission(goal: str, name: str = "", max_actions: int = 100) -> str:
    if KILL.exists():
        return "Not started: the kill switch is engaged. The human can resume it in the HUD."
    # Usage guards: missions share the human's Claude plan limits.
    all_m = [json.loads(p.read_text()) for p in MISSIONS.glob("*/mission.json")]
    busy = [m["id"] for m in all_m if m["status"] in ("queued", "running")]
    if busy:
        return f"Not started: mission {busy[0]} is still running (one at a time). Use mission_status or mission_stop."
    today = time.strftime("%Y%m%d")
    started_today = sum(1 for m in all_m if m["id"].startswith(today))
    if started_today >= MISSIONS_PER_DAY:
        return f"Not started: daily limit of {MISSIONS_PER_DAY} missions reached (set JARVIS_MISSIONS_PER_DAY to change)."
    slug = "".join(c if c.isalnum() else "-" for c in (name or goal).lower())[:30].strip("-") or "mission"
    mid = time.strftime("%Y%m%d-%H%M%S-") + slug
    root = MISSIONS / mid
    (root / "workspace").mkdir(parents=True)
    (root / "mission.json").write_text(json.dumps(
        {"id": mid, "name": name or goal[:60], "goal": goal, "status": "queued", "created": time.time(),
         "max_actions": max(10, min(int(max_actions), 250))}, indent=2))
    r = subprocess.run(
        ["sudo", "systemd-run", f"--unit=jarvis-mission-{mid}", "--uid=jarvis", "--gid=jarvis",
         "--setenv=HOME=/home/jarvis", "--collect", "--quiet",
         f"--property=RuntimeMaxSec={MISSION_MAX_MINUTES * 60}",
         "/opt/jarvis-mcp/venv/bin/python", "/opt/jarvis-mcp/mission.py", mid],
        capture_output=True, text=True)
    if r.returncode != 0:
        return f"failed to start mission: {r.stderr.strip()}"
    return f"Mission {mid} started. Workspace: {root / 'workspace'}"


@mcp.tool()
def mission_status(mission_id: str, lines: int = 15) -> str:
    """Status of a mission: state, current team member, recent activity, and the final REPORT.md when done."""
    m = _mission(mission_id)
    out = [f"{m['id']}: {m['status']} (stage: {m.get('stage', '-')})", f"goal: {m['goal']}"]
    if m.get("cost_usd") is not None:
        out.append(f"turns: {m.get('turns')}, cost: ${m['cost_usd']:.2f}")
    out += ["--- recent activity ---", *_feed_tail(mission_id, lines)]
    report = MISSIONS / mission_id / "workspace" / "REPORT.md"
    if report.exists():
        out += ["--- REPORT.md ---", report.read_text()]
    return _clip("\n".join(out))


@mcp.tool()
def mission_list() -> str:
    """List all missions, newest first, with their status."""
    rows = []
    for p in sorted(MISSIONS.glob("*/mission.json"), reverse=True)[:30]:
        m = json.loads(p.read_text())
        rows.append(f"{m['id']}  [{m['status']}]  {m['name']}")
    return "\n".join(rows) or "(no missions yet)"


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

    hosts = {"router": ("192.168.1.1", 8291), "pve1": ("192.168.1.114", 8006),
             "pve2": ("192.168.1.115", 8006), "internet": ("1.1.1.1", 443)}
    out.append("Network: " + ", ".join(f"{n} {probe(*hp)}" for n, hp in hosts.items()))
    if KILL.exists():
        out.append("PC: control off (kill switch ON)")
    else:
        r = _pc("/ping", {}, timeout=4)
        out.append(f"PC: online ({r.get('host', '?')})" if r.get("ok") else f"PC: offline - {str(r.get('error', ''))[:80]}")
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
    out.append("Kill switch: " + ("ON" if KILL.exists() else "off"))
    return "\n".join(out)


@mcp.tool()
def publish_app(name: str, port: int) -> str:
    """Put an app running on the Jarvis VM (listening on 127.0.0.1:<port>, port 9000-9499) online at
    https://<name>.example.com. Only the owner can open it: Cloudflare asks for their email login."""
    r = subprocess.run(["sudo", "/usr/local/sbin/jarvis-publish", name, str(port)], capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


@mcp.tool()
def list_apps() -> str:
    """List apps published at *.example.com."""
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


@mcp.tool()
def mission_stop(mission_id: str) -> str:
    """Stop a running mission immediately. Work done so far stays in its workspace."""
    return _stop_mission(mission_id)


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

PLUGINS = Path("/opt/jarvis-mcp/plugins")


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
        if cf_ip and not _ip_allowed(cf_ip):
            log.warning("DENY ip %s %s %s", src, scope["method"], scope["path"])
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        if not secrets.compare_digest(headers.get(b"authorization", b""), EXPECTED):
            log.warning("DENY token %s %s %s", src, scope["method"], scope["path"])
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        log.info("ALLOW %s %s %s", src, scope["method"], scope["path"])
    await app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(guarded, host="127.0.0.1", port=int(os.environ.get("JARVIS_PORT", "8765")), access_log=False)
