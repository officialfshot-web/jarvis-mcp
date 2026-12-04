"""Jarvis phone alerts: run every minute by a systemd timer; pushes changes to ntfy.

Alerts on: mission finished/failed/stopped, a forged tool waiting for approval,
and a lab host or service down for 2 checks in a row (plus a message when it recovers).
Usage: alerts.py            normal check
       alerts.py --test     send one test notification
"""
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TOPIC = os.environ["NTFY_TOPIC"]
from local_cfg import DOMAIN, LAB  # noqa: E402
HUD = f"https://hud.{DOMAIN}"
STATE = Path("/var/lib/jarvis-alerts/state.json")
MISSIONS = Path("/home/jarvis/missions")
PENDING = Path("/opt/jarvis-mcp/plugins/pending")
HOSTS = {"Router": LAB["router"], "pve1": LAB["pve1"], "pve2": LAB["pve2"], "Internet": LAB["internet"]}
HEAL_LOG = Path("/var/lib/jarvis-alerts/heal.jsonl")
MAX_FIXES_PER_HOUR = 3


def http_status(url: str, post: bool = False) -> int:
    req = urllib.request.Request(url, data=b"{}" if post else None, method="POST" if post else "GET")
    try:
        return urllib.request.urlopen(req, timeout=8).status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


# Healthy = answering a real request. The app itself rejects unauthenticated calls (401/403), which proves it's alive.
SERVICES = {
    "Jarvis server": ("jarvis-mcp", lambda: http_status("http://127.0.0.1:8765/mcp", post=True) == 401),
    "HUD": ("jarvis-hud", lambda: http_status("http://127.0.0.1:8770/api/state") == 200),
    "Cloudflare tunnel": ("cloudflared", lambda: 400 <= http_status(f"https://jarvis.{DOMAIN}/mcp", post=True) < 500),
}


def heal_log(what: str, result: str):
    HEAL_LOG.parent.mkdir(parents=True, exist_ok=True)
    with HEAL_LOG.open("a") as f:
        f.write(json.dumps({"t": time.time(), "what": what, "result": result}) + "\n")
    HEAL_LOG.chmod(0o644)


def may_fix(st: dict, name: str) -> bool:
    """At most MAX_FIXES_PER_HOUR attempts per problem; records the attempt."""
    recent = [t for t in st.setdefault("fixes", {}).get(name, []) if time.time() - t < 3600]
    if len(recent) >= MAX_FIXES_PER_HOUR:
        st["fixes"][name] = recent
        return False
    st["fixes"][name] = recent + [time.time()]
    return True


def push(title: str, message: str, priority: str = "default", tags: str = "", actions: str = ""):
    headers = {"Title": title, "Priority": priority, "Tags": tags, "Click": HUD}
    if actions:
        headers["Actions"] = actions
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=message.encode(), method="POST", headers=headers)
    urllib.request.urlopen(req, timeout=10).read()


PLUGINS = Path("/opt/jarvis-mcp/plugins")
INCIDENTS = Path("/var/lib/jarvis-alerts/incidents.json")


def run_learned_rule(unit: str) -> bool:
    """Run an approved heal rule (written by a repair mission, approved in the HUD) if one exists for this unit."""
    f = PLUGINS / "active" / f"heal_{unit}.sh"
    manifest = PLUGINS / "approved.json"
    approved = json.loads(manifest.read_text()) if manifest.exists() else {}
    if not f.exists() or approved.get(f.name) != hashlib.sha256(f.read_bytes()).hexdigest():
        return False
    subprocess.run(["bash", str(f)], capture_output=True, timeout=120)
    return True


def open_incident(name: str, unit: str):
    log = subprocess.run(["journalctl", "-u", unit, "-n", "30", "--no-pager", "-o", "short-iso"],
                         capture_output=True, text=True).stdout[-4000:]
    items = json.loads(INCIDENTS.read_text()) if INCIDENTS.exists() else []
    if any(i["unit"] == unit and i["status"] in ("open", "investigating") for i in items):
        return
    items.append({"id": f"{int(time.time())}-{unit}", "what": name, "unit": unit, "created": time.time(),
                  "status": "open", "log": log})
    INCIDENTS.write_text(json.dumps(items[-50:], indent=2))
    shutil.chown(INCIDENTS, "jarvis", "jarvis")  # the HUD (user jarvis) updates the status


