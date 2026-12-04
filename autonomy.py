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
Before the free judge, a naive-Bayes filter learned from your Useful / Not useful taps decides alone when it is
sure (entropy < 0.47 bits, i.e. p > 0.9 or p < 0.1): 0 tokens. Taps arrive on the ntfy topic <JARVIS_CMD_TOPIC>-fb."""
import difflib, hashlib, html, json, math, os, re, threading, time, urllib.request
from pathlib import Path
import free_task as ft
SCHED = Path("/home/jarvis/work/data/schedule.json")
STATE = Path("/home/jarvis/work/data/autonomy_state.json")  # kept across restarts so nothing re-fires
ALERTS = Path("/var/lib/jarvis-alerts/state.json")
OUTBOX = Path("/home/jarvis/work/data/push.txt")  # first line = title, rest = message; pushed then deleted
FEEDBACK = Path("/home/jarvis/work/data/feedback_log.jsonl")  # one line per tap: time, predicted p, answer y
SCORE = Path("/home/jarvis/work/data/scorecard.txt")  # rewritten hourly; the planner reads it
PENDING = Path("/home/jarvis/work/data/feedback_pending.json")  # pushed event id -> features
BAYES = Path("/home/jarvis/work/data/bayes.json")  # class counts + per-word counts, learned from feedback
SURE = 0.47  # bits: below this the Bayes filter decides alone (= p above 0.9 or below 0.1)
STOP = set("the and for with that this from your you are was were have has had will can not but all any new page "
           "changed http https www com org net".split())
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


FB = f"{CMD}-fb" if CMD else ""  # as private as the command topic; carries only "fb_<id>_<0|1>", never commands


def push(title, msg, fid=""):
    if not TOPIC:
        return
    h = {"Title": title[:80]}
    if fid and FB:
        h["Actions"] = "; ".join(f"http, {lbl}, https://ntfy.sh/{FB}, method=POST, body=fb_{fid}_{y}, clear=true"
                                 for lbl, y in (("Useful", 1), ("Not useful", 0)))
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg[:3000].encode(),
                               method="POST", headers=h), timeout=10).read()
    except Exception:
        pass


def feats(r, event):
    """Bernoulli features: unique words (3+ letters, no stopwords) plus which rule and trigger fired."""
    # shortcut: drops tokens with digits (ids, hashes, times); keep them if numbers ever matter (e.g. prices)
    words = {w for w in re.findall(r"\b[a-z][a-z']{2,}\b", event.lower()) if w not in STOP}
    return sorted(words | {f"rule:{r.get('name', '')}".lower(), "kind:" + event.split(":", 1)[0].lower()})


def bayes_p(f, m):
    """P(important | features) by naive Bayes with add-one smoothing, computed in log space."""
    n = m.get("n", {})
    lp = {}
    for c in ("imp", "noise"):
        nc, tot = n.get(c, 0), n.get("imp", 0) + n.get("noise", 0)
        cnt = m.get("w", {}).get(c, {})
        lp[c] = math.log((nc + 1) / (tot + 2)) + sum(math.log((cnt.get(w, 0) + 1) / (nc + 2)) for w in f)
    return 1 / (1 + math.exp(lp["noise"] - lp["imp"]))


def entropy(p):
    return -sum(q * math.log2(q) for q in (p, 1 - p) if q > 0)


def learn(f, y, weight=1.0):
    m = load(BAYES, {})
    c = "imp" if y else "noise"
    n = m.setdefault("n", {})
    n[c] = n.get(c, 0) + weight
    cnt = m.setdefault("w", {}).setdefault(c, {})
    for w in f:
        cnt[w] = cnt.get(w, 0) + weight
    m["taps"] = m.get("taps", 0) + (weight == 1.0)
    BAYES.write_text(json.dumps(m))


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
    m = load(BAYES, {})
    out.append(f"Filter learned from {m.get('taps', 0)} taps ({m.get('n', {}).get('imp', 0):g} useful / "
               f"{m.get('n', {}).get('noise', 0):g} noise, model labels at half weight)")
    out.append("Pages changed (24h): " + (", ".join(ch) if ch else "none"))
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(day_ago))
    try:
        fails = [l[20:] for l in ft.LOG.read_text(errors="replace").splitlines()[-4000:]
                 if l[:19] >= since and " END " in l and "failure" in l]
    except Exception:
        fails = []
    out.append(f"Failed jobs (24h): {len(fails)}" + "".join(f"\n- {f[:110]}" for f in fails[-3:]))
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
            "useful": sum(x["y"] for x in fb), "brier": sum((x["p"] - x["y"]) ** 2 for x in fb) / len(fb) if fb else None}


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
           f"Alert precision: {pct(w['useful'], w['taps'])}{was(prev['useful'], prev['taps'])}",
           "Calibration (Brier, 0 perfect, 0.25 coin flip): "
           + (f"{w['brier']:.3f} over {w['taps']} taps" if w["brier"] is not None else "no taps yet")
           + (f" ({prev['brier']:.3f})" if prev["brier"] is not None else "")]
    return "\n".join(out + readiness(now - days * 86400, taps))


def shadow(rows, cap, label):
    R = [r for r in rows if r.get("cap") == cap and r.get("by") == "shadow" and r.get("agree") is not None][-200:]
    k, n = sum(bool(r["agree"]) for r in R), len(R)
    live = sum(r.get("cap") == cap and r.get("by") == "local" for r in rows)
    return (f"{label}: {k}/{n}, 95% lower bound {100 * ft.wilson_low(k, n):.0f}% (takes over at 95%, needs 30+)"
            + (f"; LIVE, decided {live} times" if live else "") if n else f"{label}: no samples yet")


def readiness(t0, taps, rows=None):
    """How close each job is to running without free models: local share, plus Bayes-vs-you agreement judged by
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
            f"Alert decisions by Bayes alone: {share('judge')}",
            f"Bayes agrees with your taps: {pct(agree, len(fb))}, 95% lower bound "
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
            if r.get("push"):
                out.append(str(r["push"]))
        except Exception as e:
            out.append(f"error: {str(e)[:150]}")
        msg = "\n".join(out) or "(no actions)"
        title = f"Jarvis: {r.get('name') or why.splitlines()[0]}"
        if r.get("judge"):
            f = feats(r, why if msg == "(no actions)" else f"{why}\n{msg}")
            p = bayes_p(f, load(BAYES, {}))
            if entropy(p) < SURE:
                verdict, say, by = ("important" if p > 0.5 else "noise"), why.splitlines()[0][:200], f"bayes p={p:.2f}"
            else:
                verdict, say = judge(r, f"{why}\n{msg}")
                by = f"free judge (bayes p={p:.2f} unsure)"
                if verdict != "unsure":  # shortcut: model verdicts teach Bayes at half weight; taps outweigh them
                    learn(f, verdict == "important", 0.5)
            ft._log(f"[auto] {why.splitlines()[0]} -> {verdict} by {by}: {say!r}")
            ft.college("judge", "local" if by.startswith("bayes") else "model", why[:400], verdict, p=round(p, 3))
            if verdict == "important":
                fid = hashlib.sha1(f"{time.time()}{why}".encode()).hexdigest()[:8]
                pend = load(PENDING, {})
                pend[fid] = {"f": f, "p": round(p, 3)}
                PENDING.write_text(json.dumps(dict(list(pend.items())[-200:])))
                push(title, f"{say}\n{why}"[:3000], fid)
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
    since = fb_since = str(int(time.time()))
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
                            act({"goal": t[len(PIN) + 1:].strip()}, "phone")
                        elif t:
                            ft._log("[auto:phone] ignored message without the right PIN")
        except Exception:
            pass
        try:
            if FB:
                with urllib.request.urlopen(f"https://ntfy.sh/{FB}/json?poll=1&since={fb_since}", timeout=15) as r:
                    for raw in r.read().decode().splitlines():
                        m = json.loads(raw)
                        fb_since = m.get("id", fb_since)
                        hit = re.fullmatch(r"fb_([0-9a-f]{8})_([01])", str(m.get("message", "")).strip())
                        pend = load(PENDING, {})
                        if hit and hit.group(1) in pend:
                            e, y = pend.pop(hit.group(1)), int(hit.group(2))
                            learn(e["f"] if isinstance(e, dict) else e, y == 1)
                            if isinstance(e, dict):
                                with FEEDBACK.open("a") as fh:
                                    fh.write(json.dumps({"t": time.time(), "p": e["p"], "y": y}) + "\n")
                            PENDING.write_text(json.dumps(pend))
                            ft._log(f"[auto] feedback {hit.group(1)}: {'useful' if hit.group(2) == '1' else 'not useful'}")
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
    m = {"n": {"imp": 10, "noise": 40}, "w": {"imp": {"grade": 6, "posted": 5}, "noise": {"grade": 1, "posted": 8}}}
    p = bayes_p(["grade", "posted"], m)
    assert abs(p - 0.8846) < 0.001 and abs(entropy(p) - 0.516) < 0.002 and entropy(p) > SURE  # escalates
    assert abs(entropy(0.9) - SURE) < 0.005 and bayes_p(["x"], {}) == 0.5 and entropy(0.5) == 1.0
    BAYES = Path("/tmp/bayes_selfcheck.json"); BAYES.unlink(missing_ok=True)
    for _ in range(20):
        learn(["grade", "posted", "kind:page changed"], True)
        learn(["cookie", "banner", "kind:page changed"], False)
    m = load(BAYES, {})
    assert bayes_p(["grade", "posted"], m) > 0.9 and bayes_p(["cookie", "banner"], m) < 0.1 and m["taps"] == 40
    assert len(feats({"name": "Grades"}, "page changed: https://x.edu\nNew: Final grade posted")) == 6
    assert "bce" not in feats({}, "uuid fb56bce6-0cc6 changed")  # no letter runs from inside ids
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
    assert "Reuse rate: 1/4 = 25%" in c and "Alert precision: 1/2 = 50%" in c, c
    assert "0.325 over 2 taps" in c, c  # ((0.9-1)^2 + (0.8-0)^2) / 2
    R = [{"t": 10, "cap": "job", "by": "local"}, {"t": 10, "cap": "job", "by": "model"}, {"t": 10, "cap": "action", "by": "model"},
         {"t": 10, "cap": "action", "by": "model"}, {"t": 10, "cap": "judge", "by": "local"}, {"t": 1, "cap": "job", "by": "model"}]
    r = "\n".join(readiness(5, [{"t": 9, "p": 0.9, "y": 1}, {"t": 9, "p": 0.8, "y": 0}], R))
    assert "no model: 1/2 = 50%" in r and "Bayes alone: 1/1 = 100%" in r and "taps: 1/2 = 50%" in r, r
    assert "lower bound 9%" in r and "Model calls by stage: action 2" in r, r
    R2 = [{"t": 10, "cap": "route", "by": "shadow", "agree": True}] * 9 + [{"t": 10, "cap": "route", "by": "shadow", "agree": None}]
    r = "\n".join(readiness(5, [], R2))
    assert "claimed a command: 9/9, 95% lower bound 70%" in r and "said action: no samples yet" in r, r
    print("autonomy self-check ok")
