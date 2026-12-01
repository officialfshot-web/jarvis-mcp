"""free_task: do a job on the user's PC with free models only (Groq Llama 3.3 70B, fallback Gemini Flash).

Zero Claude usage at runtime: the free model plans PowerShell steps, Jarvis runs them on the PC through the
same path as pc_run_powershell, feeds trimmed output back, and loops until the model says done.
Stdlib only. Keys: GROQ_API_KEY / GEMINI_API_KEY in /etc/jarvis-mcp.env.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_STEPS = 15
MAX_SECONDS = 300
FEED_CHARS = 500
LOG = Path.home() / "jarvis" / "logs" / "free_task.log"
STATS = LOG.with_name("free_task_stats.json")
WORKER = r"$env:USERPROFILE\jarvis-worker"
GROQ_MODEL = os.environ.get("FREE_TASK_GROQ_MODEL", "llama-3.3-70b-versatile")
GEMINI_MODEL = os.environ.get("FREE_TASK_GEMINI_MODEL", "gemini-flash-latest")

SYSTEM = """You control a Windows PC by planning PowerShell steps. Reply with ONLY a JSON object, no prose:
{"steps": [STEP, ...]}  where each STEP is one of
  {"type": "ps", "command": "<one PowerShell command or short script>"}
  {"type": "recipe", "name": "<saved recipe name>", "args": "<text args or empty>"}
  {"type": "done", "ok": true|false, "summary": "<one line: what happened, plus any file path or URL>"}
Rules:
- Runs as the logged-in user, no admin, non-interactive: never wait for input, never open editors that block.
- Return 1-3 steps at a time. After they run you get their output (trimmed) and plan the next ones.
- Prefer a saved recipe when one fits. Use Start-Process to open apps or URLs.
- Never format disks, delete system folders or registry keys, or reboot, unless the goal explicitly allows it.
- When the goal is achieved (or impossible), send a single "done" step. Put any created file path or URL in summary.
"""

# Destructive patterns: blocked unless the goal contains "allow destructive".
_SYS_DIR = r"(?:[a-z]:\\?(?:\s|$|['\"])|[a-z]:\\(?:windows|program files|programdata|users\\?(?:\s|$|['\"]))|\$env:(?:windir|systemroot|programfiles|systemdrive)|system32)"
BLOCK = [
    (r"\bformat(?:-volume)?\b\s+[a-z]:|\bformat-volume\b|\bclear-disk\b|\binitialize-disk\b|\bdiskpart\b", "disk format/wipe"),
    (r"\b(?:remove-item|rm|del|erase|rd|rmdir|ri)\b[^|;]*(?:-r(?:ecurse)?\b|/s\b)[^|;]*" + _SYS_DIR, "recursive delete of a system folder"),
    (r"\b(?:remove-item|rm|del|erase|rd|rmdir|ri)\b[^|;]*" + _SYS_DIR + r"[^|;]*(?:-r(?:ecurse)?\b|/s\b)", "recursive delete of a system folder"),
    (r"\breg(?:\.exe)?\s+delete\b|\bremove-item(?:property)?\b[^|;]*\b(?:hklm|hkcu|hkcr|hku|hkcc|registry)::?", "registry delete"),
    (r"\bbcdedit\b|\bvssadmin\b[^|;]*\bdelete\b|\bcipher\b[^|;]*/w|\bstop-computer\b|\brestart-computer\b|\bshutdown(?:\.exe)?\b", "system-level destructive command"),
]


def _log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def _count(model: str, limited: bool = False) -> None:
    """Bump today's call (and rate-limit) counters for a model. Keeps the last 14 days."""
    try:
        d = json.loads(STATS.read_text()) if STATS.exists() else {}
        day = d.setdefault(time.strftime("%Y-%m-%d"), {})
        day[model] = day.get(model, 0) + 1
        if limited:
            day[model + "_429"] = day.get(model + "_429", 0) + 1
        STATS.parent.mkdir(parents=True, exist_ok=True)
        STATS.write_text(json.dumps({k: d[k] for k in sorted(d)[-14:]}))
    except (OSError, ValueError):
        pass