LAT = {}  # (host, port) -> connect time in ms from this run's check
ALPHA, WARMUP, SD, FLOOR_MS, ADOPT = 0.05, 30, 3, 20, 60  # see slow_step


def up(host: str, port: int) -> bool:
    t = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=2):
            LAT[(host, port)] = (time.perf_counter() - t) * 1000
            return True
    except OSError:
        return False


def slow_step(b: dict, x: float) -> str:
    """One latency sample x (ms) against the host's own moving baseline b (mean m, variance v, samples n).
    Moving average: m += a(x - m); moving variance: v = (1 - a)(v + a(x - m)^2), a = 0.05 (about the last 20 minutes).
    Slow = x above m + max(3 sd, 20 ms, m): well outside its usual spread, at least +20 ms and at least 2x.
    Slow samples don't move the baseline; after 60 slow minutes in a row the new speed becomes normal.
    Returns "slow" (2nd slow minute in a row), "normal" (recovered after an alert), "adopted", or ""."""
    m, v, n, streak = b.get("m", x), b.get("v", 0.0), b.get("n", 0), b.get("streak", 0)
    slow = n >= WARMUP and x > m + max(SD * math.sqrt(v), FLOOR_MS, m)
    if slow:
        b["streak"] = streak + 1
        if b["streak"] >= ADOPT:
            b.update(m=x, v=0.0, streak=0)
            return "adopted"
        return "slow" if b["streak"] == 2 else ""
    d = x - m
    b.update(m=m + ALPHA * d, v=(1 - ALPHA) * (v + ALPHA * d * d), n=n + 1, streak=0)
    return "normal" if streak >= 2 else ""


def dur(s: float) -> str:
    s = int(s)
    return f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60}m"


def inbox_push():
    """Push new Jarvis inbox lines (watchdog rollbacks, selftest problems, stuck vm_task jobs) to the phone."""
    from pathlib import Path
    ib, mark = Path("/home/jarvis/work/data/jarvis_inbox.md"), Path("/var/lib/jarvis/inbox.offset")
    try:
        data = ib.read_text() if ib.exists() else ""
        off = int(mark.read_text()) if mark.exists() else len(data)
        new = data[off:].strip() if off <= len(data) else data.strip()
        if new:
            push("Jarvis needs a look", new[-900:], "high", "warning")
        mark.write_text(str(len(data)))
    except Exception:
        pass


