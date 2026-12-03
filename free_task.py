"""free_task: do a job on the user's PC with free models only (Groq gpt-oss-120b / qwen, Gemini Flash). No Anthropic APIs.

PLAN: Gemini (fallback Groq) turns the short goal into a detailed spec and picks the mode.
BUILD (the spec lists files): Groq gpt-oss -> Groq qwen -> Gemini write every file as JSON; Gemini reviews once
  (only if time and token budget allow) and its fixes are applied; Jarvis uploads each file base64-chunked through
  the pc_run_powershell path, decodes it with [IO.File]::WriteAllBytes, then opens the result in Chrome. 15 min.
ACTION (no files): the model plans PowerShell steps, Jarvis runs them and loops until done. 5 min.
design_rules.md goes into plan/build/review of visual jobs, code_rules.md into build/review; action jobs get neither.
Every job (spec, files, even partial ones, tokens, result) is saved to ~/jarvis/jobs/<timestamp>/.
Stdlib only. Keys: GROQ_API_KEY / GEMINI_API_KEY in /etc/jarvis-mcp.env.
"""
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_STEPS = 15
ACTION_SECONDS = 110  # action jobs stop themselves before the 120s AI cap
AI_SECONDS = 120  # do_task never blocks longer; a longer build keeps running and lands in last_result()
RAW_SECONDS = 30
BUSY = threading.Lock()  # one AI job at a time (a repeated call used to start a second copy)
CANCEL = threading.Event()  # set by cancel_task(): the running AI job stops at its next step
PLAN_CALL = 25  # max seconds per plan-stage model call (Gemini overloads used to eat 150s here)
YT_INTENTS = [  # (pattern on the lowercased goal, yt.py command, group holding the argument or 0)
    (r"^(?:play|search(?: for)?|put on|find)\s+(.+?)\s+on (?:youtube|yt)$", "search", 1),
    (r"^(?:youtube|yt)\s+(?:search(?: for)?|play)\s+(.+)$", "search", 1),
    (r"^play (?:my )?(?:youtube|yt)(?: home(?:page)?| feed)?$|^(?:youtube|yt) play_home$", "play_home", 0),
    (r"^(?:pause|stop playing) (?:the )?(?:youtube|yt|video|music)$|^(?:youtube|yt) pause$", "pause", 0),
    (r"^(?:resume|unpause|continue) (?:the )?(?:youtube|yt|video|music)$|^(?:youtube|yt) resume$", "resume", 0),
    (r"^(?:next|skip)(?: (?:youtube|yt))?(?: video| song)?$|^(?:youtube|yt) next$", "next", 0),
    (r"^(?:youtube |yt )?volume (?:to )?(\d{1,3})%?$", "volume", 1),
    (r"^(?:stop|close|quit) (?:youtube|yt)$|^(?:youtube|yt) stop$", "stop", 0),
    (r"^(?:what'?s playing|(?:youtube|yt) status)\??$", "status", 0),
]


def yt_intent(goal: str):
    """(command, arg) when the goal is a plain YouTube request, else None."""
    g = re.sub(r"[.!]+$", "", goal.strip().lower())
    for pat, cmd, grp in YT_INTENTS:
        m = re.match(pat, g)
        if m:
            return cmd, (m.group(grp) if grp else "")
    return None


RAW_CMD = re.compile(r"^\s*(?:[&.$]|[a-z]+-[a-z]+\b|(?:ping|ipconfig|dir|ls|cd|echo|cat|winget|git|py|python|"
                     r"npm|node|tasklist|taskkill|whoami|hostname|systeminfo|netstat|nslookup|curl|choco)\b)", re.I)
OPEN_URL = r"""
import pygetwindow as w,subprocess,time,os,webbrowser
B=lambda:{x._hWnd:x for x in w.getAllWindows() if x.title.endswith(('Google Chrome','Edge','Firefox'))}
a=B();u=URL
import winreg
try:  # the user's default browser (its profile is the signed-in one), in a new window we can find and focus
  pid=winreg.QueryValueEx(winreg.OpenKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice'),'ProgId')[0]
  cmd=winreg.QueryValue(winreg.HKEY_CLASSES_ROOT,pid+r'\shell\open\command')
  exe=cmd.split('"')[1] if cmd.startswith('"') else cmd.split()[0]
except OSError: exe=''
ch=os.path.expandvars(r'%ProgramFiles%\Google\Chrome\Application\chrome.exe')
if os.path.exists(ch): exe=ch  # always Chrome (never Edge), on the F-shot profile so the profile picker never eats the link
subprocess.Popen([exe,'--profile-directory=Default','--new-window',u]) if exe.lower().endswith('chrome.exe') else (subprocess.Popen([exe,'--new-window',u]) if exe.lower().endswith(('msedge.exe','brave.exe')) else webbrowser.open(u,new=1))
n=None
for _ in range(40):
  time.sleep(0.25);d=[v for h,v in B().items() if h not in a]
  if d: n=d[0];break
n=n or (list(B().values()) or [None])[0]
if n:
  g.press('alt')
  try: n.activate()
  except Exception: pass
  try: n.maximize()
  except Exception: pass
  time.sleep(0.5)
print('opened; front window:',w.getActiveWindowTitle())
"""
# click coords are 0-1000 of the screen; on the lock screen every UI step stops with one clear line
UI_PY = ("import pyautogui as g,sys,ctypes;U=ctypes.windll.user32;U.OpenInputDesktop.restype=ctypes.c_void_p;"
         "U.SwitchDesktop.argtypes=[ctypes.c_void_p];_d=U.OpenInputDesktop(0,0,256);"
         "_d and U.SwitchDesktop(_d) or (print('failed: the PC is locked, sign in on the Lenovo first'),sys.exit(1));"
         "g.FAILSAFE=False;W,H=g.size();")
