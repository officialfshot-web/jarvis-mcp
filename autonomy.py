"""Autonomy (PC only, never the server): phone commands via ntfy, plus rules in ~/work/data/schedule.json.
Phone: send '<PIN> <goal>' to the private ntfy topic JARVIS_CMD_TOPIC. Results are pushed to the phone.
A rule = one trigger + actions, e.g. [{"at": "07:30", "digest": true},
  {"page_changed": "https://example.com/item", "push": "item page changed"}]
Triggers are checked by plain code (no AI, no tokens). Optional "days": "mon,tue" on any rule.
  "at": "08:00" (PC local time)      "every": <minutes> (alone: run every N min; with a trigger: how often to check)
  "page_changed": "<url>" (30 min)   "app_opened": "<part of a window title>" (1 min)
  "screen_has": "<text in the front window, Windows OCR>" (5 min)   "lab": "down" | "up" | "<host, e.g. pve1>" (1 min)
Actions, in this order, any mix: "digest": true (summary, no AI) | "steps": "<run_steps lines>" (no AI) |
  "goal": "<free_task goal>" (free models) | "push": "<text>". Optional "name" titles the phone message.
"judge": true + "care": "<what matters to the user>": a free model reads what fired and decides:
  important -> phone push, unsure -> REVIEW queue for the daily Claude planner, noise -> log only.
watch("<plain English>") turns a request into a judged rule with a free model (one call per rule).
Before the free judge, a local memory of labelled events (nomic-embed-text vectors from the VM's Ollama, kernel
probe per rule) decides alone when it is sure (entropy < 0.47 bits, i.e. p > 0.9 or p < 0.1): 0 tokens, nothing leaves
the VM. No human labels: AUDIT of the sure decisions are re-judged (spot checks), which grade and correct the memory; if
the checks show it is clearly worse than it claims (Wilson upper bound < 0.9), it stops deciding alone until it recovers.
Failed jobs are sorted by cause (CAUSES) so the scorecard and the brief say what is going wrong."""
import difflib, hashlib, html, json, math, os, random, re, threading, time, urllib.request
from pathlib import Path
import free_task as ft
SCHED = Path("/home/jarvis/work/data/schedule.json")
STATE = Path("/home/jarvis/work/data/autonomy_state.json")  # kept across restarts so nothing re-fires
ALERTS = Path("/var/lib/jarvis-alerts/state.json")
OUTBOX = Path("/home/jarvis/work/data/push.txt")  # first line = title, rest = message; pushed then deleted
FEEDBACK = Path("/home/jarvis/work/data/feedback_log.jsonl")  # one line per check: time, memory p, judged y (older lines: taps)
AUDIT = 0.1  # share of the memory's sure decisions that the judge re-checks
SCORE = Path("/home/jarvis/work/data/scorecard.txt")  # rewritten hourly; the planner reads it
MEMORY = Path("/home/jarvis/work/data/embed_memory.json")  # labelled examples: vector, label, weight, source
EMBED_MODEL = os.environ.get("JARVIS_EMBED_MODEL", "nomic-embed-text")
SURE = 0.47  # bits: below this the memory decides alone (= p above 0.9 or below 0.1)
REG = 0.01  # L2 on the calibration slope. Simulated: 0.1 needs 4x more judge calls, 0.001 went confidently wrong
KEEP = 1000  # shortcut: newest 1000 examples (~5 MB JSON, <1 s per decision); move vectors to a binary file if it grows
_mem_lock = threading.Lock()
REVIEW = Path("/home/jarvis/work/data/review_queue.jsonl")  # "unsure" items, read and cleared by the Claude planner
TOPIC, CMD, PIN = os.environ.get("NTFY_TOPIC", ""), os.environ.get("JARVIS_CMD_TOPIC", ""), os.environ.get("JARVIS_CMD_PIN", "")
WEATHER = os.environ.get("JARVIS_WEATHER_PLACE", "")  # empty: wttr.in guesses from the lab's internet address
EVERY = {"page_changed": 30, "app_opened": 1, "screen_has": 5, "lab": 1}  # default check interval, minutes
_tz = {"off": 0.0, "t": 0.0}


def load(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default




def push(title, msg):
    if not TOPIC:
        return
    h = {"Title": title[:80]}
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg[:3000].encode(),
                               method="POST", headers=h), timeout=10).read()
    except Exception:
        pass


def embed(text):
    """Unit-length nomic-embed-text vector from the VM's Ollama, or None when it is down (then the judge decides).
    URLs are dropped: they repeat in every event of a rule and drown out what changed."""
    try:
        text = re.sub(r"https?://\S+", "", text)[:2000]
        body = json.dumps({"model": EMBED_MODEL, "input": "classification: " + text}).encode()
        req = urllib.request.Request("http://127.0.0.1:11434/api/embed", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            v = json.loads(r.read())["embeddings"][0]
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [round(x / n, 4) for x in v]
    except Exception:
        return None


def _sig(z):
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))