def stats_line() -> str:
    """One line for lab_status: today's free-model calls and rate-limit hits."""
    try:
        day = json.loads(STATS.read_text()).get(time.strftime("%Y-%m-%d"), {}) if STATS.exists() else {}
    except (OSError, ValueError):
        day = {}
    return (f"Free models today: Groq {day.get('groq', 0)} calls ({day.get('groq_429', 0)} rate-limited), "
            f"Gemini {day.get('gemini', 0)} calls ({day.get('gemini_429', 0)} rate-limited)")


def _blocked(cmd: str, goal: str) -> str | None:
    if "allow destructive" in goal.lower():
        return None
    for pat, why in BLOCK:
        if re.search(pat, cmd, re.IGNORECASE):
            return why
    return None


def _post(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _groq(messages: list, timeout: int) -> str:
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    r = _post("https://api.groq.com/openai/v1/chat/completions",
              {"model": GROQ_MODEL, "messages": messages, "temperature": 0.1,
               "response_format": {"type": "json_object"}, "max_tokens": 1024},
              {"Authorization": f"Bearer {key}"}, timeout)
    return r["choices"][0]["message"]["content"]


def _gemini(messages: list, timeout: int) -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages if m["role"] != "system"]
    r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
              {"systemInstruction": {"parts": [{"text": sys_txt}]}, "contents": contents,
               "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json",
                                    "maxOutputTokens": 1024}},
              {"x-goog-api-key": key}, timeout)
    return r["candidates"][0]["content"]["parts"][0]["text"]


def _ask(messages: list, state: dict, timeout: int) -> list:
    """Get the next steps from Groq, falling back to Gemini. Returns a list of step dicts."""
    errors = []
    order = [("gemini", _gemini)] if state.get("groq_off") else [("groq", _groq), ("gemini", _gemini)]
    for name, fn in order:
        try:
            try:
                text = fn(messages, timeout)
            except urllib.error.HTTPError as e:
                _count(name, limited=e.code == 429)
                raise
            _count(name)
            m = re.search(r"\{.*\}", text, re.DOTALL)
            data = json.loads(m.group(0) if m else text)
            steps = data.get("steps") if isinstance(data, dict) else data
            if not isinstance(steps, list) or not steps:
                raise ValueError("no steps in reply")
            messages.append({"role": "assistant", "content": json.dumps({"steps": steps})})
            state["model"] = name
            return steps
        except urllib.error.HTTPError as e:
            if name == "groq" and e.code == 429:
                state["groq_off"] = True  # rate limited: use Gemini for the rest of this task
            errors.append(f"{name}: HTTP {e.code}")
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    raise RuntimeError("; ".join(errors))


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>|_x000D__x000A_|#< CLIXML", " ", s or "")
    return s.strip()


def _trim(s: str, n: int = FEED_CHARS) -> str:
    s = s.strip()
    return s if len(s) <= n else f"...[{len(s) - n} chars cut]...\n" + s[-n:]


