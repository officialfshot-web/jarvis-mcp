"""free_task: do a job on the user's PC with free models only (Groq gpt-oss-120b, Gemini Flash). No Anthropic APIs.

PLAN: Gemini (fallback Groq) turns the short goal into a detailed spec and picks the mode.
BUILD (the spec lists files): Groq (fallback Gemini) writes every file as JSON; Gemini reviews once and its
  fixes are applied; Jarvis uploads each file base64-chunked through the pc_run_powershell path, decodes it
  with [IO.File]::WriteAllBytes, then opens the result in Chrome. Limit 15 minutes.
ACTION (no files): the model plans PowerShell steps, Jarvis runs them and loops until done. Limit 5 minutes.
Every job is saved to ~/jarvis/jobs/<timestamp>/ (spec.md, files/, result.json).
Stdlib only. Keys: GROQ_API_KEY / GEMINI_API_KEY in /etc/jarvis-mcp.env.
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_STEPS = 15
ACTION_SECONDS = 300
BUILD_SECONDS = 900
FEED_CHARS = 500
CHUNK = 24000  # base64 chars per PowerShell call
MAX_OUT = 65536  # max output tokens of gpt-oss-120b and Gemini Flash
LOG = Path.home() / "jarvis" / "logs" / "free_task.log"
STATS = LOG.with_name("free_task_stats.json")
JOBS = Path.home() / "jarvis" / "jobs"
WORKER = r"$env:USERPROFILE\jarvis-worker"
GROQ_MODEL = os.environ.get("FREE_TASK_GROQ_MODEL", "openai/gpt-oss-120b")
GEMINI_MODEL = os.environ.get("FREE_TASK_GEMINI_MODEL", "gemini-flash-latest")

PLAN_SYS = """You are a senior product designer and front-end architect. Turn the user's short goal for their
Windows PC into a precise spec. Reply with ONLY a JSON object, no prose, no code fences:
{"mode": "build" | "action", "spec": "<markdown spec>", "files": ["<exact absolute Windows path>", ...],
 "open": "<file path or URL to open in Chrome when done, or empty>"}
- "build" when the goal means creating files (pages, apps, scripts, documents): list every file in "files".
  "action" when it only means operating the PC (open apps, type, click, run commands): "files" is [].
- User profile: {home}. Desktop: {desktop}. Use exact full paths inside the profile only (a new folder on the
  Desktop for multi-file projects). Prefer ONE self-contained HTML file (inline CSS/JS, opens from file://,
  no build step, no dependencies except Google Fonts) unless the goal truly needs more.
- Build spec sections: Purpose; Layout (regions, hierarchy, responsive behaviour); Visual style (a deliberate
  art direction with exact hex palette, font families, type scale, spacing, borders, motion); Features;
  Interactions and states; Content (real, specific copy and data, never lorem ipsum); Files (what each holds).
- Quality bar: polished, modern, professional, distinctive. Not generic AI-template output: no default purple
  gradients, no emoji as icons, no hero + three cards, no placeholder text, no fake buttons that do nothing.
- Action spec: a short numbered list of what to do on the PC."""

BUILD_SYS = """You are an expert front-end engineer. Build exactly what the spec describes, complete, working and
polished. Reply with ONLY a JSON object, no prose, no code fences:
{"files": [{"path": "<exact Windows path from the spec>", "content": "<full file content>"}],
 "open": "<path or URL to open in Chrome>", "summary": "<one line>"}