def mem_p(v, ex):
    """P(important | v) from one rule's labelled examples ex = [{v, y, w}] (README, "The math"):
    s = cos(v, mu_useful) - cos(v, mu_noise)   (the difference cancels what every event of the rule shares)
    p_hat = sigmoid(a*s + b), a and b fitted by Newton on leave-one-out scores (L2 = REG on a)
    p = (1 + N*p_hat) / (2 + N), N = total label weight, so with little evidence p stays near 0.5."""
    if not v:
        return 0.5
    dot = lambda x, y: sum(i * j for i, j in zip(x, y))
    S, W = [[0.0] * len(v), [0.0] * len(v)], [0.0, 0.0]  # weighted vector sums and weights per class
    for e in ex:
        W[e["y"]] += e["w"]
        S[e["y"]] = [a + e["w"] * b for a, b in zip(S[e["y"]], e["v"])]
    N = W[0] + W[1]
    if not (W[0] and W[1]):
        return (1 + W[1]) / (2 + N)  # only one class seen yet: plain counts

    def score(u, drop=None):  # drop = leave this example out of its centroid
        c = []
        for y in (0, 1):
            m = S[y] if not drop or drop["y"] != y else [a - drop["w"] * b for a, b in zip(S[y], drop["v"])]
            n = math.sqrt(dot(m, m))
            c.append(dot(u, m) / n if n > 1e-9 else 0.0)
        return c[1] - c[0]
    pts = [(score(e["v"], e), e["y"], e["w"]) for e in ex]
    a = b = 0.0
    for _ in range(25):
        ga, gb, haa, hab, hbb = REG * a, 0.0, REG, 0.0, 1e-6
        for x, y, w in pts:
            q = _sig(a * x + b)
            ga, gb = ga + w * (q - y) * x, gb + w * (q - y)
            h = w * q * (1 - q)
            haa, hab, hbb = haa + h * x * x, hab + h * x, hbb + h
        det = haa * hbb - hab * hab
        if det <= 1e-12:
            break
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-6:
            break
    return (1 + N * _sig(a * score(v) + b)) / (2 + N)


def rule_ex(rule):
    return [e for e in load(MEMORY, {}).get("ex", []) if e.get("r") == rule]


def entropy(p):
    return -sum(q * math.log2(q) for q in (p, 1 - p) if q > 0)


def check(p, y):
    with FEEDBACK.open("a") as fh:
        fh.write(json.dumps({"t": time.time(), "p": round(p, 3), "y": int(y), "src": "audit"}) + "\n")


def trusted(days=30, rows=None):
    """False when spot checks prove the memory clearly worse than the 90% it claims (Wilson upper bound < 0.9)."""
    if rows is None:
        rows = [json.loads(x) for x in FEEDBACK.read_text().splitlines() if x.strip()] if FEEDBACK.exists() else []
    fb = [x for x in rows if x["t"] >= time.time() - days * 86400]
    n, k = len(fb), sum((x["p"] > 0.5) == bool(x["y"]) for x in fb)
    return n < 10 or 1 - ft.wilson_low(n - k, n) >= 0.9


CAUSES = (("stopped by you", r"kill switch|cancel_task"),
          ("free models down", r"plan stage failed|models unavailable|all free models failed|build failed"),
          ("PC tools missing", r"pyautogui|module .*(missing|unavailable)|non.interactive"),
          ("ran out of steps", r"step limit|insufficient steps|remaining steps"), ("going in circles", r"going in circles"),
          ("timed out", r"timed out"), ("guard refused a step", r"refused"),
          ("couldn't find or focus it", r"locate|could not find|not found|couldn't find|focus|bring .* to front"),
          ("couldn't confirm it worked", r"verify|still shows|manual|cannot reliably|could not close"),
          ("PC offline", r"tunnel|offline|unreachable"))


def causes(log_lines, t0, t1):
    """{cause: count} of failed jobs between t0 and t1, first matching rule wins."""
    a, b = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) for t in (t0, t1))
    out = {}
    for l in log_lines:
        m = re.search(r" END (?:\w+ )?failure: (.*)", l) if a <= l[:19] < b else None
        if m:
            c = next((name for name, rx in CAUSES if re.search(rx, m.group(1), re.I)), "other")
            out[c] = out.get(c, 0) + 1
    return out


def weak_spots(log_lines, now, days=7):
    """One line: failure causes this period, worst first, flagging ones that grew vs the period before."""
    cur, prev = causes(log_lines, now - days * 86400, now), causes(log_lines, now - 2 * days * 86400, now - days * 86400)
    if not cur:
        return "Failure causes: none"
    return "Failure causes: " + ", ".join(f"{c} {n}" + (" (rising)" if n >= 3 and n > prev.get(c, 0) else "")
                                          for c, n in sorted(cur.items(), key=lambda x: -x[1]))