def register(mcp, pc, kill: Path):
    """pc(path, payload, timeout) -> dict is server._pc (the pc_run_powershell path, kill switch included)."""

    def run_ps(command: str, timeout: int) -> tuple[bool, str]:
        r = pc("/run", {"command": command, "timeout": timeout}, timeout=timeout + 15)
        if "error" in r:
            return False, f"error: {r['error']}"
        out = _clean(r.get("stdout", ""))
        err = _clean(r.get("stderr", ""))
        code = r.get("exit_code")
        text = f"exit {code}\n{out}" + (f"\nSTDERR: {err}" if err else "")
        return code in (0, None), text

    def _run(goal: str) -> str:
        t0 = time.time()
        tid = time.strftime("%H%M%S")
        _log(f"[{tid}] START goal={goal!r}")

        def finish(ok: bool, summary: str) -> str:
            line = f"{'success' if ok else 'failure'}: {summary}"[:400]
            _log(f"[{tid}] END {line} ({time.time() - t0:.0f}s)")
            return line

        if kill.exists():
            return finish(False, "kill switch is engaged (resume it in the HUD)")

        ok, recipes = run_ps(f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1 -ErrorAction SilentlyContinue).BaseName -join ', '", 30)
        recipes = recipes.split("\n", 1)[1].strip() if ok and "\n" in recipes else ""
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Goal: {goal}\nSaved recipes: {recipes or '(none)'}"}]
        state: dict = {}
        steps_run = 0
        while True:
            left = MAX_SECONDS - (time.time() - t0)
            if left <= 5:
                return finish(False, f"timed out after {steps_run} steps")
            if kill.exists():
                return finish(False, f"stopped by kill switch after {steps_run} steps")
            try:
                plan = _ask(messages, state, timeout=int(min(60, left)))
            except Exception as e:
                return finish(False, f"free models unavailable ({e})"[:300])
            _log(f"[{tid}] PLAN via {state.get('model')}: {json.dumps(plan)[:600]}")
            results = []
            for step in plan:
                if not isinstance(step, dict):
                    results.append("ignored a malformed step")
                    continue
                kind = step.get("type")
                if kind == "done":
                    return finish(bool(step.get("ok", True)), str(step.get("summary", "done")).strip())
                if steps_run >= MAX_STEPS:
                    return finish(False, f"hit the {MAX_STEPS}-step limit")
                left = MAX_SECONDS - (time.time() - t0)
                if left <= 5:
                    return finish(False, f"timed out after {steps_run} steps")
                if kill.exists():
                    return finish(False, f"stopped by kill switch after {steps_run} steps")
                if kind == "recipe":
                    name = re.sub(r"[^A-Za-z0-9_-]", "", str(step.get("name", "")))
                    args = str(step.get("args", "")).replace("'", "''")
                    cmd = f"& \"{WORKER}\\recipes\\{name}.ps1\" '{args}' 2>&1"
                    label = f"recipe {name}"
                elif kind == "ps":
                    cmd = str(step.get("command", ""))
                    label = "ps"
                else:
                    results.append(f"unknown step type {kind!r}")
                    continue
                steps_run += 1
                why = _blocked(cmd, goal)
                if why:
                    _log(f"[{tid}] #{steps_run} BLOCKED ({why}): {cmd[:300]}")
                    results.append(f"step {steps_run} BLOCKED ({why}); choose a safer approach")
                    break
                ok, out = run_ps(cmd, int(min(120, left - 5)))
                _log(f"[{tid}] #{steps_run} {label} {'ok' if ok else 'FAIL'}: {cmd[:300]!r} -> {_trim(out, 300)!r}")
                results.append(f"step {steps_run} ({label}) {'ok' if ok else 'FAILED'}:\n{_trim(out)}")
                if not ok:
                    break  # let the model react to the failure
            messages.append({"role": "user", "content":
                             f"Results ({steps_run}/{MAX_STEPS} steps used, {int(MAX_SECONDS - (time.time() - t0))}s left):\n"
                             + "\n\n".join(results) + "\nNext steps, or done?"})

    @mcp.tool()
    def free_task(goal: str) -> str:
        """Do a whole job on the user's Windows PC using FREE models only (Groq Llama 3.3 70B, fallback Gemini
        Flash): they plan PowerShell steps and saved recipes, Jarvis runs them and loops until done.
        Uses no Claude usage. Max 15 steps / 5 minutes; destructive commands are blocked unless the goal says
        'allow destructive'. Returns one short line. Prefer this over many pc_* calls."""
        return _run(goal)

    @mcp.tool()
    def do_task(goal: str) -> str:
        """Same as free_task (kept for old prompts): hands a whole PC job to free models, zero Claude usage.
        Returns one short line."""
        return _run(goal)
