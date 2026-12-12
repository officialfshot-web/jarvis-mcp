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
    """The last few PC jobs, AI and instant ones alike: goal, outcome and any post-mortem, from Jarvis's own log."""
    try:
        rows = LOG.read_text(errors="ignore").splitlines()[-3000:]
    except OSError:
        return ""
    jobs, order = {}, []
    fast = re.compile(r"^\S+ (\d\d:\d\d):\d\d \[(quick:\w+|yt|audio|feedback)\] (?:[\d.]+s )?(?:WORKED |FAILED )?"
                      r"(['\"])(.*?)\3(?: -> .*?)?(?: -> (['\"])(.*)\5)?")
    for l in rows:
        f = fast.match(l)
        if f:
            k = f"fast{len(order)}"
            jobs[k] = {"t": f.group(1), "goal": re.sub(r"^.*glasses: ", "", f.group(4))[:120],
                       "end": f"{'graded by you' if f.group(2) == 'feedback' else 'done instantly, no AI'}: "
                              f"{(f.group(6) or l.split(' -> ')[-1])[:160]}"}
            order.append(k)
            continue
        m = re.search(r"\[(\d{8}-\d{6})\] (START goal='(.*?)'|END \w+ (.*)|DIAGNOSIS (.*))$", l)
        if not m:
            continue
        j = m.group(1)
        if m.group(3) is not None:
            jobs[j] = {"t": f"{j[9:11]}:{j[11:13]}", "goal": re.sub(r"^.*glasses: ", "", m.group(3))[:120]}
            order.append(j)
        elif j in jobs and m.group(4) is not None:
            jobs[j]["end"] = m.group(4)[:200]
        elif j in jobs and m.group(5) is not None:
            jobs[j]["why"] = m.group(5)[:300]
    out = []
    for j in order[-n:]:
        d = jobs[j]
        out.append(f"- '{d['goal']}' -> {d.get('end', 'still running')}"
                   + (f" | post-mortem: {d['why']}" if d.get("why") else ""))
    return "\n".join(out)


# ---- awareness: what the chat model is told on every message (no model calls; ~50 ms, OCR only when asked) ----
HISTORY = Path("/home/jarvis/work/glasses/chat_history.json")
RULES = Path("/home/jarvis/work/glasses/rules.txt")
SCREEN_WORDS = re.compile(r"\b(?:screen|page|this (?:site|tab|article|video|song|email|one)|on (?:here|it|my pc|my computer)"
                          r"|read (?:it|this|that)|summari[sz]e|what (?:am i|is this|does it say|'?s this)|look(?:ing)? at|in front of me)\b", re.I)
CAPABILITIES = ("What you (Jarvis) can do: open apps and websites on the user's Lenovo PC, control Chrome tabs, play, pause "
                "and skip music on YouTube Music (and play his favourites), change volume, read his screen, run PC jobs "
                "and build small apps, check his home lab (Proxmox, the VM, the PCs), watch for things and remind him, and "
                "hand coding work to Claude Code. PC actions go in the 'action' field; you only see what this prompt tells you.")


def history(client_hist: list, keep: int = 12) -> list:
    """The client's history when it has some, else the saved conversation (so a new session isn't clueless)."""
    if len(client_hist) >= 4:
        return client_hist[-keep:]  # older turns cost the local model ~0.1 s each and rarely matter
    try:
        saved = json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        saved = []
    if saved and time.time() - saved[-1].get("t", 0) > 6 * 3600:
        saved = []  # older than 6 h: a new conversation
    return [{"role": h["role"], "content": h["content"]} for h in saved[-keep:]] + client_hist


def save_turn(user: str, reply: str) -> None:
    try:
        saved = json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        saved = []
    now = time.time()
    saved += [{"role": "user", "content": user[:600], "t": now}, {"role": "assistant", "content": reply[:600], "t": now}]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY.with_suffix(".tmp")
    tmp.write_text(json.dumps(saved[-40:]))
    tmp.replace(HISTORY)