def learn(v, y, weight=1.0, src="tap", x="", rule=""):
    if not v:
        return  # Ollama was down when the event was seen: nothing to remember it by
    with _mem_lock:
        m = load(MEMORY, {})
        m["ex"] = (m.get("ex", []) + [{"t": round(time.time()), "y": int(bool(y)), "w": weight, "src": src,
                                        "r": rule, "x": x[:160], "v": v}])[-KEEP:]
        m["taps"] = m.get("taps", 0) + (src == "tap")
        MEMORY.write_text(json.dumps(m, separators=(",", ":")))


def local():
    """PC local time (the VM runs on UTC); the PC's UTC offset is refreshed every 6 h."""
    if time.time() - _tz["t"] > 6 * 3600:
        ok, out = ft.PC["ps"]("[TimeZoneInfo]::Local.GetUtcOffset((Get-Date)).TotalMinutes", 20)
        m = re.search(r"^-?\d+(\.\d+)?$", out.strip().splitlines()[-1]) if ok and out.strip() else None
        if m:
            _tz.update(off=float(m.group(0)) * 60, t=time.time())
    return time.gmtime(time.time() + _tz["off"])


def page_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Jarvis page watch)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read(2_000_000).decode("utf-8", "replace")
    raw = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def condition(kind, v):
    """True/False for app_opened/screen_has/lab, None when it could not be checked (then nothing fires)."""
    if kind == "app_opened":
        ok, out = ft.PC["ps"]("Get-Process | ? MainWindowTitle | % MainWindowTitle", 20)
        return v.lower() in out.lower() if ok else None
    if kind == "screen_has":
        out = ft.PC["ocr"]("read")
        return v.lower() in out.lower() if out.startswith("ok") else None
    down = {h.lower() for h, n in load(ALERTS, {}).get("fails", {}).items() if n >= 2}  # alerts.py: 2 misses = down
    return bool(down) if v == "down" else not down if v == "up" else v.lower() in down


def fires(r, k, st, lt):
    """Why rule r fires now, else None. Watch triggers fire on the change (false -> true), never at startup."""
    if r.get("days") and time.strftime("%a", lt).lower() not in r["days"].lower():
        return None
    if "at" in r:
        today = time.strftime("%F", lt)
        if r["at"] == time.strftime("%H:%M", lt) and st.get(k) != today:
            st[k] = today
            return f"at {r['at']}"
        return None
    kind = next((x for x in EVERY if x in r), None)
    every = float(r.get("every", EVERY.get(kind, 0))) * 60
    if not every or time.time() - st.get(k + "#t", 0) < every:
        return None
    st[k + "#t"] = time.time()
    if kind is None:
        return f"every {r['every']} min"
    v = str(r[kind])
    if kind == "page_changed":
        # shortcut: whole-page text hash, so pages with clocks/ads change every time; add a CSS/text filter if that bites
        text = page_text(v)
        h = hashlib.sha256(text.encode()).hexdigest()
        old, st[k] = st.get(k), h
        before, st[k + "#x"] = st.get(k + "#x", ""), text[:20000]
        if old and old != h:
            st["changes"] = [c for c in st.get("changes", []) if c[0] > time.time() - 86400] + [[time.time(), v]]
            split = lambda x: re.split(r"(?<=[.!?|])\s+", x)
            added = [l[2:] for l in difflib.ndiff(split(before), split(text[:20000])) if l.startswith("+ ")]
            return f"page changed: {v}\nNew on the page: " + " ".join(added)[:1500]
        return None
    now = condition(kind, v)
    if now is None:
        return None
    was, st[k] = st.get(k), now
    return f"{kind}: {v}" if now and was is False else None


def digest():
    out = []
    try:
        import __main__  # server.py
        out.append(__main__.lab_status())
    except Exception as e:
        out.append(f"Lab: unavailable ({str(e)[:80]})")
    day_ago = time.time() - 86400
    ch = sorted({u for t, u in load(STATE, {}).get("changes", []) if t > day_ago})
    try:
        n = len(REVIEW.read_text().splitlines())
    except Exception:
        n = 0
    out.append(f"Waiting for Claude's review: {n}")
    try:  # the daily Claude doctor (scheduled Claude Code session) fixes queued failures and writes this report
        q = len(ft.DOCTOR.read_text().splitlines()) if ft.DOCTOR.exists() else 0
        rep = (ft.DOCTOR.parent / "doctor_report.txt")
        out.append(f"Failed jobs waiting for the doctor: {q}" + (f"\nDoctor's last report:\n{rep.read_text(errors='replace')[:600]}"
                                                                 if rep.exists() and time.time() - rep.stat().st_mtime < 36 * 3600 else ""))
    except Exception:
        pass
    ex = load(MEMORY, {}).get("ex", [])
    out.append(f"Memory: {len(ex)} labelled events ({sum(e['y'] for e in ex)} useful / {sum(1 - e['y'] for e in ex)} noise)"
               + ("" if trusted() else "; spot checks found it unreliable, so the judge decides for now"))
    out.append("Pages changed (24h): " + (", ".join(ch) if ch else "none"))
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(day_ago))
    try:
        fails = [l[20:] for l in ft.LOG.read_text(errors="replace").splitlines()[-4000:]
                 if l[:19] >= since and " END " in l and "failure" in l]
    except Exception:
        fails = []
    out.append(f"Failed jobs (24h): {len(fails)}" + "".join(f"\n- {f[:110]}" for f in fails[-3:]))
    try:
        out.append(weak_spots(ft.LOG.read_text(errors="replace").splitlines()[-4000:], time.time()) + " (7 days)")
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"https://wttr.in/{urllib.request.quote(WEATHER)}?format=3", timeout=10) as r:
            out.append("Weather: " + r.read().decode().strip()[:120])
    except Exception:
        out.append("Weather: unavailable")
    return "\n".join(out)