BUILD_SECONDS = 900
FEED_CHARS = 500
CHUNK = 6000  # base64 chars per call: the agent wraps commands (~3x) and Windows caps a command line at 32k
LOG = Path.home() / "jarvis" / "logs" / "free_task.log"
STATS = LOG.with_name("free_task_stats.json")
JOBS = Path.home() / "jarvis" / "jobs"
WORKER = r"$env:USERPROFILE\jarvis-worker"
# Groq models in preference order, from /etc/jarvis-mcp.env; the first two that Groq's live list serves are used
GROQ_PREFS = [m.strip() for m in os.environ.get(
    "FREE_TASK_GROQ_MODELS", os.environ.get("FREE_TASK_GROQ_MODEL", "openai/gpt-oss-120b")).split(",") if m.strip()]
_GROQ_LIVE: list = []  # resolved [primary, second]; cleared on a 404 so the next call re-resolves
GEMINI_MODEL = os.environ.get("FREE_TASK_GEMINI_MODEL", "gemini-flash-latest")
GEMINI2_MODEL = os.environ.get("FREE_TASK_GEMINI2_MODEL", "gemini-flash-lite-latest")  # own daily quota on the free tier
MAX_OUT = {"groq": 65536, "qwen": 40960, "gemini": 65536, "gemini2": 65536}  # each model's max output tokens
# shortcut: free-tier daily token caps are hardcoded; update them if Groq/Google change their limits
DAILY_TOKENS = {"groq": 200_000, "qwen": 500_000, "gemini": 2_000_000, "gemini2": 2_000_000}
NEAR_LIMIT = 0.9  # skip a provider once it has used this share of its daily tokens
UI_EXT = (".html", ".htm", ".css", ".svg", ".jsx", ".tsx", ".vue")
UI_WORDS = re.compile(r"\b(page|site|website|dashboard|hud|ui|app|landing|html|css|design|game|portfolio|"
                      r"interface|screen|widget|chart|visual)", re.I)

PLAN_SYS = """You are a senior product designer and front-end architect. Turn the user's short goal for their
Windows PC into a precise spec. Reply with ONLY a JSON object, no prose, no code fences:
{"mode": "build" | "action", "ui": true | false, "style_ref": "<one real-world style reference or empty>",
 "spec": "<markdown spec>", "files": ["<exact absolute Windows path>", ...],
 "open": "<file path or URL to open in Chrome when done, or empty>"}
- "build" when the goal means creating files (pages, apps, scripts, documents): list every file in "files".
  "action" when it only means operating the PC (open apps, type, click, run commands): "files" is [].
  "ui" is true when the result is something people look at (page, app, dashboard, game).
- User profile: {home}. Desktop: {desktop}. Use exact full paths inside the profile only (a new folder on the
  Desktop for multi-file projects). Prefer ONE self-contained HTML file (inline CSS/JS, opens from file://,
  no build step, no dependencies except Google Fonts) unless the goal truly needs more.
- For ui builds, name ONE real-world style reference in "style_ref" (e.g. "like Linear's docs", "like a Teenage
  Engineering product page", "like a Bloomberg terminal") and commit to it. The spec opens with one paragraph
  stating that reference, the visual direction, exact hex palette, font pairing and layout.
- Build spec sections: Purpose; Direction (that paragraph); Layout (regions, grid, hierarchy, responsive);
  Features; Interactions and states; Content (real, specific copy and data relevant to the user, never lorem
  ipsum); Files (what each holds). Be detailed: the builder only sees your spec.
- Action spec: a short numbered list of what to do on the PC."""

BUILD_SYS = """You are an expert front-end engineer. Build exactly what the spec describes, complete, working and
polished. Reply with ONLY a JSON object, no prose, no code fences:
{"files": [{"path": "<exact Windows path from the spec>", "content": "<full file content>"}],
 "open": "<path or URL to open in Chrome>", "summary": "<one line: what was built and where>"}
- Build at FULL length: every feature in the spec, finished and rich. Never shorten, abbreviate or skip parts;
  long output is fine (if you get cut off you will be asked to continue).
- Every file in full: no TODOs, no placeholders, no "rest of code here", no lorem ipsum.
- Must work by double-clicking the file (file:// URL): no server, no build step, no modules from local paths.
- No console errors. Escape the JSON strings correctly."""

REVIEW_SYS = """You are a strict senior front-end reviewer. Compare the files against the plan/spec and every rule
below: JS errors, broken or missing features, layout and visual problems, accessibility basics, rule violations.
Reply with ONLY a JSON object, no prose, no code fences:
{"ok": true, "notes": "<one line>"} when nothing important needs fixing, otherwise
{"ok": false, "notes": "<one line: what you fixed>", "files": [{"path": "...", "content": "<full corrected file>"}]}
with ONLY the changed files, each written in full (never shortened)."""