def main():
    inbox_push()
    if "--test" in sys.argv:
        push("Jarvis alerts are on", "You'll hear from me when a mission lands, a tool needs approval, or something goes down.",
             tags="white_check_mark")
        return
    first_run = not STATE.exists()
    st = json.loads(STATE.read_text()) if STATE.exists() else {"missions": {}, "pending": [], "fails": {}}

    # Missions: notify on the transition out of running
    for p in MISSIONS.glob("*/mission.json"):
        m = json.loads(p.read_text())
        before = st["missions"].get(m["id"])
        if not first_run and before in (None, "queued", "running") and m["status"] in ("done", "failed", "stopped"):
            took = dur((m.get("finished") or time.time()) - (m.get("started") or m["created"]))
            if m["status"] == "done":
                push(f"Mission done: {m['name']}", f"Finished in {took}, {m.get('turns', '?')} turns. Report is in the HUD.",
                     tags="white_check_mark")
            else:
                push(f"Mission {m['status']}: {m['name']}", f"After {took}. Check the HUD for what happened.",
                     priority="high", tags="warning")
        st["missions"][m["id"]] = m["status"]

    # Forged tools waiting for approval
    pending = sorted(f.name for f in [*PENDING.glob("*.py"), *PENDING.glob("heal_*.sh")])
    for name in set(pending) - set(st["pending"]):
        if not first_run:
            push("Tool waiting for your approval", f"{name} is ready. Review the code and approve it in the HUD.",
                 priority="high", tags="hammer_and_wrench")
    st["pending"] = pending

    # Hosts: nothing to fix from here, just watch them
    checks = {name: up(*addr) for name, addr in HOSTS.items()}

    # Self-heal: services that don't answer get restarted (within the hourly limit), then re-checked
    for name, (unit, healthy) in SERVICES.items():
        ok = healthy()
        if not ok and name == "Cloudflare tunnel" and not checks["Internet"]:
            checks[name] = False  # internet is down; restarting the tunnel won't help
            continue
        if not ok:
            if may_fix(st, name):
                subprocess.run(["systemctl", "restart", unit])
                time.sleep(8)
                ok = healthy()
                how = "restarted"
                if not ok and run_learned_rule(unit):  # tier 1 also runs fixes the team learned and you approved
                    time.sleep(5)
                    ok, how = healthy(), "restarted and ran the learned fix"
                heal_log(name, f"{how}, answering again" if ok else f"{how}, still not answering")
                if ok:
                    push(f"Fixed: {name}", f"{name} stopped answering. I {how} and it's back.", tags="wrench")
            elif not st.setdefault("gave_up", {}).get(name):
                st["gave_up"][name] = True
                heal_log(name, f"gave up after {MAX_FIXES_PER_HOUR} restarts this hour")
                open_incident(name, unit)
                push(f"Gave up fixing {name}", f"Restarted {MAX_FIXES_PER_HOUR} times this hour and it keeps failing. "
                     "Tap Investigate to send the repair team (uses tokens, max 40 actions).",
                     priority="urgent", tags="rotating_light", actions=f"view, Investigate, {HUD}/#needs, clear=true")
        if ok:
            st.setdefault("gave_up", {}).pop(name, None)
        checks[name] = ok

    # Self-heal: disk nearly full -> clear logs, package caches and old guard state
    used = shutil.disk_usage("/")
    if used.used / used.total > 0.85 and may_fix(st, "Disk"):
        for cmd in (["journalctl", "--vacuum-size=200M"], ["apt-get", "clean"],
                    ["find", "/tmp/jarvis-guard", "-mtime", "+2", "-delete"]):
            subprocess.run(cmd, capture_output=True)
        after = shutil.disk_usage("/")
        heal_log("Disk", f"cleaned, {round(100 * after.used / after.total)}% used")
        push("Fixed: disk space", f"The VM disk was over 85% full. Cleaned logs and caches, now "
             f"{round(100 * after.used / after.total)}% used.", tags="broom")

    # Self-heal: a mission still marked running whose runner is gone (e.g. after a reboot) -> mark it failed
    for p in MISSIONS.glob("*/mission.json"):
        m = json.loads(p.read_text())
        if m["status"] in ("queued", "running") and time.time() - m["created"] > 90:
            alive = subprocess.run(["systemctl", "is-active", "--quiet", f"jarvis-mission-{m['id']}"]).returncode == 0
            if not alive:
                m.update(status="failed", finished=time.time(), stop_reason="runner stopped unexpectedly")
                p.write_text(json.dumps(m, indent=2))
                st["missions"][m["id"]] = "failed"
                heal_log(f"Mission {m['name']}", "runner was gone; marked failed so new missions can start")
                push(f"Mission failed: {m['name']}", "Its runner stopped unexpectedly (maybe a reboot). "
                     "Marked it failed so new missions can start.", priority="high", tags="warning")

    for name, ok in checks.items():
        fails = 0 if ok else st["fails"].get(name, 0) + 1
        if fails == 2:
            push(f"{name} is down", f"{name} has not answered for 2 minutes.", priority="urgent", tags="rotating_light")
        if ok and st["fails"].get(name, 0) >= 2:
            push(f"{name} is back", f"{name} is answering again.", tags="white_check_mark")
        st["fails"][name] = fails
        x = LAT.get(HOSTS.get(name))
        if ok and x is not None:  # getting slow, before it goes down
            b = st.setdefault("lat", {}).setdefault(name, {})
            usual = b.get("m", x)
            what = slow_step(b, x)
            if what == "slow":
                push(f"{name} is getting slow", f"{name} answers in {x:.0f} ms, usually {usual:.0f} ms. "
                     "Still up; this often comes before an outage.", priority="high", tags="snail")
            elif what == "normal":
                push(f"{name} is back to normal speed", f"Now {x:.0f} ms (usually {usual:.0f} ms).",
                     tags="white_check_mark")
            elif what == "adopted":
                push(f"{name} is consistently slower", f"An hour at about {x:.0f} ms (was {usual:.0f} ms). "
                     "Treating that as its new normal.", tags="information_source")

    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st))


if __name__ == "__main__":
    main()