def rules() -> str:
    try:
        r = [l.strip("- ").strip() for l in RULES.read_text().splitlines() if l.strip() and not l.startswith("#")]
    except OSError:
        return ""
    return ("\nThe user's standing rules (always follow them):\n- " + "\n- ".join(r[:20])) if r else ""


# Questions about how Jarvis works load a private summary (~600 tokens) for that one turn only.
ARCH_WORDS = re.compile(r"how (?:do|does|did) (?:you|jarvis) (?:work|think|learn|know|remember|see|read|hear|decide|run)|"
                        r"how (?:are|were) you (?:built|made|set up)|your (?:architecture|brain|code|setup|system|models?)|"
                        r"what (?:happens|do you do) when i|what (?:model|ai) (?:are you|do you use)|which model|"
                        r"what runs (?:you|on)|how fast are you|how smart are you|explain yourself", re.I)
ARCH_FILE = Path.home() / "work" / "glasses" / "architecture.txt"  # private: not in the public repo


# What he's looking at: the vision plugin keeps Gemini's last identification (text only, no image). Questions that
# want more about it ("how much is it", "reviews", "tell me more") also get a quick free web search (DuckDuckGo).
VISION_STATE = Path.home() / "work" / "glasses" / "vision_state.json"
MORE_WORDS = re.compile(r"tell me more|more (?:info|about)|how much|price|cost|worth|reviews?|is (?:it|this|that) (?:good|any good|legit)|"
                        r"where (?:can|do|could) i (?:buy|get)|specs?|who makes|what(?:'s| is) it (?:for|used for)|come out|"
                        r"how (?:old|fast|big)|look (?:it|that|this) up|search (?:it|that|this)", re.I)
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


SEARX = "http://127.0.0.1:8888/search"  # self-hosted SearXNG on this VM (docker "searxng"): free, no key, no AI
SEARCH_CACHE = Path.home() / "work" / "glasses" / "search_cache.json"
_STOP = set("a an and are as at be by for from how i in is it its me my of on or so that the this to what when where "
            "which who why will with you your do does can could tell more about any good".split())


def _toks(t: str) -> list:
    return [w for w in re.findall(r"[a-z0-9$.]+", t.lower()) if w not in _STOP and len(w) > 1]


def bm25(query: str, docs: list, k1: float = 1.5, b: float = 0.75) -> list:
    """Okapi BM25 scores of docs (strings) for the query; IDF is computed over this result set.
    score(d) = sum over query terms t of IDF(t) * f(t,d)(k1+1) / (f(t,d) + k1(1 - b + b|d|/avgdl)),
    IDF(t) = ln(1 + (N - n_t + 0.5) / (n_t + 0.5))."""
    import math
    from collections import Counter
    D = [Counter(_toks(d)) for d in docs]
    N = len(D) or 1
    avg = sum(sum(c.values()) for c in D) / N or 1.0
    q = set(_toks(query))
    df = {t: sum(1 for c in D if t in c) for t in q}
    out = []
    for c in D:
        dl = sum(c.values())
        out.append(sum(math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5)) * c[t] * (k1 + 1)
                       / (c[t] + k1 * (1 - b + b * dl / avg)) for t in q if c[t]))
    return out


def _search_raw(query: str) -> list:
    """[(title, snippet)] from SearXNG, DuckDuckGo as backup; cached 24 h so repeats cost nothing."""
    import html
    import urllib.parse
    import urllib.request
    key = query.lower().strip()
    try:
        cache = json.loads(SEARCH_CACHE.read_text())
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    res = []
    try:
        r = urllib.request.urlopen(SEARX + "?format=json&q=" + urllib.parse.quote_plus(query), timeout=4)
        res = [(x.get("title", ""), x.get("content", "")) for x in json.loads(r.read()).get("results", [])
               if x.get("content")][:30]
    except Exception:
        pass
    if not res:
        req = urllib.request.Request("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query),
                                     headers={"User-Agent": _UA})
        t = urllib.request.urlopen(req, timeout=5).read().decode("utf-8", "ignore")
        clean = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x)).strip()  # noqa: E731
        res = [(clean(a), clean(c)) for attrs, a, c in
               re.findall(r'class="result__a"([^>]*)>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>', t, re.S)
               if "ad_domain" not in attrs]
    if res:
        cache[key] = [time.time(), res]
        if len(cache) > 300:  # keep the newest 300 searches
            cache = dict(sorted(cache.items(), key=lambda kv: kv[1][0])[-300:])
        try:
            SEARCH_CACHE.write_text(json.dumps(cache))
        except OSError:
            pass
    return res


