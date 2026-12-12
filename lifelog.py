"""Life log: a plain diary of the user's day (places, music, PC, Jarvis jobs, notes) in SQLite, kept on the VM.

No AI anywhere: writing is one INSERT; the common questions ("where was I yesterday", "when was I last at X",
"what did I do today", "what was I listening to") are picked by regex and answered by SQL + a template.

Prediction ("what do I usually do now?") combines two counts, both Laplace-smoothed (alpha=1) over the last 60 days:
  Markov chain   P(next=j | now=i) = (n_ij + a) / (n_i + a*K)       n_ij: times state j followed state i (< 3 h apart)
  time prior     P(j | hour h)    = (h_j + a) / (H + a*K)           h_j: times j happened within +-1 h of this hour
  score(j) ~ P(j|i) * P(j|h), normalised over the K states seen (naive Bayes: routine x time of day).
It only speaks when the best state has >= 35% and the current state has >= 3 past transitions.

Place names come from git-ignored local.json "places": {"Name": [lat, lon, radius_m]}. No personal data in this file.
"""
import math
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DB = Path.home() / "work" / "lifelog" / "life.db"
try:
    import local_cfg
    TZ = ZoneInfo(local_cfg.TZNAME)
    PLACES = {str(k): v for k, v in dict(local_cfg.C.get("places") or {}).items()}
except Exception:  # noqa: BLE001
    TZ, PLACES = ZoneInfo("UTC"), {}
KINDS = {"place", "music", "pc", "job", "note", "phone", "sleep", "wake", "workout"}
_lock = threading.Lock()
_last: dict = {}


def _db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=5)
    c.execute("create table if not exists ev(ts real, kind text, value text, detail text)")
    c.execute("create index if not exists ev_ts on ev(ts)")
    return c


def add(kind: str, value, detail="", ts: float | None = None, dedupe: bool = False) -> None:
    """One diary line. dedupe: skip when it repeats this kind's last value (PC/place samplers)."""
    value = re.sub(r"\s+", " ", str(value)).strip()[:200]
    if kind not in KINDS or not value or value.startswith("smoke-test"):
        return
    with _lock, _db() as c:
        if dedupe:
            if kind not in _last:
                r = c.execute("select value from ev where kind=? order by ts desc limit 1", (kind,)).fetchone()
                _last[kind] = r[0] if r else None
            if _last[kind] == value:
                return
        _last[kind] = value
        c.execute("insert into ev values (?,?,?,?)", (ts or time.time(), kind, value, str(detail)[:300]))


def _meters(a, b) -> float:  # haversine
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(h))


def place_name(lat: float, lon: float) -> str:
    best = min(((_meters((lat, lon), v[:2]), k, (v[2] if len(v) > 2 else 150)) for k, v in PLACES.items()), default=None)
    return best[1] if best and best[0] <= best[2] else f"{lat:.3f},{lon:.3f}"


def add_place(lat=None, lon=None, name: str = "", leaving: bool = False) -> str:
    n = name.strip() or (place_name(float(lat), float(lon)) if lat is not None and lon is not None else "")
    if not n:
        return ""
    add("place", "on the move" if leaving else n, f"{lat},{lon}" if lat is not None else "", dedupe=True)
    return n


def add_pc(where: str) -> None:
    """From the PC's 'window title | url' line: the label is the site's host, or the app (last ' - ' part)."""
    title, _, url = where.partition(" | ")
    m = re.match(r"(?:https?://)?(?:www\.)?([^/:]+)", url.strip())
    label = m.group(1) if url.strip() and m else title.rsplit(" - ", 1)[-1].strip()
    add("pc", label or title, where[:300], dedupe=True)


# ---- reading -----------------------------------------------------------------------------------------------------
def _rows(t0: float, t1: float, kind: str | None = None) -> list:
    with _db() as c:
        q = "select ts, kind, value, detail from ev where ts>=? and ts<?" + (" and kind=?" if kind else "") + " order by ts"
        return c.execute(q, (t0, t1, kind) if kind else (t0, t1)).fetchall()


_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _day(text: str):
    """(start, end, label) for today / yesterday / last night / a weekday / N days ago; None when unclear."""
    now = datetime.now(TZ)
    mid = now.replace(hour=0, minute=0, second=0, microsecond=0)
    t = text.lower()
    if "yesterday" in t or "last night" in t:
        d, label = mid - timedelta(days=1), "yesterday"
    elif m := re.search(r"(\d+|two|three|four|five|six) days? ago", t):
        n = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}.get(m.group(1)) or int(m.group(1))
        d, label = mid - timedelta(days=n), f"{n} days ago"
    elif m := re.search(r"\b(" + "|".join(_DAYS) + r")\b", t):
        back = (now.weekday() - _DAYS.index(m.group(1))) % 7 or 7
        d, label = mid - timedelta(days=back), "on " + m.group(1).title()
    else:
        d, label = mid, "today"
    return d.timestamp(), (d + timedelta(days=1)).timestamp(), label


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%-I:%M %p").replace(":00 ", " ")