def ask(system, user):
    """One small JSON reply from the free models (same provider rotation and rate-limit handling as free_task)."""
    job = {"tokens": {}, "providers": {}, "partial": {}}
    return ft._call(list(ft.PROVIDERS), [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    time.time() + 60, job, "auto", cap=30)


JUDGE = ("You filter notifications for one person. Given what they care about and an event, reply ONLY JSON "
         '{"verdict": "important" | "unsure" | "noise", "say": "<one short line for their phone>"}. '
         "important = they would want to know now. noise = clearly irrelevant (ads, timestamps, layout). "
         "unsure = cannot tell; never guess important.")


def judge(r, event):
    try:
        v = ask(JUDGE, f"They care about: {r.get('care') or r.get('name') or 'anything notable'}\nEvent: {event[:2500]}")
        verdict = str(v.get("verdict", "unsure")).lower()
        return (verdict if verdict in ("important", "unsure", "noise") else "unsure"), str(v.get("say", ""))[:200]
    except Exception as e:
        return "important", f"(judge unavailable: {str(e)[:60]})"  # never drop an alert because the free models are down


def score(log_lines, taps, t0, t1):
    """The five numbers for jobs/taps between t0 and t1 (epoch seconds)."""
    a, b = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) for t in (t0, t1))
    ok = bad = reuse = tok = 0
    for l in log_lines:
        if not (a <= l[:19] < b) or " END " not in l:
            continue
        ok += bool(re.search(r" END (\w+ )?success", l))
        bad += bool(re.search(r" END (\w+ )?failure", l))
        reuse += "recipe replayed" in l
        tok += sum(int(n) for n in re.findall(r"'\w+': (\d+)", l.rsplit("tokens", 1)[-1]))
    fb = [x for x in taps if t0 <= x["t"] < t1]
    return {"jobs": ok + bad, "ok": ok, "reuse": reuse, "tok": tok, "taps": len(fb),
            "agree": sum((x["p"] > 0.5) == bool(x["y"]) for x in fb), "brier": sum((x["p"] - x["y"]) ** 2 for x in fb) / len(fb) if fb else None}


def scorecard(days=7, now=None, log_lines=None, taps=None):
    """Weekly scorecard: success rate, cost per success, reuse rate, alert precision, calibration (Brier)."""
    now = now or time.time()
    if log_lines is None:
        try:
            log_lines = ft.LOG.read_text(errors="replace").splitlines()
        except Exception:
            log_lines = []
    if taps is None:
        taps = [json.loads(x) for x in FEEDBACK.read_text().splitlines() if x.strip()] if FEEDBACK.exists() else []
    w, prev = score(log_lines, taps, now - days * 86400, now), score(log_lines, taps, now - 2 * days * 86400, now - days * 86400)
    pct = lambda n, d: f"{n}/{d} = {100 * n / d:.0f}%" if d else "no data"
    was = lambda n, d: f" (week before: {100 * n / d:.0f}%)" if d else ""
    out = [f"Jarvis scorecard, last {days} days (week before in brackets)",
           f"Success rate: {pct(w['ok'], w['jobs'])}{was(prev['ok'], prev['jobs'])}",
           "Cost per success: " + (f"{w['tok'] / w['ok']:,.0f} free tokens" if w["ok"] else "no data")
           + (f" ({prev['tok'] / prev['ok']:,.0f})" if prev["ok"] else ""),
           f"Reuse rate: {pct(w['reuse'], w['jobs'])}{was(prev['reuse'], prev['jobs'])}",
           f"Memory spot checks agree: {pct(w['agree'], w['taps'])}{was(prev['agree'], prev['taps'])}",
           "Calibration (Brier, 0 perfect, 0.25 coin flip): "
           + (f"{w['brier']:.3f} over {w['taps']} checks" if w["brier"] is not None else "no checks yet")
           + (f" ({prev['brier']:.3f})" if prev["brier"] is not None else ""),
           weak_spots(log_lines, now, days)]
    try:
        import tasks
        out += tasks.score_lines(now, days)
    except Exception as e:
        out.append(f"Task board: unavailable ({str(e)[:80]})")
    return "\n".join(out + readiness(now - days * 86400, taps))