def web_snippets(query: str, n: int = 4, focus: str = "") -> list:
    """Best n results as 'title: snippet', ranked by BM25 against the query plus what he asked (focus)."""
    res = _search_raw(query)
    docs = [f"{a}: {c}" for a, c in res]
    sc = bm25(query + " " + focus, docs)
    ranked = [d for _, d in sorted(zip(sc, docs), key=lambda x: -x[0])]
    return [d[:300] for d in ranked[:n]]


def seeing(max_age: int = 600) -> str:
    try:
        ctx = json.loads(VISION_STATE.read_text()).get("gem_ctx") or {}
    except (OSError, ValueError):
        return ""
    return ctx.get("text", "") if time.time() - ctx.get("t", 0) < max_age else ""


def _topic(desc: str, msg: str) -> str:
    first = re.split(r"(?<=[.!?])\s", desc.strip())[0]
    first = re.sub(r"^(?:this|that|it)(?:'s| is)\s+|^(?:the image shows|you(?:'re| are) looking at|i see)\s+", "", first, flags=re.I)
    words = " ".join(re.sub(r"[^\w\s.'-]", " ", first).split()[:12])
    m = re.search(r"price|cost|how much|worth|reviews?|specs?|where .* (?:buy|get)", msg, re.I)
    extra = {"how much": "price", "cost": "price", "worth": "price"}.get(m.group(0).lower(), m.group(0)) if m else ""
    return (words + " " + ("buy" if extra.startswith("where") else extra)).strip()


def awareness(msg: str, pc_py, ocr=None) -> str:
    """Live context block: the PC's front window + page, what Jarvis did lately, and on-screen text when asked."""
    import base64
    import free_task as ft
    from datetime import datetime
    from zoneinfo import ZoneInfo
    parts = ["Current time (user's local): " + datetime.now(ZoneInfo(__import__("local_cfg").TZNAME)).strftime("%A %-I:%M %p"), CAPABILITIES]
    try:
        code = base64.b64encode((ft.WHERE_PY + "\nprint(_where())").encode()).decode()
        r = pc_py({"code": code, "timeout": 4})
        if "error" not in r and r.get("stdout", "").strip():
            parts.append("On the user's Lenovo PC right now, front window | page URL: " + r["stdout"].strip()[:300])
    except Exception:
        pass
    try:
        import lifelog
        day = lifelog.summary()
        if day:
            parts.append("His day so far (life log): " + day[:300])
    except Exception:
        pass
    seen = seeing()
    if seen:
        parts.append("What he's looking at through his glasses (identified by the vision model a moment ago; "
                      "you can't see it yourself): " + seen[:500])
        if MORE_WORDS.search(msg):
            try:
                hits = web_snippets(_topic(seen, msg), 4, msg)
                if hits:
                    parts.append("Web results about it (best matches first; use them, give a typical price range and say it varies):\n" + "\n".join(hits))
            except Exception:
                pass
    if ARCH_WORDS.search(msg):
        try:
            parts.append(ARCH_FILE.read_text()[:3000])
        except OSError:
            pass
    jobs = recent_jobs(3)
    if jobs:
        parts.append("What you did lately on his PC (newest last):\n" + jobs)
    if ocr and SCREEN_WORDS.search(msg):
        try:
            txt = str(ocr("read"))
            if txt:
                parts.append("Text on his screen right now (OCR, may be messy):\n" + txt[:2500])
        except Exception:
            pass
    return "\n" + "\n".join(parts) + rules()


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
    prompt = (f"The owner asked by voice from their smart glasses: {request}\n\nWrite the code in the current folder. "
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
