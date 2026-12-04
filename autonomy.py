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
watch("<plain English>") turns a request into a judged rule with a free model (one call per rule)."""
import difflib, hashlib, html, json, os, re, threading, time, urllib.request
from pathlib import Path
import free_task as ft
SCHED = Path("/home/jarvis/work/data/schedule.json")
STATE = Path("/home/jarvis/work/data/autonomy_state.json")  # kept across restarts so nothing re-fires
ALERTS = Path("/var/lib/jarvis-alerts/state.json")
OUTBOX = Path("/home/jarvis/work/data/push.txt")  # first line = title, rest = message; pushed then deleted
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
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg[:3000].encode(),
                               method="POST", headers={"Title": title[:80]}), timeout=10).read()
    except Exception:
        pass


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
            verdict, say = judge(r, f"{why}\n{msg}")
            ft._log(f"[auto] {why.splitlines()[0]} -> judge {verdict}: {say!r}")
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
                            act({"goal": t[len(PIN) + 1:].strip()}, "phone")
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
    print("autonomy self-check ok")