SYSTEM = """You control a Windows PC by planning PowerShell steps. Reply with ONLY a JSON object, no prose:
{"steps": [STEP, ...]}  where each STEP is one of
  {"type": "ps", "command": "<one PowerShell command or short script>"}
  {"type": "recipe", "name": "<saved recipe name>", "args": "<text args or empty>"}
  {"type": "url", "url": "<https://...>"}   opens it in the default browser on the user's desktop
  {"type": "locate", "what": "<thing on screen, e.g. 'the first video thumbnail on the YouTube homepage'>"}
      screenshots the screen and returns its center as x,y on a 0-1000 scale of the screen
  {"type": "click", "x": <0-1000>, "y": <0-1000>, "clicks": 1}   real mouse click in the user's desktop
  {"type": "focus", "app": "<window title or program name>"}   brings that window to the front (launches it if needed)
  {"type": "type", "app": "<window or program>", "text": "<text>", "enter": false}   focuses it, pastes text (newlines kept)
  {"type": "type", "text": "<text>"}   types into whatever already has focus (prefer the app form above)
  {"type": "key", "keys": "<enter | space | k | ctrl+l | alt+tab ...>"}   presses a key or shortcut
  {"type": "wait", "seconds": <1-10>}
  {"type": "title"}   returns the title of the front window (use it to verify, e.g. a playing YouTube video's tab)
  {"type": "done", "ok": true|false, "summary": "<one line: what happened, plus any file path or URL>"}
Rules:
- Shell/PowerShell commands ALWAYS go in a ps step: its output comes back to you. Never open a terminal, Run box or
  Notepad to type commands, and never paste the clipboard. As soon as a step's output answers the goal, send done
  with that output in summary.
- Runs as the logged-in user, no admin. url/locate/click/type/key act on the REAL interactive desktop (pyautogui):
  use them for any UI work (never SendKeys/WScript tricks). locate before clicking anything whose position you
  don't know; wait 3-5s after opening a page.
  Before "done" ok=true for UI goals, verify (title or locate); never claim success you did not check. ps steps must never wait for input or open blocking editors.
- Return 1-3 steps at a time. After they run you get their output (trimmed) and plan the next ones.
- Prefer a saved recipe when one fits. Use the url step for web pages.
- Never format disks, delete system folders or registry keys, or reboot, unless the goal explicitly allows it.
- When the goal is achieved (or impossible), send a single "done" step. Put any created file path or URL in summary.
- Open web pages ONLY with the url step (it brings the browser to the front). Open other apps with Start-Process. Never run interactive programs (cmd, powershell, notepad, python) directly; they block and hang the job.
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


def _stats() -> dict:
    try:
        return json.loads(STATS.read_text()) if STATS.exists() else {}
    except (OSError, ValueError):
        return {}


def _count(model: str, limited: bool = False, tokens: int = 0) -> None:
    """Bump today's call, rate-limit and token counters for a provider. Keeps the last 14 days."""
    try:
        d = _stats()
        day = d.setdefault(time.strftime("%Y-%m-%d"), {})
        day[model] = day.get(model, 0) + 1
        if limited:
            day[model + "_429"] = day.get(model + "_429", 0) + 1
        if tokens:
            day[model + "_tok"] = day.get(model + "_tok", 0) + tokens
        STATS.parent.mkdir(parents=True, exist_ok=True)
        STATS.write_text(json.dumps({k: d[k] for k in sorted(d)[-14:]}))
    except (OSError, ValueError):
        pass


def _near_limit(name: str) -> bool:
    used = _stats().get(time.strftime("%Y-%m-%d"), {}).get(name + "_tok", 0)
    return used >= NEAR_LIMIT * DAILY_TOKENS[name]


def _jobs_today() -> list:
    out = []
    for d in JOBS.glob(time.strftime("%Y%m%d") + "-*"):
        try:
            out.append(json.loads((d / "result.json").read_text()))
        except (OSError, ValueError):
            pass
    return out


def stats_line() -> str:
    """One line for lab_status: today's free-model calls, tokens, rate-limit hits and jobs."""
    day = _stats().get(time.strftime("%Y-%m-%d"), {})
    jobs = _jobs_today()
    build = sum(j.get("mode") == "build" for j in jobs)
    prov = ", ".join(f"{n} {day.get(n, 0)} calls/{day.get(n + '_tok', 0) // 1000}k tok"
                     + (f"/{day[n + '_429']}x429" if day.get(n + "_429") else "") for n in DAILY_TOKENS)
    return (f"Free models today: {prov}; jobs {len(jobs)} ({build} build, {len(jobs) - build} action, "
            f"{sum(bool(j.get('ok')) for j in jobs)} ok)")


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
            sys_txt += f"\n\n{n.upper()} RULES (mandatory):\n" + (HERE / f"{n}_rules.md").read_text().strip()
        except OSError:
            pass
    return sys_txt