def shadow(rows, cap, label):
    R = [r for r in rows if r.get("cap") == cap and r.get("by") == "shadow" and r.get("agree") is not None][-200:]
    k, n = sum(bool(r["agree"]) for r in R), len(R)
    live = sum(r.get("cap") == cap and r.get("by") == "local" for r in rows)
    return (f"{label}: {k}/{n}, 95% lower bound {100 * ft.wilson_low(k, n):.0f}% (takes over at 95%, needs 30+)"
            + (f"; LIVE, decided {live} times" if live else "") if n else f"{label}: no samples yet")


def readiness(t0, taps, rows=None):
    """How close each job is to running without free models: local share, plus memory-vs-you agreement judged by
    its 95% Wilson lower bound (about 190 straight agreements are needed to prove 98%)."""
    if rows is None:
        try:
            rows = [json.loads(x) for x in ft.COLLEGE.read_text().splitlines() if x.strip()]
        except Exception:
            rows = []
    rows = [r for r in rows if r.get("t", 0) >= t0]
    pct = lambda n, d: f"{n}/{d} = {100 * n / d:.0f}%" if d else "no data"
    share = lambda cap: pct(sum(r["by"] == "local" for r in rows if r["cap"] == cap), sum(r["cap"] == cap for r in rows))
    fb = [x for x in taps if x["t"] >= t0]
    agree = sum((x["p"] > 0.5) == bool(x["y"]) for x in fb)
    calls = {}
    for r in rows:
        if r["by"] == "model" and r["cap"] != "job":
            calls[r["cap"]] = calls.get(r["cap"], 0) + 1
    return ["", "Local readiness (unplug a model when share >= 98% and agreement bound >= 98%)",
            f"Jobs done with no model: {share('job')}",
            f"Alert decisions by local memory alone: {share('judge')}",
            f"Memory agrees with spot checks: {pct(agree, len(fb))}, 95% lower bound "
            f"{100 * ft.wilson_low(agree, len(fb)):.0f}%",
            shadow(rows, "route", "Router (shadow) right when it claimed a command"),
            shadow(rows, "mode", "Build/action pick (shadow) right when it said action"),
            "Model calls by stage: " + (", ".join(f"{k} {v}" for k, v in sorted(calls.items(), key=lambda x: -x[1])) or "none")]


def act(r, why):
    def go():
        out = []
        try:
            if r.get("digest"):
                out.append(digest())
            if r.get("steps"):
                out.append(ft.PC["steps"](r["steps"]))
            if r.get("goal"):
                out.append(ft.DISPATCH(r["goal"]))
            if r.get("route"):
                import router
                out.append(router.route(r["route"]))
            if r.get("push"):
                out.append(str(r["push"]))
        except Exception as e:
            out.append(f"error: {str(e)[:150]}")
        msg = "\n".join(out) or "(no actions)"
        title = f"Jarvis: {r.get('name') or why.splitlines()[0]}"
        if r.get("judge"):
            head = f"{r.get('name') or 'rule'}: {why.splitlines()[0]}"
            rule = r.get("name", "")
            v = embed(why if msg == "(no actions)" else f"{why}\n{msg}")
            p = mem_p(v, rule_ex(rule))
            if entropy(p) < SURE and trusted():
                verdict, say, by = ("important" if p > 0.5 else "noise"), why.splitlines()[0][:200], f"memory p={p:.2f}"
                if random.random() < AUDIT:  # spot check: the judge grades the memory, nobody has to tap anything
                    jv, _ = judge(r, f"{why}\n{msg}")
                    if jv != "unsure":
                        check(p, jv == "important")
                        if (jv == "important") != (p > 0.5):
                            learn(v, jv == "important", 0.5, "judge", head, rule)
                            ft._log(f"[auto] spot check: memory was wrong on {head[:80]!r}, corrected")
            else:
                verdict, say = judge(r, f"{why}\n{msg}")
                by = f"free judge (memory p={p:.2f} unsure{'' if v else ', no embedding'})"
                if verdict != "unsure":  # shortcut: model verdicts teach the memory at half weight; taps outweigh them
                    learn(v, verdict == "important", 0.5, "judge", head, rule)
            ft._log(f"[auto] {why.splitlines()[0]} -> {verdict} by {by}: {say!r}")
            ft.college("judge", "local" if by.startswith("memory") else "model", why[:400], verdict, p=round(p, 3))
            if verdict == "important":
                push(title, f"{say}\n{why}"[:3000])
            elif verdict == "unsure":
                with REVIEW.open("a") as f:
                    f.write(json.dumps({"t": time.strftime("%F %H:%M"), "rule": r.get("name"), "care": r.get("care"),
                                        "event": why[:1500], "say": say}) + "\n")
            return
        ft._log(f"[auto] {why.splitlines()[0]} -> {msg[:200]!r}")
        push(title, msg)
    threading.Thread(target=go, daemon=True).start()


