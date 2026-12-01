"""Runs one Jarvis mission: the lead Claude Code agent plus its subagent team, unattended.

Usage (started by the Jarvis server via systemd-run, as user jarvis):  mission.py <mission-id>
Writes into /home/jarvis/missions/<id>/:
  mission.json   status and metadata (read by the HUD and the mission_* tools)
  events.jsonl   raw Claude Code stream-json events
  feed.jsonl     readable live feed: {"t", "who", "kind", "text"} per line
  workspace/     the project; agents write PLAN.md, TEST_REPORT.md, SECURITY_REVIEW.md, REPORT.md here
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

CLAUDE = "/home/jarvis/.local/bin/claude"
LEAD_PROMPT = Path("/opt/jarvis-mcp/team/lead-prompt.md")
MISSIONS = Path("/home/jarvis/missions")

mid = sys.argv[1]
root = MISSIONS / mid
ws = root / "workspace"
meta_path = root / "mission.json"
meta = json.loads(meta_path.read_text())


def save(**changes):
    meta.update(changes)
    tmp = meta_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=2))
    tmp.replace(meta_path)


feed = (root / "feed.jsonl").open("a", buffering=1)
raw = (root / "events.jsonl").open("a", buffering=1)


def say(who: str, kind: str, text: str):
    text = " ".join(str(text).split())
    if text:
        feed.write(json.dumps({"t": time.time(), "who": who, "kind": kind, "text": text[:600]}) + "\n")


def short_input(name: str, inp: dict) -> str:
    for key in ("command", "description", "file_path", "pattern", "url", "query", "prompt"):
        if key in inp:
            return f"{name}: {inp[key]}"
    return name


agent_of_tool_use: dict[str, str] = {}  # Task/Agent tool_use id -> subagent name
# Hard cap on agent actions (commands, edits, lookups) across the whole team; the runner stops the mission past it.
MAX_ACTIONS = int(meta.get("max_actions") or os.environ.get("JARVIS_MISSION_MAX_ACTIONS", "100"))
actions = 0
edited: set[str] = set()  # files the team wrote or edited (for the auto-report)


def handle(ev: dict):
    t = ev.get("type")
    parent = ev.get("parent_tool_use_id")
    who = agent_of_tool_use.get(parent, "lead") if parent else "lead"
    if t == "system" and ev.get("subtype") == "init":
        save(session_id=ev.get("session_id"), model=ev.get("model"))
        say("system", "start", f"Mission started (model {ev.get('model')})")
    elif t == "assistant":
        for part in ev.get("message", {}).get("content", []):
            if part.get("type") == "text":
                say(who, "say", part.get("text", ""))
            elif part.get("type") == "tool_use":
                name, inp = part.get("name", ""), part.get("input", {}) or {}
                if name in ("Task", "Agent"):
                    sub = inp.get("subagent_type", "agent")
                    agent_of_tool_use[part.get("id")] = sub
                    save(stage=sub)
                    say(who, "handoff", f"→ {sub}: {inp.get('description') or inp.get('prompt', '')}")
                else:
                    global actions
                    actions += 1
                    save(actions=actions)
                    say(who, "tool", short_input(name, inp))
                    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit") and inp.get("file_path"):
                        edited.add(inp["file_path"])
    elif t == "result":
        save(
            result=ev.get("result", ""),
            cost_usd=ev.get("total_cost_usd"),
            turns=ev.get("num_turns"),
            is_error=ev.get("is_error", False),
        )
        say("system", "done", "Mission finished" + (" with an error" if ev.get("is_error") else ""))


save(status="running", started=time.time(), stage="lead")
cmd = [
    CLAUDE, "-p", meta["goal"],
    "--output-format", "stream-json", "--verbose",
    "--model", "opus",
    "--append-system-prompt", LEAD_PROMPT.read_text(),
    "--dangerously-skip-permissions",
]
proc = subprocess.Popen(cmd, cwd=ws, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
over_budget = False
for line in proc.stdout:
    raw.write(line)
    try:
        handle(json.loads(line))
    except (ValueError, AttributeError):
        say("system", "log", line)
    if actions > MAX_ACTIONS:
        over_budget = True
        say("system", "stopped", f"Stopped: action budget of {MAX_ACTIONS} used up")
        proc.terminate()
        break
code = proc.wait()

report = ws / "REPORT.md"


def auto_report():
    """Zero-token fallback: when the team ends without REPORT.md, the runner writes a short one itself."""
    if over_budget:
        why = f"action budget of {MAX_ACTIONS} used up"
    elif meta.get("is_error") or code != 0:
        why = "agent error: " + (" ".join(str(meta.get("result") or f"exit code {code}").split()))[:300]
    else:
        why = "the team finished without writing a report"
    out = ["# Auto-report (written by the runner, not the team)", "",
           f"- Stopped because: {why}",
           f"- Last stage: {meta.get('stage', '?')}",
           f"- Actions: {actions}/{MAX_ACTIONS}; cost: ${meta.get('cost_usd') or 0:.2f}"]
    docs = sorted(p.name for p in ws.glob("*.md") if p.name != "REPORT.md")
    if docs:
        out.append("- Docs in workspace: " + ", ".join(docs))
    if edited:
        out += ["", "## Files changed"] + [f"- {f}" for f in sorted(edited)[:25]]
    try:
        log = subprocess.run(["git", "-C", str(ws), "log", "--oneline", "-8"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if log:
            out += ["", "## Recent commits", "```", log, "```"]
    except Exception:
        pass
    try:
        tail = [json.loads(l) for l in (root / "feed.jsonl").read_text().splitlines()[-15:]]
        out += ["", "## Last activity"] + [f"- [{e['who']}] {e['text'][:160]}" for e in tail if e.get("who") != "system"]
    except Exception:
        pass
    out += ["", "## Next step", f"Resume from the {meta.get('stage', '?')} stage; finished work is in the files above."]
    report.write_text("\n".join(out) + "\n")


auto = not report.exists()
if auto:
    try:
        auto_report()
    except Exception as e:
        say("system", "log", f"auto-report failed: {e}")
status = "stopped" if over_budget else "done" if code == 0 and not meta.get("is_error") else "failed"
save(status=status, finished=time.time(), exit_code=code, has_report=report.exists(), auto_report=auto,
     stop_reason="action budget" if over_budget else None)
say("system", status, f"Status: {status}" + (" (auto-report written)" if auto and report.exists() else "" if report.exists() else " (no REPORT.md)"))