def _groq(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
          temperature: float = 0.1, model: str = "") -> tuple[str, bool, int]:
    """Returns (text, cut_off, tokens_used)."""
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    model = model or _groq_models()[0]
    body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if "qwen" in model:
        body["reasoning_format"] = "hidden"  # keep <think> text out of the JSON
    try:
        r = _post("https://api.groq.com/openai/v1/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            _GROQ_LIVE.clear()  # model retired: re-check the live list next call
        raise
    c = r["choices"][0]
    return (c["message"].get("content") or "", c.get("finish_reason") == "length",
            int(r.get("usage", {}).get("total_tokens", 0)))


def _qwen(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
          temperature: float = 0.1) -> tuple[str, bool, int]:
    if not os.environ.get("GROQ_API_KEY"):
        raise RuntimeError("GROQ_API_KEY not set")
    m = _groq_models()
    if len(m) < 2:
        raise RuntimeError("no second Groq model from FREE_TASK_GROQ_MODELS is live")
    return _groq(messages, timeout, json_mode, max_tokens, temperature, m[1])


def _groq_models() -> list:
    """Configured Groq models that Groq currently serves, in preference order (cached until a 404)."""
    if not _GROQ_LIVE:
        r = urllib.request.Request("https://api.groq.com/openai/v1/models", headers={
            "Authorization": f"Bearer {os.environ.get('GROQ_API_KEY', '')}", "User-Agent": "jarvis-free-task/1.0"})
        with urllib.request.urlopen(r, timeout=10) as f:
            live = {m["id"] for m in json.loads(f.read()).get("data", [])}
        _GROQ_LIVE[:] = [m for m in GROQ_PREFS if m in live][:2]
        if not _GROQ_LIVE:
            raise RuntimeError(f"none of FREE_TASK_GROQ_MODELS is live on Groq: {', '.join(GROQ_PREFS)}"[:150])
    return _GROQ_LIVE


def _gemini(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
            temperature: float = 0.1, model: str = "") -> tuple[str, bool, int]:
    """Returns (text, cut_off, tokens_used)."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages if m["role"] != "system"]
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model or GEMINI_MODEL}:generateContent",
              {"systemInstruction": {"parts": [{"text": sys_txt}]}, "contents": contents, "generationConfig": cfg},
              {"x-goog-api-key": key}, timeout)
    cand = r["candidates"][0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
    return text, cand.get("finishReason") == "MAX_TOKENS", int(r.get("usageMetadata", {}).get("totalTokenCount", 0))


def _gemini2(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
             temperature: float = 0.1) -> tuple[str, bool, int]:
    return _gemini(messages, timeout, json_mode, max_tokens, temperature, GEMINI2_MODEL)


PROVIDERS = {"groq": _groq, "qwen": _qwen, "gemini": _gemini, "gemini2": _gemini2}


def _locate(jpeg_b64: str, what: str) -> str:
    """Gemini vision: center of `what` in the screenshot, as 'x=.. y=..' on a 0-1000 scale."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    prompt = (f"Find: {what}. Reply ONLY JSON {{\"found\": true|false, \"x\": <0-1000>, \"y\": <0-1000>, \"note\": \"<5 words>\"}}"
              " where x,y is the CENTER of it, scaled 0-1000 across the image width/height.")
    body = {"contents": [{"role": "user", "parts": [{"inline_data": {"mime_type": "image/jpeg", "data": jpeg_b64}},
                                                       {"text": prompt}]}],
               "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    err = None
    for m in (GEMINI_MODEL, "gemini-flash-lite-latest", GEMINI_MODEL):  # Groq has no vision model; overloads are brief
        try:
            r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                      body, {"x-goog-api-key": key}, 20)
            break
        except urllib.error.HTTPError as e:
            err = e
            if e.code not in (429, 500, 503):
                raise
    else:
        raise err
    _count("gemini", tokens=int(r.get("usageMetadata", {}).get("totalTokenCount", 0)))
    d = _json("".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"] if not p.get("thought")))
    if not d.get("found"):
        return f"not found ({d.get('note', '')})"
    return f"x={int(d['x'])} y={int(d['y'])} ({d.get('note', '')})"


def _json(text: str) -> dict:
    """Parse a model's JSON reply, tolerating code fences and prose around it."""
    t = re.sub(r"```(?:json)?", "", text)
    dec = json.JSONDecoder(strict=False)
    i = t.find("{")
    while i >= 0:  # first complete JSON object; text or a second object after it is ignored
        try:
            data, _ = dec.raw_decode(t, i)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        i = t.find("{", i + 1)
    raise ValueError("no JSON object in reply")


def _http_err(e: urllib.error.HTTPError) -> tuple[float, str]:
    """(retry_after_seconds, short message) from a provider's error reply."""
    try:
        ra = float(e.headers.get("Retry-After") or 5)
    except (TypeError, ValueError):
        ra = 5.0
    try:
        raw = e.read()
        msg = json.loads(raw).get("error", {}).get("message", "") or raw.decode(errors="ignore")
    except Exception:
        msg = ""
    return ra, f"HTTP {e.code} {msg.strip()[:110]}"


def _new_job() -> dict:
    return {"files": {}, "tokens": {}, "providers": {}, "partial": {}, "info": {}}


def _call(order: list, messages: list, deadline: float, job: dict, stage: str,
          temperature: float = 0.2, cap: int = 600) -> dict:
    """Long JSON reply from the first provider that works, rotating on errors and skipping providers near
    their daily token cap. A 429 waits Retry-After (if <= 20s) and retries that provider once. Cut-off replies
    are continued and stitched (up to 3 times). Tokens and the provider used are recorded in job."""
    errors = []
    for name in order:
        if _near_limit(name):
            errors.append(f"{name}: near daily token limit")
            continue
        fn, msgs, out, retried = PROVIDERS[name], list(messages), "", False
        try:
            for _ in range(5):
                left = deadline - time.time()
                if left < 15:
                    raise TimeoutError("out of time")
                try:
                    # JSON mode only on a fresh reply: a continuation is a fragment, not an object
                    t1 = time.time()
                    text, cut, tok = fn(msgs, int(min(left, cap)), not out, MAX_OUT[name], temperature)
                    _log(f"  {stage} {name} {time.time() - t1:.1f}s")
                except urllib.error.HTTPError as e:
                    _count(name, limited=e.code == 429)
                    ra, msg = _http_err(e)
                    if e.code == 429 and not retried and ra <= 20 and deadline - time.time() > ra + 30:
                        retried = True
                        time.sleep(ra)
                        continue
                    raise RuntimeError(msg) from None
                _count(name, tokens=tok)
                job["tokens"][name] = job["tokens"].get(name, 0) + tok
                out += text
                if not cut:
                    job["providers"][stage] = name
                    return _json(out)
                msgs = list(messages) + [{"role": "assistant", "content": out}, {"role": "user", "content":
                        "Your reply was cut off. Continue EXACTLY where it stopped: no repetition, no preamble, "
                        "no code fences."}]
            raise RuntimeError("reply still cut off after 3 continuations")
        except Exception as e:
            if out:
                job["partial"][f"{stage}_{name}"] = out
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:130]}")
    raise RuntimeError("; ".join(errors) or "no provider available")


def _ask(messages: list, job: dict, timeout: int) -> list:
    """Action mode: next steps from the first provider that works. Returns a list of step dicts."""
    errors = []
    for name in PROVIDERS:
        if job.get(name + "_off") or _near_limit(name):
            continue
        try:
            try:
                text, _, tok = PROVIDERS[name](messages, timeout)
            except urllib.error.HTTPError as e:
                _count(name, limited=e.code == 429)
                if e.code == 429:
                    job[name + "_off"] = True  # rate limited: skip it for the rest of this job
                raise RuntimeError(_http_err(e)[1]) from None
            _count(name, tokens=tok)
            job["tokens"][name] = job["tokens"].get(name, 0) + tok
            data = _json(text)
            steps = data.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError("no steps in reply")
            messages.append({"role": "assistant", "content": json.dumps({"steps": steps})})
            job["model"] = job["providers"]["action"] = name
            return steps
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    raise RuntimeError("; ".join(errors) or "all providers rate-limited or near their daily limit")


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


def _tok(job: dict) -> int:
    return sum(job["tokens"].values())


def _save_job(jid: str, goal: str, spec: str, job: dict, result: dict) -> Path:
    """Save spec, files (also partial ones and cut-off raw replies) and result.json."""
    d = JOBS / jid
    try:
        (d / "files").mkdir(parents=True, exist_ok=True)
        (d / "spec.md").write_text(f"# Goal\n{goal}\n\n{spec}\n")
        for i, (p, c) in enumerate(job["files"].items()):
            (d / "files" / f"{i}_{p.split(chr(92))[-1]}").write_text(c)
        for k, raw in job["partial"].items():
            (d / f"partial_{k}.txt").write_text(raw)
        (d / "result.json").write_text(json.dumps(
            {"goal": goal, **result, "providers": job["providers"], "tokens": job["tokens"], **job["info"]}, indent=1))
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

    def pyui(code: str, timeout: int = 20) -> tuple[bool, str]:
        """Run pyautogui code on the PC. The agent lives in the user's interactive session, so this is the real desktop."""
        b = base64.b64encode((UI_PY + code).encode()).decode()
        return run_ps(f"py -c \"import base64;exec(base64.b64decode('{b}'))\" 2>&1", timeout)

    def winctl(*args: str, timeout: int = 25) -> tuple[bool, str]:
        """focus/type via %USERPROFILE%\\jarvis\\winctl.py in the user's session; it self-heals by relaunching the app."""
        b = [a if a == "enter" else base64.b64encode(a.encode()).decode() for a in args[1:]]
        ok, out = run_ps(f'py "$env:USERPROFILE\\jarvis\\winctl.py" {args[0]} {" ".join(b)} 2>&1', timeout)
        line = out.strip().splitlines()[-1] if out.strip() else out
        return ok and line.startswith("ok"), line

    def ps_heal(cmd: str, timeout: int) -> tuple[bool, str]:
        """Run PowerShell; if `python` is missing on the PC (only `py` works), retry once with py."""
        ok, out = run_ps(cmd, timeout)
        if not ok and re.search(r"\bpython3?\b", cmd) and re.search(r"Python was not found|python3?\S* is not recognized", out, re.I):
            ok, out = run_ps(re.sub(r"\bpython3?\b", "py", cmd), timeout)
            out = "(python not found, retried with py) " + out
        return ok, out

    def ui(step: dict) -> tuple[bool, str]:
        k = step.get("type")
        if k == "url":
            url = str(step.get("url", ""))
            if not url.lower().startswith(("http://", "https://")):
                return False, "url must start with http(s)://"
            return pyui(OPEN_URL.replace("URL", repr(url)), 25)
        if k == "wait":
            time.sleep(max(0.0, min(10.0, float(step.get("seconds", 2)))))
            return True, "waited"
        if k == "title":
            return pyui("import pygetwindow as w;print(w.getActiveWindowTitle())")
        if k == "click":
            x, y, n = float(step.get("x", 500)), float(step.get("y", 500)), int(step.get("clicks", 1))
            return pyui(f"g.click(int({x}/1000*W),int({y}/1000*H),clicks={max(1, min(3, n))});print('clicked')")
        if k == "focus":
            return winctl("focus", str(step.get("app", "")))
        if k == "type" and step.get("app"):
            return winctl("type", str(step["app"]), str(step.get("text", "")), *(["enter"] if step.get("enter") else []))
        if k == "type":
            return pyui(f"g.write({str(step.get('text', ''))!r},interval=0.01);print('typed')", 60)
        if k == "key":
            keys = [x.strip().lower() for x in str(step.get("keys", "")).split("+") if x.strip()]
            return pyui(f"g.hotkey(*{keys!r});print('pressed')")
        # locate: screenshot -> Gemini vision -> 0-1000 coords
        r = pc("/screenshot", {"width": 1280}, timeout=20)
        if "error" in r:
            return False, r["error"]
        what = str(step.get("what", ""))
        try:
            return True, _locate(r["image_b64"], what)
        except Exception as e:
            return False, f"locate failed: {str(e)[:150]}"

    def upload(path: str, content: str, jid: str, deadline: float) -> int:
        """Write a file on the PC: base64 chunks into a temp file, then decode with WriteAllBytes.
        File content never appears in a command, only base64 text. Returns the size on disk."""
        data = content.encode("utf-8")
        b64 = base64.b64encode(data).decode()
        tmp = f"$env:TEMP\\jarvis-{jid}.b64"

        def step(cmd: str, what: str) -> str:
            left = deadline - time.time()
            if left < 5:
                raise TimeoutError(f"hit the time limit while writing {path}")
            ok, out = run_ps(cmd, int(min(60, left)))
            if not ok:
                raise RuntimeError(f"{what} failed: {out[-150:]}")
            return out

        for i in range(0, max(len(b64), 1), CHUNK):
            step(f"[IO.File]::{'WriteAllText' if i == 0 else 'AppendAllText'}(\"{tmp}\", '{b64[i:i + CHUNK]}')",
                 "upload chunk")
        q = path.replace("'", "''")
        out = step(f"$t=\"{tmp}\"; $p='{q}'; New-Item -ItemType Directory -Force -Path (Split-Path $p) | Out-Null; "
                   f"[IO.File]::WriteAllBytes($p, [Convert]::FromBase64String([IO.File]::ReadAllText($t))); "
                   f"Remove-Item $t; (Get-Item -LiteralPath $p).Length", f"write of {path}")
        size = out.strip().splitlines()[-1].strip()
        if not size.isdigit() or int(size) != len(data):
            raise RuntimeError(f"write of {path} came out wrong: {out[-150:]}")
        return len(data)

    def build(goal: str, plan: dict, home: str, t0: float, jid: str, job: dict) -> tuple[bool, str]:
        deadline = t0 + BUILD_SECONDS
        spec, want = str(plan.get("spec", "")), [p for p in plan.get("files", []) if _safe_path(p, home)]
        if not want:
            return False, "plan listed no files inside the user profile"
        ui = bool(plan.get("ui")) or any(p.lower().endswith(UI_EXT) for p in want)
        rules = ("design", "code") if ui else ("code",)
        info = job["info"]
        info["style_ref"] = str(plan.get("style_ref", ""))[:120]
        data = _call(["groq", "qwen", "gemini", "gemini2"], [
            {"role": "system", "content": _rules(BUILD_SYS, *rules)},
            {"role": "user", "content": f"Goal: {goal}\n\nSpec:\n{spec}\n\nFiles to create (exact paths):\n"
                                        + "\n".join(want) + f"\nOpen when done: {plan.get('open') or want[0]}"}],
            deadline - 120, job, "build", temperature=0.4)
        files = job["files"] = _files(data, home)
        _log(f"[{jid}] BUILD via {job['providers']['build']}: "
             + ", ".join(f"{p} ({len(c)} chars)" for p, c in files.items()))
        if not files:
            return False, f"{job['providers']['build']} returned no usable files"
        info["summary"], info["review"], short = str(data.get("summary", ""))[:200], "skipped", "skipped"
        order = ["gemini", "groq", "qwen", "gemini2"]
        if deadline - time.time() < 150 or all(_near_limit(n) for n in order):
            info["review"] = "skipped (no time or token budget left)"
        else:
            try:
                body = "\n\n".join(f"=== {p} ===\n{c}" for p, c in files.items())
                rev = _call(order, [
                    {"role": "system", "content": _rules(REVIEW_SYS, *rules)},
                    {"role": "user", "content": f"Plan/spec:\n{spec}\n\nFiles:\n{body}"}], deadline - 60, job, "review")
                fixes = {p: c for p, c in _files(rev, home).items() if p.lower() in {k.lower() for k in files}}
                for p, c in fixes.items():
                    files[next(k for k in files if k.lower() == p.lower())] = c
                short = f"fixed {len(fixes)}" if fixes else "ok"
                info["review"] = f"{job['providers']['review']}: {short} - {str(rev.get('notes', ''))[:150]}"
            except Exception as e:
                info["review"] = f"skipped ({str(e)[:150]})"  # never fail the job over the review
            _log(f"[{jid}] REVIEW {info['review']}")
        sizes = {p: upload(p, c, jid, deadline) for p, c in files.items()}
        target = str(data.get("open") or plan.get("open") or next(iter(files)))
        if not target.lower().startswith(("http://", "https://")) and not _safe_path(target, home):
            target = next(iter(files))
        q = target.replace("'", "''")
        opened, _ = run_ps(f"Start-Process chrome -ArgumentList '--profile-directory=Default','{q}'", 30)
        if not opened:
            opened, _ = run_ps(f"Start-Process '{q}'", 30)
        info.update(files=[{"path": p, "size": s} for p, s in sizes.items()], open=target, opened=opened)
        main = next(iter(sizes))
        return True, (f"built {len(sizes)} file(s): {main} ({sizes[main] / 1024:.1f} KB) via "
                      f"{job['providers']['build']}, review {short}, "
                      f"{'opened in Chrome' if opened else 'could not open it'}, {_tok(job) / 1000:.1f}k tokens")

    def action(goal: str, spec: str, recipes: str, t0: float, tid: str, job: dict) -> tuple[bool, str]:
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Goal: {goal}\nPlan:\n{spec or '(none)'}\nSaved recipes: {recipes or '(none)'}"}]
        steps_run = 0
        while True:
            left = ACTION_SECONDS - (time.time() - t0)
            if left <= 5:
                return False, f"timed out after {steps_run} steps"
            if kill.exists() or CANCEL.is_set():
                return False, f"stopped (cancel_task or kill switch) after {steps_run} steps"
            t1 = time.time()
            try:
                plan = _ask(messages, job, timeout=int(min(PLAN_CALL, left)))
            except Exception as e:
                return False, f"all free models failed: {e}"[:300]
            _log(f"[{tid}] PLAN via {job.get('model')} {time.time() - t1:.1f}s: {json.dumps(plan)[:600]}")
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
                if kill.exists() or CANCEL.is_set():
                    return False, f"stopped (cancel_task or kill switch) after {steps_run} steps"
                if kind in ("url", "click", "type", "key", "wait", "locate", "focus"):
                    steps_run += 1
                    t1 = time.time()
                    ok, out = ui(step)
                    _log(f"[{tid}] #{steps_run} {kind} {'ok' if ok else 'FAIL'} {time.time() - t1:.1f}s: "
                         f"{json.dumps(step)[:200]} -> {_trim(out, 200)!r}")
                    results.append(f"step {steps_run} ({kind}) {'ok' if ok else 'FAILED'}: {_trim(out, 300)}")
                    if not ok or kind == "locate":
                        break  # after locate, replan so clicks use the coordinates it found
                    continue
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
                t1 = time.time()
                ok, out = ps_heal(cmd, int(min(60, left - 5)))
                _log(f"[{tid}] #{steps_run} {label} {'ok' if ok else 'FAIL'} {time.time() - t1:.1f}s: {cmd[:300]!r} -> {_trim(out, 300)!r}")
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
        job, mode, spec = _new_job(), "action", ""

        def finish(ok: bool, summary: str) -> str:
            line = f"{'success' if ok else 'failure'}: {summary}"[:200]
            secs = round(time.time() - t0)
            _log(f"[{jid}] END {mode} {line} ({secs}s, tokens {job['tokens']})")
            _save_job(jid, goal, spec, job, {"mode": mode, "ok": ok, "line": line, "seconds": secs})
            return line

        if kill.exists() or CANCEL.is_set():
            return finish(False, "kill switch is engaged (resume it in the HUD)")
        t1 = time.time()
        ok, env = run_ps(f"$env:USERPROFILE; [Environment]::GetFolderPath('Desktop'); "
                         f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1 -ErrorAction SilentlyContinue).BaseName -join ', '", 30)
        _log(f"[{jid}] PC env check {time.time() - t1:.1f}s")
        if not ok:
            return finish(False, f"PC not reachable ({env[:150]})")
        lines = (env.split("\n", 1)[1] if "\n" in env else "").splitlines() + ["", "", ""]
        home, desktop, recipes = lines[0].strip(), lines[1].strip(), lines[2].strip()
        try:
            t1 = time.time()
            plan = _call(["groq", "gemini", "gemini2"], [
                {"role": "system", "content": _rules(PLAN_SYS.replace("{home}", home).replace("{desktop}", desktop),
                                                     *(("design",) if UI_WORDS.search(goal) else ()))},
                {"role": "user", "content": f"Goal: {goal}"}], t0 + 60, job, "plan", temperature=0.5, cap=PLAN_CALL)
        except Exception as e:
            return finish(False, f"plan stage failed ({e})"[:300])
        spec = str(plan.get("spec", ""))
        mode = "build" if plan.get("files") else "action"
        _log(f"[{jid}] SPEC via {job['providers']['plan']} {time.time() - t1:.1f}s mode={mode} ref={plan.get('style_ref')!r} files={plan.get('files')}")
        if mode == "build":
            try:
                return finish(*build(goal, plan, home, t0, jid, job))
            except Exception as e:
                saved = f"; partial files saved in {JOBS / jid}" if job["files"] or job["partial"] else ""
                return finish(False, f"build failed ({type(e).__name__}: {str(e)[:200]}){saved}")
        return finish(*action(goal, spec, recipes, t0, jid, job))

    def raw_run(cmd: str) -> str:
        t0 = time.time()
        why = _blocked(cmd, cmd)
        if why:
            return f"failure: blocked ({why})"
        r = pc("/run", {"command": cmd, "timeout": RAW_SECONDS - 5}, timeout=RAW_SECONDS)
        if re.search(r"\bpython3?\b", cmd) and re.search(r"Python was not found|is not recognized",
                                                         str(r.get("stderr", "")) + str(r.get("stdout", ""))):
            cmd = re.sub(r"\bpython3?\b", "py", cmd)  # self-heal: only the py launcher works on this PC
            r = pc("/run", {"command": cmd, "timeout": RAW_SECONDS - 5}, timeout=RAW_SECONDS)
            r["stdout"] = "(python not found, retried with py) " + str(r.get("stdout", ""))
        secs = time.time() - t0
        if "error" in r:
            line = f"failure: {r['error']}"
        else:
            out = _clean((r.get("stdout") or "") + " " + (r.get("stderr") or ""))
            line = f"exit {r.get('exit_code')}: {out}"
        line = line[:200] + f" ({secs:.1f}s)"
        _log(f"[raw] {secs:.1f}s {cmd[:200]!r} -> {line!r}")
        return line

    def dispatch(goal: str, raw: bool) -> str:
        if raw or RAW_CMD.match(goal):
            return raw_run(goal)
        yt = yt_intent(goal)
        if yt:  # no model call: saves the free quota for real jobs
            t0 = time.time()
            ok, out = run_ps(f"& \"{WORKER}\\recipes\\yt_{yt[0]}.ps1\" '{yt[1].replace(chr(39), chr(39) * 2)}' 2>&1", 30)
            line = (out.strip().splitlines() or [""])[-1][:180]
            _log(f"[yt] {time.time() - t0:.1f}s {goal[:80]!r} -> {yt} -> {line!r}")
            return f"{line} (yt {yt[0]}, no AI, {time.time() - t0:.1f}s)"
        if not BUSY.acquire(blocking=False):
            return "busy: another AI job is running; call cancel_task() to stop just that job, or check last_result() shortly"
        box: list = []

        def go():
            CANCEL.clear()
            try:
                box.append(_run(goal))
            finally:
                CANCEL.clear()
                BUSY.release()
        th = threading.Thread(target=go, daemon=True)
        th.start()
        th.join(AI_SECONDS)
        return box[0] if box else f"still running after {AI_SECONDS}s (build job); check last_result() later"

    @mcp.tool()
    def free_task(goal: str, raw: bool = False) -> str:
        """Do a whole job on the user's Windows PC using FREE models only (Gemini + Groq, no Claude usage).
        A plan stage writes a detailed spec, then: BUILD mode (anything that creates files: pages, apps, scripts)
        writes complete files to the PC, reviews them once and opens the result in Chrome (max 15 min);
        ACTION mode (open apps, type, click, run commands) runs PowerShell steps (max 15 steps / 5 min).
        Destructive commands are blocked unless the goal says 'allow destructive'. Returns one short line;
        last_result() gives details. raw=True (or a goal that is a plain command) runs it as PowerShell at once (30s).
        UI work (click/type/keys/URLs) runs in the real desktop. AI jobs return within 120s."""
        return dispatch(goal, raw)

    @mcp.tool()
    def focus_app(name: str) -> str:
        """Bring a window on the Lenovo to the front (title or program name, e.g. 'Claude', 'chrome', 'Notepad').
        Launches it if not running, verifies it is in the foreground, retries by relaunching. One line."""
        return winctl("focus", name)[1][:200]

    @mcp.tool()
    def type_into(app: str, text: str, enter: bool = False) -> str:
        """Focus an app on the Lenovo, verify it is in front, paste text via the clipboard (newlines kept, the
        clipboard is restored after) and press Enter only if enter=True. One line."""
        return winctl("type", app, text, *(["enter"] if enter else []))[1][:200]

    @mcp.tool()
    def do_task(goal: str, raw: bool = False) -> str:
        """PC job on the Lenovo. raw=True or a plain PowerShell command: runs it directly (<30s, no AI).
        Otherwise free models (Groq, Gemini fallback) plan and act, incl. real clicks/typing/keys. Max 120s. One line."""
        return dispatch(goal, raw)

    @mcp.tool()
    def cancel_task() -> str:
        """Stop ONLY the AI PC job running now (do_task / free_task), without the kill switch.
        Use when the user says stop / cancel that task. It stops at its next step; new jobs can start right after."""
        if not BUSY.locked():
            return "No AI job is running."
        CANCEL.set()
        _log("[cancel] cancel_task requested")
        for _ in range(60):
            if not BUSY.locked():
                return "Cancelled: the running job stopped. You can start a new one now."
            time.sleep(0.5)
        return "Cancel requested; the job is finishing its current model call and will stop at the next step."

    def uia(action: str, name: str = "", text: str = "", window: str = "") -> str:
        b = [base64.b64encode(x.encode()).decode() if x else "-" for x in (name, text, window)]
        ok, out = run_ps(f'py "$env:USERPROFILE\\jarvis\\uiclick.py" {action} {b[0]} {b[1]} {b[2]} 2>&1', 40)
        lines = [l for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
        line = lines[-1] if lines else out.strip()
        _log(f"[uia] {action} {name[:60]!r} win={window[:40]!r} -> {line[:200]!r}")
        return ("" if ok else "failed: ") + line[:600]

    @mcp.tool()
    def click_text(name: str, window: str = "") -> str:
        """Click a button, link, tab or menu item on the user's PC by its visible name, using Windows UI
        Automation: NO screenshot, NO AI, about 1-3 s. Works in Chrome pages and normal apps.
        window = part of the window title (default: the window in front). Prefer this over screenshots/do_task."""
        return uia("click", name, "", window)

    @mcp.tool()
    def fill_text(field: str, text: str, window: str = "") -> str:
        """Type text into a field on the PC found by its visible name/label (e.g. 'Username', 'Search'),
        via UI Automation + clipboard paste. No screenshot, no AI."""
        return uia("fill", field, text, window)

    @mcp.tool()
    def list_clickables(window: str = "") -> str:
        """List the named buttons, links and fields in a PC window (default: the window in front) so you can
        pick one for click_text / fill_text. No screenshot, no AI."""
        return uia("list", "", "", window)

    def ocr(action: str, text: str = "", window: str = "", double: bool = False) -> str:
        b = [base64.b64encode(x.encode()).decode() if x else "-" for x in (text, window)]
        ok, out = run_ps(f'py "$env:USERPROFILE\\jarvis\\ocrclick.py" {action} {b[0]} {b[1]} {"double" if double else ""} 2>&1', 40)
        lines = [l for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
        line = lines[-1] if lines else out.strip()
        _log(f"[ocr] {action} {text[:60]!r} win={window[:40]!r} -> {line[:200]!r}")
        return ("" if ok else "failed: ") + line[:1500]

    @mcp.tool()
    def click_screen_text(text: str, window: str = "", double: bool = False) -> str:
        """Click visible TEXT anywhere on the PC screen, including inside games and apps that draw their own UI
        (Roblox etc.), using the built-in Windows OCR locally: no AI, no tokens, nothing sent anywhere.
        window = part of the window title (default: the window in front). Try click_text first for normal apps/Chrome."""
        return ocr("click", text, window, double)

    @mcp.tool()
    def read_screen_text(window: str = "") -> str:
        """Read all text visible in a PC window (default: the window in front) with local Windows OCR. No AI, no tokens."""
        return ocr("read", "", window)

    @mcp.tool()
    def claude_usage() -> str:
        """the owner's Claude plan usage (current session %, weekly %, reset times, credits). Opens claude.ai/settings/usage
        in his logged-in Chrome, reads the text via UI Automation (no screenshot, no AI), then closes only that tab."""
        b = base64.b64encode(b"Claude").decode()
        ps = ("Start-Process chrome -ArgumentList '--profile-directory=Default','https://claude.ai/settings/usage'; Start-Sleep 7; "
              f"$o = py \"$env:USERPROFILE\\jarvis\\uiclick.py\" text - - {b} 2>&1 | Select-Object -Last 1; "
              "$sh = New-Object -ComObject WScript.Shell; if ((Get-Process chrome | ? MainWindowTitle | Select -Expand MainWindowTitle -First 1) -match 'Claude') "
              "{ $sh.AppActivate('Claude') | Out-Null; Start-Sleep -Milliseconds 300; $sh.SendKeys('^w') }; $o")
        ok, out = run_ps(ps, 45)
        text = " ".join(l for l in out.splitlines() if not l.startswith("exit "))
        i = text.find("Your usage")
        if i < 0:
            return "failed: couldn't read the usage page: " + text[-300:]
        j = text.find("Learn more", i)
        return text[i:j if j > 0 else i + 900].strip()

    @mcp.tool()
    def last_result() -> str:
        """3-line summary of the latest free_task job (goal and mode, result, files, providers and tokens)."""
        dirs = sorted(JOBS.glob("*-*")) if JOBS.exists() else []
        if not dirs:
            return "No free_task jobs yet."
        d = dirs[-1]
        try:
            r = json.loads((d / "result.json").read_text())
        except (OSError, ValueError):
            return f"Latest job {d.name} has no result yet (still running?)."
        files = ", ".join(f"{f['path']} ({f['size'] / 1024:.1f} KB)" for f in r.get("files", []))
        prov = ", ".join(f"{k}={v}" for k, v in r.get("providers", {}).items())
        tok = ", ".join(f"{k} {v}" for k, v in r.get("tokens", {}).items())
        return (f"{d.name} {r.get('mode')} job ({r.get('seconds')}s): {str(r.get('goal', ''))[:100]}\n"
                f"{r.get('line', '')[:200]}\n"
                f"{('Files: ' + files + ' | ') if files else ''}Providers: {prov or '-'} | Tokens: {tok or '-'} | Saved: {d}")


if __name__ == "__main__":  # self-check: python3 free_task.py
    assert _json('```json\n{"a": "x\ny"}\n```') == {"a": "x\ny"}
    assert _json('sure! {"files": []} ok') == {"files": []}
    assert _json('{"steps": [1]}\n\n{"steps": [2]}') == {"steps": [1]}  # "Extra data" case
    assert _json('x {bad} y ```json\n{"a": {"b": 1}}\n``` z') == {"a": {"b": 1}}
    h = r"C:\Users\kev"
    assert _safe_path(r"C:\Users\kev\Desktop\hud.html", h) == r"C:\Users\kev\Desktop\hud.html"
    assert _safe_path(r"C:\Users\kev\..\x.html", h) is None
    assert _safe_path(r"C:\Windows\x.html", h) is None
    assert _safe_path(r"C:\Users\someone\x.html", h) is None
    assert _files({"files": [{"path": h + r"\a.html", "content": "x"}, {"path": "D:\\b", "content": "y"}]}, h) == {h + r"\a.html": "x"}
    assert "CODE RULES" in _rules("x", "design", "code", "missing")
    # rotation: a provider failing (no keys here) falls through to the next and reports all reasons
    os.environ.pop("GROQ_API_KEY", None); os.environ.pop("GEMINI_API_KEY", None)
    j = _new_job()
    try:
        _call(["groq", "qwen", "gemini"], [{"role": "user", "content": "hi"}], time.time() + 60, j, "t")
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert str(e).count("not set") == 3, e
    assert RAW_CMD.match("Get-Process | select -first 1") and RAW_CMD.match("ipconfig /all")
    assert not RAW_CMD.match("Open youtube and play the first video")
    assert yt_intent("Play lofi jazz on YouTube.") == ("search", "lofi jazz")
    assert yt_intent("pause youtube") == ("pause", "") and yt_intent("volume 30") == ("volume", "30")
    assert yt_intent("next video") == ("next", "") and yt_intent("play my youtube") == ("play_home", "")
    assert yt_intent("open youtube and summarize the first video") is None
    print("free_task self-check ok")