RULE = ("Turn the user's request into ONE monitoring rule. Reply ONLY JSON {\"rule\": {...}} or {\"error\": \"why\"}. "
        "Exactly one trigger: \"at\": \"HH:MM\" (24h) | \"every\": minutes | \"page_changed\": \"https://...\" | "
        "\"app_opened\": \"window title text\" | \"screen_has\": \"text\" | \"lab\": \"down\" (any host) | \"up\" | "
        "one host, written like {\"lab\": \"pve2\"} (hosts: HOSTS). "
        "Optional \"days\": \"mon,tue,...\", \"every\" (minutes between checks, with a watch trigger). "
        "Always: \"name\" (2-5 words), \"care\" (what the user wants to hear about, specific), \"judge\": true. "
        "Never invent URLs: if a page is needed "
        "but no URL was given, reply error.")
TRIGGERS, ACTIONS = ("at", "every", "page_changed", "app_opened", "screen_has", "lab"), ("digest", "steps", "goal", "push")


def check_rule(r):
    """Validated copy of a model-written rule, or raise ValueError."""
    if not isinstance(r, dict):
        raise ValueError("not a rule")
    r = {k: v for k, v in r.items() if k in TRIGGERS + ACTIONS + ("name", "care", "judge", "days")}
    kinds = [k for k in TRIGGERS if k in r and k != "every"] or (["every"] if "every" in r else [])
    if len(kinds) != 1:
        raise ValueError("need exactly one trigger")
    if "at" in r and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(r["at"])):
        raise ValueError("bad time")
    if "page_changed" in r and not str(r["page_changed"]).startswith(("http://", "https://")):
        raise ValueError("page needs an http(s) URL")
    if "every" in r:
        r["every"] = max(1, float(r["every"]))  # never poll faster than once a minute
    if "lab" in r:
        r["lab"] = str(r["lab"])
    r["name"] = str(r.get("name") or kinds[0])[:40]
    return r


def watch(request: str, remove: str = "") -> str:
    rules = load(SCHED, [])
    if remove:
        keep = [r for r in rules if remove.lower() not in str(r.get("name", "")).lower()]
        SCHED.write_text(json.dumps(keep, indent=1))
        return f"removed {len(rules) - len(keep)} rule(s)"
    if request.strip().lower() in ("", "list"):
        return "\n".join(f"- {r.get('name', '?')}: {json.dumps({k: v for k, v in r.items() if k != 'name'})[:150]}"
                          for r in rules) or "no rules"
    hosts = ", ".join(load(ALERTS, {}).get("fails", {})) or "pve1, pve2, Router, Internet"
    for attempt in (1, 2):  # free models sometimes return an invalid rule: one retry, then say why
        v = ask(RULE.replace("HOSTS", hosts), request[:1000])
        if "error" in v:
            return f"not added: {v['error']}"
        raw = v.get("rule") if isinstance(v.get("rule"), dict) else {}
        for h in hosts.split(", "):  # models sometimes write {"pve2": "down"} instead of {"lab": "pve2"}
            if h in raw and "lab" not in raw:
                raw.pop(h); raw["lab"] = h
        try:
            r = check_rule(raw)
            break
        except ValueError as e:
            if attempt == 2:
                return f"not added: the rule came back invalid ({e}); try wording it differently"
    for k in ("goal", "steps", "digest", "push"):  # watch rules only notify (judged); PC actions are added by hand
        r.pop(k, None)
    r["judge"] = True
    named = [h for h in hosts.split(", ") if re.search(rf"\b{re.escape(h)}\b", request, re.I)]
    if r.get("lab") == "down" and len(named) == 1:
        r["lab"] = named[0]  # the model tends to widen "pve2 is down" to "any host is down"
    SCHED.write_text(json.dumps(rules + [r], indent=1))
    return "added: " + json.dumps(r)


def tick(st):
    lt = local()
    for r in load(SCHED, []):
        k = hashlib.sha1(json.dumps(r, sort_keys=True).encode()).hexdigest()[:12]
        try:
            why = fires(r, k, st, lt)
        except Exception as e:
            ft._log(f"[auto] rule {k} check failed: {str(e)[:120]}")
            continue
        if why:
            act(r, why)