def _dur(s: float) -> str:
    m = int(s // 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h"


def _spans(rows: list, end: float, cap: float) -> list:
    """[(value, start, seconds)]: each event lasts until the next one of its kind (capped)."""
    out = []
    for i, (ts, _, v, _) in enumerate(rows):
        nxt = rows[i + 1][0] if i + 1 < len(rows) else min(end, time.time())
        out.append((v, ts, max(0.0, min(nxt - ts, cap))))
    return out


def _say_list(xs: list) -> str:
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def where(text: str) -> str:
    t0, t1, label = _day(text)
    places = [p for p in _spans(_rows(t0, t1, "place"), t1, 12 * 3600) if p[0] != "on the move"]
    if not places:
        return f"I don't have any places logged {label}."
    if m := re.search(r"\bat (\d{1,2})(?::(\d\d))?\s*(am|pm)?", text.lower()):
        h = int(m.group(1)) % 12 + (12 if (m.group(3) == "pm" or (not m.group(3) and int(m.group(1)) < 8)) else 0)
        at = datetime.fromtimestamp(t0, TZ).replace(hour=h, minute=int(m.group(2) or 0)).timestamp()
        here = [p for p in places if p[1] <= at < p[1] + p[2]]
        return f"At {_clock(at)} {label} you were at {here[0][0]}." if here else f"I don't know where you were at {_clock(at)}."
    parts = [f"{v} at {_clock(s)}" + (f" for {_dur(d)}" if d >= 600 else "") for v, s, d in places[-6:]]
    return f"{label.capitalize()}: {_say_list(parts)}."


def last_at(name: str) -> str:
    with _db() as c:
        r = c.execute("select ts, value from ev where kind='place' and lower(value) like ? order by ts desc limit 1",
                      (f"%{name.lower().strip()}%",)).fetchone()
    if not r:
        return f"I have no visit to {name.strip()} logged."
    d = datetime.fromtimestamp(r[0], TZ)
    days = (datetime.now(TZ).date() - d.date()).days
    when = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago, on {d.strftime('%A')}"
    return f"Last time at {r[1]} was {when} at {_clock(r[0])}."


def music(text: str) -> str:
    t0, t1, label = _day(text)
    rows = _rows(t0, t1, "music")
    if not rows:
        return f"No music logged {label}."
    last = [r[2] for r in rows[-3:]][::-1]
    return f"{len(rows)} music plays {label}. Latest: {_say_list(last)}."


def day(text: str) -> str:
    t0, t1, label = _day(text)
    rows = _rows(t0, t1)
    if not rows:
        return f"Nothing logged {label} yet."
    by = defaultdict(list)
    for r in rows:
        by[r[1]].append(r)
    bits = []
    pl = [v for v, s, d in _spans(by["place"], t1, 12 * 3600) if v != "on the move"]
    if pl:
        bits.append("you were at " + _say_list(list(dict.fromkeys(pl))[:4]))
    pc = Counter()
    for v, s, d in _spans(by["pc"], t1, 900):
        pc[v] += d
    if pc:
        top = [f"{k} {_dur(v)}" for k, v in pc.most_common(3) if v >= 300]
        if top:
            bits.append("on the PC mostly " + _say_list(top))
    if by["music"]:
        bits.append(f"{len(by['music'])} song" + ("s" if len(by["music"]) > 1 else ""))
    if by["job"]:
        bits.append(f"I ran {len(by['job'])} job" + ("s" if len(by["job"]) > 1 else "") + " for you")
    if by["note"]:
        bits.append("notes: " + _say_list([r[2] for r in by["note"][-2:]]))
    return f"{label.capitalize()}: " + "; ".join(bits) + "." if bits else f"Only a few small things logged {label}."


def screen_time(app: str, text: str) -> str:
    t0, t1, label = _day(text)
    tot = sum(d for v, s, d in _spans(_rows(t0, t1, "pc"), t1, 900) if app.lower().strip() in v.lower())
    return f"About {_dur(tot)} on {app.strip()} {label}." if tot >= 60 else f"Barely any {app.strip()} {label}."


# ---- prediction --------------------------------------------------------------------------------------------------
def _state(kind: str, value: str) -> str:
    if kind == "music":
        return "music"
    if kind == "job":
        return "job:" + (value.split() or ["?"])[0].lower()
    return f"{kind}:{value}"


def _say_state(s: str) -> str:
    k, _, v = s.partition(":")
    return {"music": "put music on", "place": f"head to {v}", "pc": f"open {v}", "job": f"have me {v} something",
            "sleep": "go to sleep", "wake": "wake up", "workout": "work out", "note": f"note {v}"}.get(k, s)


def predict(now: float | None = None):
    """(state, probability) of the user's most likely next move, or None when the evidence is thin."""
    now = now or time.time()
    rows = _rows(now - 60 * 86400, now)
    if len(rows) < 10:
        return None
    seq = [(r[0], _state(r[1], r[2])) for r in rows]
    trans, n_i, hours, H = defaultdict(Counter), Counter(), Counter(), 0
    hr = datetime.fromtimestamp(now, TZ).hour
    for (t, a), (t2, b) in zip(seq, seq[1:]):
        if a != b and t2 - t < 3 * 3600:
            trans[a][b] += 1
            n_i[a] += 1
    for t, s in seq:
        if min(abs(datetime.fromtimestamp(t, TZ).hour - hr), 24 - abs(datetime.fromtimestamp(t, TZ).hour - hr)) <= 1:
            hours[s] += 1
            H += 1
    cur = seq[-1][1]
    states = {s for _, s in seq} - {cur}
    if n_i[cur] < 3 or not states:
        return None
    K = len(states) + 1
    score = {j: (trans[cur][j] + 1) / (n_i[cur] + K) * (hours[j] + 1) / (H + K) for j in states}
    z = sum(score.values())
    best = max(score, key=score.get)
    p = score[best] / z
    return (best, p) if p >= 0.35 else None


def usual() -> str:
    r = predict()
    if not r:
        return "I don't know your routine well enough yet. Give me a few more days of logs."
    return f"Around now you usually {_say_state(r[0])}. About {round(r[1] * 100)} percent sure."


def summary() -> str:
    """One short line for the chat model's context (cheap: about 30 tokens)."""
    try:
        s = day("today")
        r = predict()
        return s + (f" Likely next: {_say_state(r[0])} ({round(r[1] * 100)}%)." if r else "")
    except Exception:  # noqa: BLE001
        return ""


# ---- questions (regex -> lookup, no AI) --------------------------------------------------------------------------
_PRE = r"^(?:hey\s+)?(?:jarvis\s*,?\s*)?(?:yo\s+)?(?:do you know\s+|can you tell me\s+|remind me\s+)?"
_Q = [
    (re.compile(_PRE + r"when (?:was|were) (?:i|we) last (?:at|in) (.+?)[?.!]*$", re.I), lambda m, t: last_at(m.group(1))),
    (re.compile(_PRE + r"when did (?:i|we) last (?:go to|visit|hit) (.+?)[?.!]*$", re.I), lambda m, t: last_at(m.group(1))),
    (re.compile(_PRE + r"(?:the )?last time (?:i|we) (?:was|were|went) (?:at|to|in) (.+?)[?.!]*$", re.I), lambda m, t: last_at(m.group(1))),
    (re.compile(_PRE + r"where (?:was|were|did) (?:i|we)(?: go| been)?\b.*$", re.I), lambda m, t: where(t)),
    (re.compile(_PRE + r"where have (?:i|we) been\b.*$", re.I), lambda m, t: where(t)),
    (re.compile(_PRE + r"what (?:was|were|have) (?:i|we) (?:been )?listen(?:ing)? to\b.*$|what (?:songs|music) did (?:i|we|you) play\b.*$", re.I),
     lambda m, t: music(t)),
    (re.compile(_PRE + r"how (?:long|much time) (?:was i|did i spend|have i spent) on (.+?)(?: today| yesterday| on \w+day)?[?.!]*$", re.I),
     lambda m, t: screen_time(m.group(1), t)),
    (re.compile(_PRE + r"(?:what did (?:i|we) (?:do|get up to)|what have (?:i|we) (?:done|been up to)|how was my day|recap my day|my day so far)\b.*$", re.I),
     lambda m, t: day(t)),
    (re.compile(_PRE + r"(?:what do i usually do(?: now| around now| at this time)?|what'?s my (?:usual|routine)(?: now)?|predict me|what am i (?:gonna|going to) do next)[?.!]*$", re.I),
     lambda m, t: usual()),
]
_NOTE = re.compile(_PRE + r"(?:log|note|remember) (?:that )?(?:i |i'?m |i just )(.{3,120}?)[.!]*$", re.I)


def answer(msg: str) -> str | None:
    """A diary question -> a spoken answer from SQL; None for anything else (it goes on to the model)."""
    t = msg.strip()
    if len(t) > 120:
        return None
    if m := _NOTE.match(t):
        add("note", m.group(1))
        return "Logged."
    for rx, fn in _Q:
        if m := rx.match(t):
            try:
                return fn(m, t)
            except Exception:  # noqa: BLE001
                return None
    return None
