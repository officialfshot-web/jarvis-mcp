#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stop agents repeating the same action without changing anything.

An identical Bash command, web fetch or search may run twice; the third identical attempt is blocked
unless a file was edited or written in between (so test -> fix -> test loops still work).
Exit code 2 blocks the tool call and shows stderr to the agent.
"""
import hashlib
import json
import sys
from pathlib import Path

MAX_SAME = 2
CHANGES = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

ev = json.load(sys.stdin)
tool, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
state_file = Path("/tmp/jarvis-guard") / f"{ev.get('session_id', 'none')}.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {"seen": {}}

if tool in CHANGES:
    state["seen"] = {}  # something changed, so repeating a command can now give a different result
else:
    key = hashlib.sha256(f"{tool}\n{json.dumps(inp, sort_keys=True)}".encode()).hexdigest()[:16]
    count = state["seen"].get(key, 0)
    if count >= MAX_SAME:
        print(f"Blocked: this exact {tool} call already ran {count} times with no file changed since. "
              "Running it again will give the same result. Read the earlier output, change the approach, "
              "or stop this step and record the problem in REPORT.md.", file=sys.stderr)
        sys.exit(2)
    state["seen"][key] = count + 1

state_file.parent.mkdir(parents=True, exist_ok=True)
state_file.write_text(json.dumps(state))