def loop():
    since = str(int(time.time()))
    st = load(STATE, {})
    while True:
        try:
            if CMD and PIN:
                with urllib.request.urlopen(f"https://ntfy.sh/{CMD}/json?poll=1&since={since}", timeout=15) as r:
                    for raw in r.read().decode().splitlines():
                        m = json.loads(raw)
                        since = m.get("id", since)
                        t = str(m.get("message", "")).strip()
                        if t.startswith(PIN + " ") and len(t) > len(PIN) + 1:
                            act({"route": t[len(PIN) + 1:].strip()}, "phone")
                        elif t:
                            ft._log("[auto:phone] ignored message without the right PIN")
        except Exception:
            pass
        try:
            if OUTBOX.exists():  # the Claude planner (or anything) leaves a message here
                t, _, body = OUTBOX.read_text(errors="replace").partition("\n")
                OUTBOX.unlink()
                push(t.strip() or "Jarvis", body.strip() or t)
                ft._log(f"[auto] outbox pushed: {t[:60]!r}")
        except Exception:
            pass
        try:
            if time.time() - st.get("score#t", 0) > 3600:
                SCORE.write_text(scorecard())
                st["score#t"] = time.time()
        except Exception:
            pass
        try:
            tick(st)
            STATE.write_text(json.dumps(st))
        except Exception:
            pass
        time.sleep(20)


def start():
    threading.Thread(target=loop, daemon=True).start()


