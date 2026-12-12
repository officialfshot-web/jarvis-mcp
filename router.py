"""Jarvis router: one front door for plain-English commands (phone now, glasses/voice later).
Picks which Jarvis tool a command needs, then runs it. Fast rules first (0 tokens); only unclear commands cost
one small model call (free models -> local -> Claude, via free_task._call). Every pick is logged."""
import json
import re
import time
from pathlib import Path

import free_task as ft

KILL = Path("/var/lib/jarvis/killswitch")

MENU = {
    "stop": "EMERGENCY kill switch: stop everything (only when clearly asked to stop/abort/kill everything)",
    "watch": "keep an eye on something and notify later: reminders at a time, tell me when a page changes, "
             "ping me if a server/node goes down, alert when glasses see something",
    "scan": "scan a website for trackers / what it collects (needs a URL or domain)",
    "pc": "do something on the Windows PC now: open apps or sites, play music, type, click, run commands, "
          "build or edit files, anything else",
}

RULES = [  # (tool, regex) checked in order; cheap and predictable
    ("stop", r"^\s*(stop everything|kill switch|abort (all|everything)|emergency stop)\b"),
    ("watch", r"\b(remind me|reminder|tell me when|let me know when|notify me|ping me if|alert me|watch (for|my)"
              r"|keep an eye)\b"),
    ("scan", r"\b(scan|trackers?|tracking)\b.*\b([a-z0-9-]+\.[a-z]{2,})\b"),
]

# Words that could mean watch/scan/stop. Without any of them the only possible pick is "pc", so no model call.
CUES = re.compile(r"\b(?:remind|reminder|when|notify|alert|ping|watch|eye on|monitor|scan|trackers?|tracking|every|"
                  r"later|tomorrow|tonight|morning|at \d|in \d+|stop|abort|kill|emergency|changes?|goes down|down)\b", re.I)

SYSTEM = ("You route one spoken command to one tool. Tools:\n" +
          "\n".join(f"- {k}: {v}" for k, v in MENU.items()) +
          '\nReply ONLY JSON {"tool": "<name>", "arg": "<what to pass the tool, usually the command itself; '
          'for scan just the URL>"}. If unsure, choose pc. Never choose stop unless explicitly asked.')


def pick(text: str) -> tuple:
    """-> (tool, arg, how). how = 'rule' or the provider name."""
    t = text.strip()
    for tool, rx in RULES:
        m = re.search(rx, t, re.I)
        if m:
            return tool, (m.group(2) if tool == "scan" else t), "rule"
    if ft.audio_intent(t) or ft.yt_intent(t) or ft.quick_intent(t) or not CUES.search(t):
        return "pc", t, "rule"  # a known PC command, or no hint of watch/scan/stop: skip the routing model call
    job = {"tokens": {}, "providers": {}, "partial": {}}
    try:
        d = ft._call(list(ft.PROVIDERS), [{"role": "system", "content": SYSTEM},
                                          {"role": "user", "content": t}], time.time() + 45, job, "route", cap=20)
        tool = d.get("tool") if d.get("tool") in MENU else "pc"
        if tool == "stop":  # the kill switch only ever fires from an explicit rule match
            tool = "pc"
        return tool, (d.get("arg") or t), job["providers"].get("route", "?")
    except Exception as e:
        ft._log(f"[router] model pick failed, defaulting to pc: {str(e)[:120]}")
        return "pc", t, "default"


def _scan(url: str) -> str:
    ns = {"mcp": type("M", (), {"tool": staticmethod(lambda *a, **k: (lambda f: f))})()}
    exec(Path(__file__).with_name("tools").joinpath("scan_site.py").read_text(), ns)
    return ns["scan_site"](url=url)


def route(text: str) -> str:
    tool, arg, how = pick(text)
    ft._log(f"[router] {text[:80]!r} -> {tool} ({how})")
    if tool == "stop":
        KILL.parent.mkdir(parents=True, exist_ok=True)
        KILL.write_text(json.dumps({"t": time.time(), "reason": "router: " + text[:100]}))
        return "Kill switch engaged. PC control and new jobs are off until you resume in the HUD."
    if tool == "watch":
        import autonomy
        return "Watch: " + str(autonomy.watch(arg))
    if tool == "scan":
        return _scan(arg)
    return ft.DISPATCH(text)  # the PC planner gets your exact words, not the router's rewrite


GLASSES = re.compile(r"^\s*(the )?user asked by voice from their glasses:?\s*", re.I)


def front_door(goal: str):
    """Glasses voice jobs: route them like phone commands. Returns the reply for watch/scan/stop,
    or None for a PC job (the caller then runs its normal PC path with the original goal)."""
    m = GLASSES.match(goal or "")
    if not m or raw_command(goal):
        return None
    text = goal[m.end():].strip()
    tool, arg, how = pick(text)
    ft._log(f"[router:glasses] {text[:80]!r} -> {tool} ({how})")
    if tool == "pc":
        return None
    return route(text)


def raw_command(goal: str) -> bool:
    return False