- Every file in full: no TODOs, no placeholders, no "rest of code here", no lorem ipsum.
- Must work by double-clicking the file (file:// URL): no server, no build step, no modules from local paths.
- No console errors. Escape the JSON strings correctly."""

REVIEW_SYS = """You are a strict senior front-end reviewer. Check the files against the spec: JS errors, broken or
missing features, layout and visual problems, accessibility basics, anything that looks like generic AI-template
output. Reply with ONLY a JSON object, no prose, no code fences:
{"ok": true, "notes": "<one line>"} when nothing important needs fixing, otherwise
{"ok": false, "notes": "<one line: what you fixed>", "files": [{"path": "...", "content": "<full corrected file>"}]}
with ONLY the changed files, each written in full."""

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


def _jobs_today() -> list:
    out = []
    for d in JOBS.glob(time.strftime("%Y%m%d") + "-*"):
        try:
            out.append(json.loads((d / "result.json").read_text()))
        except (OSError, ValueError):
            pass
    return out


def stats_line() -> str:
    """One line for lab_status: today's free-model calls, rate-limit hits and jobs."""
    try:
        day = json.loads(STATS.read_text()).get(time.strftime("%Y-%m-%d"), {}) if STATS.exists() else {}
    except (OSError, ValueError):
        day = {}
    jobs = _jobs_today()
    build = sum(j.get("mode") == "build" for j in jobs)
    return (f"Free models today: Groq {day.get('groq', 0)} calls ({day.get('groq_429', 0)} rate-limited), "
            f"Gemini {day.get('gemini', 0)} calls ({day.get('gemini_429', 0)} rate-limited); "
            f"jobs {len(jobs)} ({build} build, {len(jobs) - build} action, {sum(bool(j.get('ok')) for j in jobs)} ok)")


def _blocked(cmd: str, goal: str) -> str | None:
    if "allow destructive" in goal.lower():
        return None
    for pat, why in BLOCK:
        if re.search(pat, cmd, re.IGNORECASE):
            return why
    return None


def _post(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jarvis-free-task/1.0", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


HERE = Path(__file__).parent


def _rules(sys_txt: str, *names: str) -> str:
    """Append rule files like design_rules.md (re-read every call so edits apply at once); skip missing ones."""
    for n in names:
        try:
            sys_txt += f"\n\n{n.split('_')[0].upper()} RULES (mandatory):\n" + (HERE / f"{n}_rules.md").read_text().strip()
        except OSError:
            pass
    return sys_txt


def _groq(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
          temperature: float = 0.1) -> tuple[str, bool]:
    """Returns (text, cut_off)."""
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    body = {"model": GROQ_MODEL, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = _post("https://api.groq.com/openai/v1/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
    c = r["choices"][0]
    return c["message"].get("content") or "", c.get("finish_reason") == "length"


def _gemini(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
            temperature: float = 0.1) -> tuple[str, bool]:
    """Returns (text, cut_off)."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages if m["role"] != "system"]
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
              {"systemInstruction": {"parts": [{"text": sys_txt}]}, "contents": contents, "generationConfig": cfg},
              {"x-goog-api-key": key}, timeout)
    cand = r["candidates"][0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
    return text, cand.get("finishReason") == "MAX_TOKENS"


PROVIDERS = {"groq": _groq, "gemini": _gemini}


def _json(text: str) -> dict:
    """Parse a model's JSON reply, tolerating code fences and prose around it."""
    t = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    a, b = t.find("{"), t.rfind("}")
    data = json.loads(t[a:b + 1] if a >= 0 and b > a else t, strict=False)
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


def _call(order: list, messages: list, deadline: float, temperature: float = 0.2) -> tuple[dict, str]:
    """Long JSON reply from the first provider that works. Cut-off replies are continued and stitched
    (at most 3 times). Returns (parsed_json, provider)."""
    errors = []
    for name in order:
        fn = PROVIDERS[name]
        try:
            msgs, out = list(messages), ""
            for _ in range(4):
                left = deadline - time.time()
                if left < 15:
                    raise TimeoutError("out of time")
                try:
                    # JSON mode only on a fresh reply: a continuation is a fragment, not an object
                    text, cut = fn(msgs, int(min(left, 600)), not out, MAX_OUT, temperature)
                except urllib.error.HTTPError as e:
                    _count(name, limited=e.code == 429)
                    raise RuntimeError(f"HTTP {e.code} {e.read()[:150]!r}") from None
                _count(name)
                out += text
                if not cut:
                    return _json(out), name
                msgs = list(messages) + [{"role": "assistant", "content": out}, {"role": "user", "content":
                        "Your reply was cut off. Continue EXACTLY where it stopped: no repetition, no preamble, "
                        "no code fences."}]
            raise RuntimeError("reply still cut off after 3 continuations")
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:150]}")
    raise RuntimeError("; ".join(errors))


def _ask(messages: list, state: dict, timeout: int) -> list:
    """Action mode: next steps from Groq, falling back to Gemini. Returns a list of step dicts."""
    errors = []
    order = [("gemini", _gemini)] if state.get("groq_off") else [("groq", _groq), ("gemini", _gemini)]
    for name, fn in order:
        try:
            try:
                text, _ = fn(messages, timeout)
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


def _safe_path(p, home: str) -> str | None:
    """Model-chosen paths must be absolute Windows paths inside the user's profile."""
    p = str(p or "").strip().replace("/", "\\")
    if not home or ".." in p or not re.match(r"^[A-Za-z]:\\", p):
        return None
    return p if p.lower().startswith(home.rstrip("\\").lower() + "\\") else None


def _files(data: dict, home: str) -> dict:
    """{path: content} from a model reply, keeping only safe paths."""
    out = {}
    for f in data.get("files") or []:
        if isinstance(f, dict) and isinstance(f.get("content"), str):
            p = _safe_path(f.get("path"), home)
            if p:
                out[p] = f["content"]
    return out


def _save_job(jid: str, goal: str, spec: str, files: dict, result: dict) -> Path:
    d = JOBS / jid
    try:
        (d / "files").mkdir(parents=True, exist_ok=True)
        (d / "spec.md").write_text(f"# Goal\n{goal}\n\n{spec}\n")
        for i, (p, c) in enumerate(files.items()):
            (d / "files" / f"{i}_{p.split(chr(92))[-1]}").write_text(c)
        (d / "result.json").write_text(json.dumps({"goal": goal, **result}, indent=1))
    except OSError as e:
        _log(f"[{jid}] could not save job: {e}")
    return d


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

    def upload(path: str, content: str, jid: str) -> int:
        """Write a file on the PC: base64 chunks into a temp file, then decode with WriteAllBytes.
        File content never appears in a command, only base64 text. Returns the size on disk."""
        data = content.encode("utf-8")
        b64 = base64.b64encode(data).decode()
        tmp = f"$env:TEMP\\jarvis-{jid}.b64"
        for i in range(0, max(len(b64), 1), CHUNK):
            op = "WriteAllText" if i == 0 else "AppendAllText"
            ok, out = run_ps(f"[IO.File]::{op}(\"{tmp}\", '{b64[i:i + CHUNK]}')", 60)
            if not ok:
                raise RuntimeError(f"upload chunk failed: {out[:150]}")
        q = path.replace("'", "''")
        ok, out = run_ps(f"$t=\"{tmp}\"; $p='{q}'; New-Item -ItemType Directory -Force -Path (Split-Path $p) | Out-Null; "
                         f"[IO.File]::WriteAllBytes($p, [Convert]::FromBase64String([IO.File]::ReadAllText($t))); "
                         f"Remove-Item $t; (Get-Item -LiteralPath $p).Length", 60)
        size = out.strip().splitlines()[-1].strip() if ok else ""
        if not size.isdigit() or int(size) != len(data):
            raise RuntimeError(f"write of {path} failed: {out[-150:]}")
        return len(data)

    def build(goal: str, plan: dict, home: str, t0: float, jid: str) -> tuple[bool, str, dict, dict]:
        deadline = t0 + BUILD_SECONDS
        spec, want = str(plan.get("spec", "")), [p for p in plan.get("files", []) if _safe_path(p, home)]
        if not want:
            return False, "plan listed no files inside the user profile", {}, {}
        data, model = _call(["groq", "gemini"], [
            {"role": "system", "content": _rules(BUILD_SYS, "design", "code")},
            {"role": "user", "content": f"Goal: {goal}\n\nSpec:\n{spec}\n\nFiles to create (exact paths):\n"
                                        + "\n".join(want) + f"\nOpen when done: {plan.get('open') or want[0]}"}],
            deadline - 120, temperature=0.4)
        files = _files(data, home)
        _log(f"[{jid}] BUILD via {model}: {', '.join(f'{p} ({len(c)} chars)' for p, c in files.items())}")
        if not files:
            return False, f"{model} returned no usable files", {}, {}
        info = {"build_model": model, "summary": str(data.get("summary", ""))[:200], "review": "skipped"}
        if deadline - time.time() > 150:
            try:
                body = "\n\n".join(f"=== {p} ===\n{c}" for p, c in files.items())
                rev, rmodel = _call(["gemini", "groq"], [
                    {"role": "system", "content": _rules(REVIEW_SYS, "design", "code") +
                     "\nAlso check every DESIGN and CODE RULE above and fix each violation."},
                    {"role": "user", "content": f"Spec:\n{spec}\n\nFiles:\n{body}"}], deadline - 60)
                fixes = {p: c for p, c in _files(rev, home).items() if p.lower() in {k.lower() for k in files}}
                for p, c in fixes.items():
                    files[next(k for k in files if k.lower() == p.lower())] = c
                info["review"] = f"{rmodel}: {'ok' if not fixes else f'fixed {len(fixes)} file(s)'} - " \
                                 f"{str(rev.get('notes', ''))[:150]}"
            except Exception as e:
                info["review"] = f"failed ({str(e)[:120]})"
            _log(f"[{jid}] REVIEW {info['review']}")
        sizes = {p: upload(p, c, jid) for p, c in files.items()}
        target = str(data.get("open") or plan.get("open") or next(iter(files)))
        if not target.lower().startswith(("http://", "https://")) and not _safe_path(target, home):
            target = next(iter(files))
        q = target.replace("'", "''")
        opened, _ = run_ps(f"Start-Process chrome '{q}'", 30)
        if not opened:
            opened, _ = run_ps(f"Start-Process '{q}'", 30)
        info.update(files=[{"path": p, "size": s} for p, s in sizes.items()], open=target, opened=opened)
        main = next(iter(sizes))
        line = (f"built {len(sizes)} file(s): {main} ({sizes[main] / 1024:.1f} KB), review {info['review'][:40]}, "
                f"{'opened in Chrome' if opened else 'could not open it'}")
        return True, line, files, info

    def action(goal: str, spec: str, recipes: str, t0: float, tid: str) -> tuple[bool, str]:
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Goal: {goal}\nPlan:\n{spec or '(none)'}\nSaved recipes: {recipes or '(none)'}"}]
        state: dict = {}
        steps_run = 0
        while True:
            left = ACTION_SECONDS - (time.time() - t0)
            if left <= 5:
                return False, f"timed out after {steps_run} steps"
            if kill.exists():
                return False, f"stopped by kill switch after {steps_run} steps"
            try:
                plan = _ask(messages, state, timeout=int(min(60, left)))
            except Exception as e:
                return False, f"free models unavailable ({e})"[:300]
            _log(f"[{tid}] PLAN via {state.get('model')}: {json.dumps(plan)[:600]}")
            results = []
            for step in plan:
                if not isinstance(step, dict):
                    results.append("ignored a malformed step")
                    continue
                kind = step.get("type")
                if kind == "done":
                    return bool(step.get("ok", True)), str(step.get("summary", "done")).strip()
                if steps_run >= MAX_STEPS:
                    return False, f"hit the {MAX_STEPS}-step limit"
                left = ACTION_SECONDS - (time.time() - t0)
                if left <= 5:
                    return False, f"timed out after {steps_run} steps"
                if kill.exists():
                    return False, f"stopped by kill switch after {steps_run} steps"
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
                             f"Results ({steps_run}/{MAX_STEPS} steps used, {int(ACTION_SECONDS - (time.time() - t0))}s left):\n"
                             + "\n\n".join(results) + "\nNext steps, or done?"})

    def _run(goal: str) -> str:
        t0 = time.time()
        jid = time.strftime("%Y%m%d-%H%M%S")
        _log(f"[{jid}] START goal={goal!r}")
        mode, spec, files, info = "action", "", {}, {}

        def finish(ok: bool, summary: str) -> str:
            line = f"{'success' if ok else 'failure'}: {summary}"[:400]
            secs = round(time.time() - t0)
            _log(f"[{jid}] END {mode} {line} ({secs}s)")
            _save_job(jid, goal, spec, files, {"mode": mode, "ok": ok, "line": line, "seconds": secs, **info})
            return line

        if kill.exists():
            return finish(False, "kill switch is engaged (resume it in the HUD)")
        ok, env = run_ps(f"$env:USERPROFILE; [Environment]::GetFolderPath('Desktop'); "
                         f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1 -ErrorAction SilentlyContinue).BaseName -join ', '", 30)
        if not ok:
            return finish(False, f"PC not reachable ({env[:150]})")
        lines = (env.split("\n", 1)[1] if "\n" in env else "").splitlines() + ["", "", ""]
        home, desktop, recipes = lines[0].strip(), lines[1].strip(), lines[2].strip()
        try:
            plan, pmodel = _call(["gemini", "groq"], [
                {"role": "system", "content": _rules(PLAN_SYS.replace("{home}", home).replace("{desktop}", desktop), "design")},
                {"role": "user", "content": f"Goal: {goal}"}], t0 + 150, temperature=0.5)
        except Exception as e:
            return finish(False, f"plan stage failed ({e})"[:300])
        spec = str(plan.get("spec", ""))
        mode = "build" if plan.get("files") else "action"
        info["plan_model"] = pmodel
        _log(f"[{jid}] SPEC via {pmodel} mode={mode} files={plan.get('files')}")
        if mode == "build":
            try:
                ok, line, files, more = build(goal, plan, home, t0, jid)
                info.update(more)
            except Exception as e:
                ok, line = False, f"build failed ({type(e).__name__}: {e})"[:300]
            return finish(ok, line)
        return finish(*action(goal, spec, recipes, t0, jid))

    @mcp.tool()
    def free_task(goal: str) -> str:
        """Do a whole job on the user's Windows PC using FREE models only (Gemini + Groq gpt-oss-120b, no Claude
        usage). A plan stage writes a detailed spec, then: BUILD mode (anything that creates files: pages, apps,
        scripts) writes complete files to the PC, reviews them once and opens the result in Chrome (max 15 min);
        ACTION mode (open apps, type, click, run commands) runs PowerShell steps (max 15 steps / 5 min).
        Destructive commands are blocked unless the goal says 'allow destructive'. Returns one short line;
        last_result() gives details."""
        return _run(goal)

    @mcp.tool()
    def do_task(goal: str) -> str:
        """Same as free_task (kept for old prompts): hands a whole PC job to free models, zero Claude usage.
        Returns one short line."""
        return _run(goal)

    @mcp.tool()
    def last_result() -> str:
        """3-line summary of the latest free_task job (goal and mode, result, files or where it is saved)."""
        dirs = sorted(JOBS.glob("*-*")) if JOBS.exists() else []
        if not dirs:
            return "No free_task jobs yet."
        d = dirs[-1]
        try:
            r = json.loads((d / "result.json").read_text())
        except (OSError, ValueError):
            return f"Latest job {d.name} has no result yet (still running?)."
        files = ", ".join(f"{f['path']} ({f['size'] / 1024:.1f} KB)" for f in r.get("files", []))
        return (f"{d.name} {r.get('mode')} job ({r.get('seconds')}s): {str(r.get('goal', ''))[:100]}\n"
                f"{r.get('line', '')[:200]}\n"
                f"{('Files: ' + files + ' | ') if files else ''}Review: {r.get('review', 'n/a')[:80]} | Saved: {d}")


if __name__ == "__main__":  # self-check: python3 free_task.py
    assert _json('```json\n{"a": "x\ny"}\n```') == {"a": "x\ny"}
    assert _json('sure! {"files": []} ok') == {"files": []}
    h = r"C:\Users\kev"
    assert _safe_path(r"C:\Users\kev\Desktop\hud.html", h) == r"C:\Users\kev\Desktop\hud.html"
    assert _safe_path(r"C:\Users\kev\..\x.html", h) is None
    assert _safe_path(r"C:\Windows\x.html", h) is None
    assert _safe_path(r"C:\Users\someone\x.html", h) is None
    assert _files({"files": [{"path": h + r"\a.html", "content": "x"}, {"path": "D:\\b", "content": "y"}]}, h) == {h + r"\a.html": "x"}
    assert "CODE RULES" in _rules("x", "design", "code", "missing")
    print("free_task self-check ok")