if __name__ == "__main__":  # self-check: venv/bin/python autonomy.py (fakes the PC, touches nothing)
    lt = time.gmtime(0)  # Thursday 00:00
    st, flip = {}, iter([False, True, True, False, True])
    ft.PC = {"ps": lambda c, t: (True, "Spotify\nChrome" if next(flip) else "Chrome")}
    r = {"app_opened": "spotify"}
    assert fires(r, "a", st, lt) is None  # first check: only learns the state
    st["a#t"] = 0; assert fires(r, "a", st, lt) == "app_opened: spotify"  # False -> True
    st["a#t"] = 0; assert fires(r, "a", st, lt) is None  # still open: no repeat
    st["a#t"] = 0; assert fires(r, "a", st, lt) is None  # closed
    st["a#t"] = 0; assert fires(r, "a", st, lt) == "app_opened: spotify"  # opened again
    assert fires(r, "a", st, lt) is None  # checked too recently
    assert fires({"at": "00:00"}, "b", st, lt) == "at 00:00" and fires({"at": "00:00"}, "b", st, lt) is None
    assert fires({"at": "00:00", "days": "mon"}, "c", st, lt) is None
    pages = iter(["<p>a</p><script>x</script>", "<p>a</p><script>y</script>", "<p>b</p>"])
    page_text = lambda u: re.sub(r"<[^>]+>", "", re.sub(r"(?is)<script\b.*?</script>", "", next(pages)))
    assert fires({"page_changed": "u"}, "d", st, lt) is None
    st["d#t"] = 0; assert fires({"page_changed": "u"}, "d", st, lt) is None  # only a script changed
    st["d#t"] = 0; assert fires({"page_changed": "u"}, "d", st, lt).startswith("page changed: u")
    assert check_rule({"name": "x", "page_changed": "https://a.b", "every": 0.1, "judge": True, "evil": 1}) == \
        {"name": "x", "page_changed": "https://a.b", "every": 1, "judge": True}
    for bad in ({"at": "25:00"}, {"page_changed": "a.b"}, {"push": "x"}, {"at": "07:00", "lab": "down"}):
        try:
            check_rule(bad); raise AssertionError(bad)
        except ValueError:
            pass
    ask = lambda s, u: {"verdict": "maybe?"}
    assert judge({}, "e") == ("unsure", "")
    ask = lambda s, u: 1 / 0
    assert judge({}, "e")[0] == "important"  # free models down: still alert
    pages = iter(["<p>Grades. Nothing yet.</p>", "<p>Grades. Nothing yet. Final grade posted: A.</p>"])
    st["e#t"] = 0; fires({"page_changed": "u"}, "e", st, lt)
    st["e#t"] = 0; assert fires({"page_changed": "u"}, "e", st, lt).endswith("New on the page: Final grade posted: A.")
    assert abs(entropy(0.9) - SURE) < 0.005 and entropy(0.5) == 1.0
    assert mem_p(None, [{"v": [1.0], "y": 1, "w": 1}]) == 0.5 and mem_p([1.0, 0.0], []) == 0.5
    MEMORY = Path("/tmp/memory_selfcheck.json"); MEMORY.unlink(missing_ok=True)
    for _ in range(9):
        learn([1.0, 0.0], True, x="grades: final grade posted", rule="Solo")
    assert abs(mem_p([0.0, 1.0], rule_ex("Solo")) - 10 / 11) < 1e-9  # one class only: counts, (1+9)/(2+9)
    assert mem_p([1.0, 0.0], rule_ex("Other")) == 0.5  # memory is per rule
    import random
    rnd = random.Random(7)
    u = lambda c: [x / math.sqrt(sum(y * y for y in c)) for x in c]
    for i in range(12):  # two noisy clusters sharing a big common component (like a page's boilerplate)
        learn(u([1.5, 1 + rnd.random() * .3, rnd.random() * .3]), True, 1.0, "tap", "useful", "Grades")
        learn(u([1.5, rnd.random() * .3, 1 + rnd.random() * .3]), False, 0.5, "judge", "noise", "Grades")
    E = rule_ex("Grades")
    pu, pn = mem_p(u([1.5, 1.1, .1]), E), mem_p(u([1.5, .1, 1.1]), E)
    assert pu > 0.9 and entropy(pu) < SURE and pn < 0.1 and entropy(pn) < SURE, (pu, pn)
    assert 0.2 < mem_p(u([1.5, .6, .6]), E) < 0.8  # halfway between: unsure, goes to the judge
    m = load(MEMORY, {})
    assert m["taps"] == 21 and len(m["ex"]) == 33 and m["ex"][-1]["src"] == "judge"
    learn(None, True); assert len(load(MEMORY, {})["ex"]) == 33  # no vector (Ollama down): nothing stored
    g1, g2, pv = (embed(f"page changed: https://x.edu\nNew on the page: {t}") for t in
                  ("Final grade posted for MATH 1314", "Midterm grade posted for ENGL 1301", "host pve2 is down"))
    if g1:  # live check against the VM's Ollama, skipped when it is down
        cos = lambda u, w: sum(x * y for x, y in zip(u, w))
        assert abs(cos(g1, g1) - 1) < 1e-3 and cos(g1, g2) > cos(g1, pv), (cos(g1, g2), cos(g1, pv))
    else:
        print("note: Ollama embedding not reachable, live check skipped")
    now = time.mktime((2026, 12, 14, 12, 0, 0, 0, 0, -1))
    L = ["2026-12-10 09:00:00 [a] END action success: Opened X (5s, tokens {'groq': 1000, 'gemini': 200})",
         "2026-12-10 10:00:00 [b] END action failure: hit the limit (9s, tokens {'groq': 800})",
         "2026-12-11 10:00:00 [c] END action success: recipe replayed (4 steps, 0 tokens) (5s, tokens {'groq': 0})",
         "2026-12-12 10:00:00 [d] END build success: built 1 file(s) (60s, tokens {'gemini': 3000})",
         "2026-12-03 10:00:00 [e] END action failure: old week (1s, tokens {'groq': 50})",
         "2026-12-03 11:00:00 [f] END action success: old week (1s, tokens {'groq': 50})"]
    T = [{"t": now - 3600, "p": 0.9, "y": 1}, {"t": now - 7200, "p": 0.8, "y": 0}]
    c = scorecard(now=now, log_lines=L, taps=T)
    assert "Success rate: 3/4 = 75% (week before: 50%)" in c, c
    assert "Cost per success: 1,667 free tokens (100)" in c, c  # (1200+800+0+3000)/3
    assert "Reuse rate: 1/4 = 25%" in c and "Memory spot checks agree: 1/2 = 50%" in c, c
    assert "0.325 over 2 checks" in c, c  # ((0.9-1)^2 + (0.8-0)^2) / 2
    assert "Failure causes: other 1" in c, c
    L2 = [f"2026-12-1{d} 10:00:00 [x] END action failure: {w} (1s, tokens {{}})" for d, w in
          ((0, "timed out after 4 steps"), (1, "timed out after 2 steps"), (2, "timed out after 9 steps"),
           (2, "stopped (cancel_task or kill switch) after 3 steps"), (3, "hit the 15-step limit"))]
    assert weak_spots(L2, now) == "Failure causes: timed out 3 (rising), stopped by you 1, ran out of steps 1", weak_spots(L2, now)
    good = [{"t": time.time(), "p": 0.95, "y": 1}] * 30
    assert trusted(rows=good) and trusted(rows=good[:5] + [{"t": time.time(), "p": 0.95, "y": 0}] * 4)
    assert not trusted(rows=good[:10] + [{"t": time.time(), "p": 0.95, "y": 0}] * 10), "half wrong: stop deciding alone"
    R = [{"t": 10, "cap": "job", "by": "local"}, {"t": 10, "cap": "job", "by": "model"}, {"t": 10, "cap": "action", "by": "model"},
         {"t": 10, "cap": "action", "by": "model"}, {"t": 10, "cap": "judge", "by": "local"}, {"t": 1, "cap": "job", "by": "model"}]
    r = "\n".join(readiness(5, [{"t": 9, "p": 0.9, "y": 1}, {"t": 9, "p": 0.8, "y": 0}], R))
    assert "no model: 1/2 = 50%" in r and "memory alone: 1/1 = 100%" in r and "spot checks: 1/2 = 50%" in r, r
    assert "lower bound 9%" in r and "Model calls by stage: action 2" in r, r
    R2 = [{"t": 10, "cap": "route", "by": "shadow", "agree": True}] * 9 + [{"t": 10, "cap": "route", "by": "shadow", "agree": None}]
    r = "\n".join(readiness(5, [], R2))
    assert "claimed a command: 9/9, 95% lower bound 70%" in r and "said action: no samples yet" in r, r
    print("autonomy self-check ok")
