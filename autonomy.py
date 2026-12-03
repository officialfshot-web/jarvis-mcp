"""Autonomy (PC only, never the server): phone commands via ntfy and scheduled jobs, both run through free_task.
Phone: send '<PIN> <goal>' to the private ntfy topic JARVIS_CMD_TOPIC. Schedule: ~/work/data/schedule.json
[{"at": "08:00", "goal": "...", "days": "mon,tue"}]  (days optional). Results are pushed to the phone."""
import json, os, threading, time, urllib.request
from pathlib import Path
import free_task as ft
SCHED = Path("/home/jarvis/work/data/schedule.json")
TOPIC, CMD, PIN = os.environ.get("NTFY_TOPIC", ""), os.environ.get("JARVIS_CMD_TOPIC", ""), os.environ.get("JARVIS_CMD_PIN", "")
_ran = {}


def push(title, msg):
    if not TOPIC:
        return
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg[:900].encode(),
                               method="POST", headers={"Title": title}), timeout=10).read()
    except Exception:
        pass


def run(goal, why):
    def go():
        try:
            line = ft.DISPATCH(goal)
        except Exception as e:
            line = f"error: {str(e)[:150]}"
        ft._log(f"[auto:{why}] {goal[:80]} -> {line}")
        push(f"Jarvis ({why})", f"{goal[:120]}\n-> {line}")
    threading.Thread(target=go, daemon=True).start()


def loop():
    since = str(int(time.time()))
    while True:
        try:
            if CMD and PIN:
                with urllib.request.urlopen(f"https://ntfy.sh/{CMD}/json?poll=1&since={since}", timeout=15) as r:
                    for raw in r.read().decode().splitlines():
                        m = json.loads(raw)
                        since = m.get("id", since)
                        t = str(m.get("message", "")).strip()
                        if t.startswith(PIN + " ") and len(t) > len(PIN) + 1:
                            run(t[len(PIN) + 1:].strip(), "phone")
                        elif t:
                            ft._log("[auto:phone] ignored message without the right PIN")
        except Exception:
            pass
        try:
            now = time.localtime()
            hm, today, dow = time.strftime("%H:%M", now), time.strftime("%F", now), time.strftime("%a", now).lower()
            jobs = json.loads(SCHED.read_text()) if SCHED.exists() else []
            for j in jobs:
                k = j.get("at", "") + j.get("goal", "")
                days = j.get("days", "")
                if j.get("at") == hm and _ran.get(k) != today and (not days or dow in days.lower()):
                    _ran[k] = today
                    run(j["goal"], "schedule")
        except Exception:
            pass
        time.sleep(20)


def start():
    threading.Thread(target=loop, daemon=True).start()
