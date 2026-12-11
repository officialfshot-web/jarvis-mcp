"""Glasses chat agent helpers: local uncensored chat model on the Victus (Dolphin via Ollama), what Jarvis did
recently (so it can explain failures), and the hand-off of coding requests to Claude Code."""
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

VICTUS_OLLAMA = "http://127.0.0.1:11435"  # Victus Ollama through its SSH reverse tunnel
CHAT_MODEL = os.environ.get("JARVIS_CHAT_MODEL", "dolphin-llama3:8b")
LOG = Path("/home/jarvis/jarvis/logs/free_task.log")
CODE_DIR = Path("/home/jarvis/work/chat_code")
CODE_LOG = CODE_DIR / "runs.jsonl"
CODE_PER_DAY = int(os.environ.get("JARVIS_MISSIONS_PER_DAY", "15") or 15)
KILL = Path("/var/lib/jarvis/killswitch")
CLAUDE = "/home/jarvis/.local/bin/claude"
FAIL_WORDS = re.compile(r"wrong|fail|didn'?t|did not|what happened|why|broke|error|mess|went|last (job|thing)|work", re.I)


def dolphin(messages: list, timeout: int = 20, max_tokens: int = 300, temperature: float = 0.6) -> tuple:
    body = {"model": CHAT_MODEL, "messages": messages, "stream": False, "format": "json", "keep_alive": "30m",
            "options": {"num_predict": max_tokens, "temperature": temperature, "num_ctx": 8192}}
    req = urllib.request.Request(VICTUS_OLLAMA + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    return d["message"]["content"], int(d.get("prompt_eval_count", 0)) + int(d.get("eval_count", 0))


def recent_jobs(n: int = 4) -> str:
    """The last few PC jobs: goal, outcome and any post-mortem, from Jarvis's own log."""
    try:
        rows = LOG.read_text(errors="ignore").splitlines()[-3000:]
    except OSError:
        return ""
    jobs, order = {}, []
    for l in rows:
        m = re.search(r"\[(\d{8}-\d{6})\] (START goal='(.*?)'|END \w+ (.*)|DIAGNOSIS (.*))$", l)
        if not m:
            continue
        j = m.group(1)
        if m.group(3) is not None:
            jobs[j] = {"goal": re.sub(r"^.*glasses: ", "", m.group(3))[:120]}
            order.append(j)
        elif j in jobs and m.group(4) is not None:
            jobs[j]["end"] = m.group(4)[:200]
        elif j in jobs and m.group(5) is not None:
            jobs[j]["why"] = m.group(5)[:300]
    out = []
    for j in order[-n:]:
        d = jobs[j]
        out.append(f"- {j[9:11]}:{j[11:13]} '{d['goal']}' -> {d.get('end', 'still running')}"
                   + (f" | post-mortem: {d['why']}" if d.get("why") else ""))
    return "\n".join(out)


def code_runs_today() -> int:
    try:
        day = time.strftime("%F")
        return sum(json.loads(l).get("day") == day for l in CODE_LOG.read_text().splitlines())
    except OSError:
        return 0


def start_code(request: str, push) -> str:
    """Coding hand-off: Claude Code works in its own folder (no shell), then the result goes to the phone."""
    if KILL.exists():
        return "The kill switch is on, so I won't start any coding."
    if code_runs_today() >= CODE_PER_DAY:
        return f"I've hit today's limit of {CODE_PER_DAY} coding jobs."
    rid = time.strftime("%Y%m%d-%H%M%S")
    wd = CODE_DIR / rid
    wd.mkdir(parents=True, exist_ok=True)
    CODE_DIR.mkdir(exist_ok=True)
    with CODE_LOG.open("a") as fh:
        fh.write(json.dumps({"id": rid, "day": time.strftime("%F"), "request": request[:500]}) + "\n")
    prompt = (f"the owner asked by voice from his smart glasses: {request}\n\nWrite the code in the current folder. "
              "Keep it simple and complete. Finish with a 2-3 sentence plain-English summary of what you made "
              "and which file to open.")

    def run():
        try:
            r = subprocess.run([CLAUDE, "-p", prompt, "--output-format", "json", "--allowedTools", "Read,Write,Edit,Glob,Grep",
                                "--permission-mode", "acceptEdits"], cwd=wd, capture_output=True, text=True, timeout=1800)
            d = json.loads(r.stdout or "{}")
            summary = str(d.get("result") or r.stderr or "no output")[:1200]
            ok = r.returncode == 0 and not d.get("is_error")
        except Exception as e:
            summary, ok = f"Claude Code failed: {e}", False
        files = [str(p.relative_to(wd)) for p in wd.rglob("*") if p.is_file()][:15]
        push("Jarvis code: " + ("done" if ok else "failed"), f"{summary}\n\nFolder: {wd}\nFiles: {', '.join(files) or 'none'}")

    import threading
    threading.Thread(target=run, daemon=True).start()
    return rid
