"""Task board + approval cards (Duet-style) in SQLite. Every write to tasks/cards appends an event in the same
transaction; the HUD streams events from /feed. Pure Python, no AI calls."""
import json
import math
import random
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from local_cfg import TZNAME

DB = Path("/home/jarvis/work/data/jarvis.db")
TZ = ZoneInfo(TZNAME)
NEXT = {"new": {"working", "parked"}, "working": {"needs_you", "done", "parked", "failed"},
        "needs_you": {"working", "done", "parked", "failed"}, "parked": {"working"}, "done": set(), "failed": set()}
NEVER_AUTO = {"payment", "purchase", "send_message", "send_email", "payment_or_message"}  # owner: never, whatever the math
HALF_LIFE = 14  # days: a sample this old counts half
TIERS = {"ollama": 0.0, "free": 1.0}  # normalized cost per tier (rules always run first, cost 0)
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'general',
  state TEXT NOT NULL DEFAULT 'new', created REAL, updated REAL, deadline REAL, cost REAL DEFAULT 0, result TEXT,
  idem_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY, task_id INTEGER, action TEXT NOT NULL, why TEXT, risk TEXT,
  reversible INTEGER, status TEXT NOT NULL DEFAULT 'pending', created REAL, answered REAL, expires REAL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, ref_id INTEGER, ts REAL, json TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS cards_status ON cards(status);
"""


def connect(db=None):
    con = sqlite3.connect(db or DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
    for col, decl in (("after", "REAL"), ("tries", "INTEGER DEFAULT 0")):  # added for worker retries
        if col not in cols:
            con.execute(f"ALTER TABLE tasks ADD COLUMN {col} {decl}")
    return con


def _event(con, kind, ref_id, data):
    con.execute("INSERT INTO events(kind, ref_id, ts, json) VALUES(?,?,?,?)",
                (kind, ref_id, time.time(), json.dumps(data, default=str)))


def _row(con, table, rid):
    r = con.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
    return dict(r) if r else None


def _when(s):
    """Deadline as epoch seconds from '' / epoch / ISO text (naive = home time zone, local.json "tz")."""
    if s in (None, ""):
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        d = datetime.fromisoformat(str(s))
        return (d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp()


def task_add(con, title, type="general", deadline=None, cost=0.0, idem_key=None, after=None, tries=0, result=None):
    """New task id; the same idem_key returns the existing task instead of a duplicate."""
    if not title.strip():
        raise ValueError("title is empty")
    con.execute("BEGIN IMMEDIATE")
    try:
        if idem_key:
            r = con.execute("SELECT id FROM tasks WHERE idem_key=?", (idem_key,)).fetchone()
            if r:
                con.execute("COMMIT")
                return r[0]
        now = time.time()
        tid = con.execute("INSERT INTO tasks(title,type,state,created,updated,deadline,cost,idem_key,after,tries,result) "
                          "VALUES(?,?,'new',?,?,?,?,?,?,?,?)",
                          (title.strip(), type or "general", now, now, _when(deadline), float(cost or 0),
                           idem_key or None, after, tries, result)).lastrowid
        _event(con, "task", tid, _row(con, "tasks", tid))
        con.execute("COMMIT")
        return tid
    except Exception:
        con.execute("ROLLBACK")
        raise


def task_update(con, tid, state=None, result=None, deadline=None, cost=None):
    """Apply changes; illegal state transitions raise ValueError. Returns the task row."""
    con.execute("BEGIN IMMEDIATE")
    try:
        t = _row(con, "tasks", tid)
        if not t:
            raise ValueError(f"no task {tid}")
        if state and state != t["state"]:
            if state not in NEXT:
                raise ValueError(f"unknown state {state}")
            if state not in NEXT[t["state"]]:
                raise ValueError(f"illegal transition {t['state']} -> {state}")
            t["state"] = state
        if result is not None:
            t["result"] = result
        if deadline is not None:
            t["deadline"] = _when(deadline)
        if cost is not None:
            t["cost"] = float(cost)
        t["updated"] = time.time()
        con.execute("UPDATE tasks SET state=?, result=?, deadline=?, cost=?, updated=? WHERE id=?",
                    (t["state"], t["result"], t["deadline"], t["cost"], t["updated"], tid))
        _event(con, "task", tid, t)
        con.execute("COMMIT")
        return t
    except Exception:
        con.execute("ROLLBACK")
        raise




def w(ts, now=None):
    """Time-decay weight of a sample taken at epoch ts."""
    return 0.5 ** (max(0.0, (now or time.time()) - ts) / 86400 / HALF_LIFE)


def interest(con, ttype, now=None):
    """I: Beta mean (acted + 1) / (n + 2) over finished tasks of this type, acted = done, time-decayed."""
    a = n = 0.0
    for state, upd in con.execute("SELECT state, updated FROM tasks WHERE type=? AND state IN ('done','failed','parked')",
                                  (ttype,)):
        x = w(upd, now)
        n += x
        a += x * (state == "done")
    return (a + 1) / (n + 2)


def task_list(con, state=None, now=None):
    """Tasks with priority p = 0.5*U + 0.4*I - 0.1*C, best first."""
    now = now or time.time()
    q, a = ("SELECT * FROM tasks WHERE state=?", (state,)) if state else \
        ("SELECT * FROM tasks WHERE state NOT IN ('done','failed')", ())
    ts = [dict(r) for r in con.execute(q, a)]
    cmax = max([t["cost"] or 0 for t in ts] + [0]) or 1
    memo = {}
    for t in ts:
        u = math.exp(-max(0.0, t["deadline"] - now) / 3600 / 24) if t["deadline"] else 0.0
        i = memo.setdefault(t["type"], interest(con, t["type"], now))
        t["p"] = round(0.5 * u + 0.4 * i - 0.1 * (t["cost"] or 0) / cmax, 4)
    return sorted(ts, key=lambda t: (-t["p"], t["id"]))


def decide(con, action, risk="low", reversible=True, now=None):
    """(approved, reason) with no human in the loop."""
    now = now or time.time()
    if action in NEVER_AUTO:
        return False, "never automatic"
    r = con.execute("SELECT MAX(ts) FROM events WHERE kind='undo' AND json=?", (json.dumps(action),)).fetchone()[0]
    if r and now - r < HALF_LIFE * 86400:
        return False, "undone recently"
    return True, "auto"


def approve(con, action, why="", risk="low", reversible=True, task_id=None):
    """Decide, record the decision as an answered card (+ event), return (card_id, approved, reason)."""
    ok, reason = decide(con, action, risk, reversible)
    now = time.time()
    con.execute("BEGIN IMMEDIATE")
    try:
        cid = con.execute("INSERT INTO cards(task_id,action,why,risk,reversible,status,created,answered,expires) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (task_id, action, f"{why} [{reason}]", risk, int(bool(reversible)),
                                                        "approved" if ok else "declined", now, now, now)).lastrowid
        _event(con, "card", cid, _row(con, "cards", cid))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return cid, ok, reason


def undo(con, action):
    """An auto-approved action was undone: block that action type for HALF_LIFE days."""
    _event(con, "undo", None, action)


def tier_order(con, now=None, rng=random):
    """Thompson sampling: draw Beta(s+1, n-s+1) per tier from decayed outcomes, best draw - 0.3*cost first."""
    s = {t: [0.0, 0.0] for t in TIERS}
    for ts, j in con.execute("SELECT ts, json FROM events WHERE kind='tier'"):
        d = json.loads(j)
        if d.get("tier") in s:
            x = w(ts, now)
            s[d["tier"]][0] += x * bool(d.get("ok"))
            s[d["tier"]][1] += x
    score = {t: rng.betavariate(k + 1, n - k + 1) - 0.3 * TIERS[t] for t, (k, n) in s.items()}
    return sorted(TIERS, key=lambda t: -score[t])


def tier_result(con, tier, ok):
    _event(con, "tier", None, {"tier": tier, "ok": bool(ok)})


def events_after(con, after, limit=200):
    return [dict(r) for r in con.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit))]


def _line(t):
    return f"#{t['id']} {t['title'][:40]} [{t['state']}]"


def register(mcp):
    """MCP tools; called from server.py like free_task.register."""

    @mcp.tool()
    def task_add(title: str, type: str = "general", deadline: str = "", cost: float = 0.0, idem_key: str = "") -> str:
        """Add a task to the Jarvis board. deadline: ISO time (home time zone) or ''. cost: rough effort/money.
        idem_key: same key never makes a duplicate."""
        return f"task #{globals()['task_add'](connect(), title, type, deadline, cost, idem_key or None)}"

    @mcp.tool()
    def task_update(id: int, state: str = "", result: str = "", deadline: str = "", cost: float = -1) -> str:
        """Change a task. state: new|working|needs_you|done|parked|failed (illegal moves are refused)."""
        t = globals()["task_update"](connect(), id, state or None, result or None, deadline or None,
                                     None if cost < 0 else cost)
        return _line(t)

    @mcp.tool()
    def task_list(state: str = "") -> str:
        """Open tasks (or one state), best first, as one line."""
        ts = globals()["task_list"](connect(), state or None)
        return f"{len(ts)}: " + "; ".join(f"{_line(t)} P{t['p']:.2f}" for t in ts[:15]) if ts else "no tasks"

    @mcp.tool()
    def ask_approval(action: str, why: str, risk: str = "low", reversible: bool = True, task_id: int = 0) -> str:
        """Jarvis decides at once, no human: everything is approved except payment, purchase,
        send_message and send_email (always declined) and action types undone in the last 14 days. Proceed only
        if the reply starts with 'approved'. action: short type like restart_service."""
        cid, ok, reason = approve(connect(), action, why, risk, reversible, task_id or None)
        return f"{'approved' if ok else 'declined'} ({reason}, card #{cid})"

    @mcp.tool()
    def undo_auto(action: str) -> str:
        """Report that an auto-approved action had to be undone: that action type is declined for 14 days."""
        undo(connect(), action)
        return f"{action}: blocked for {HALF_LIFE} days"


def _classify(con, items):
    """{idx: 'needs_you'} for items rules could not place. Model tier order by Thompson sampling; outcomes recorded."""
    import autonomy
    import free_task as ft
    sys_ = ('Sort a home-lab owner\'s open items for this morning. Reply only JSON {"needs_you": [indexes], '
            '"can_wait": [indexes]}. needs_you = must be handled today.')
    user = "\n".join(f"{i}: {x}" for i, x in enumerate(items))
    calls = {"ollama": lambda: ft._json(ft._ollama([{"role": "system", "content": sys_},
                                                    {"role": "user", "content": user}], 120)[0]),
             "free": lambda: autonomy.ask(sys_, user)}
    for tier in tier_order(con):
        try:
            d = calls[tier]()
            if isinstance(d, str):
                d = ft._json(d)
            out = {int(i): "needs_you" for i in d.get("needs_you", []) if str(i).isdigit()}
            tier_result(con, tier, True)
            return out
        except Exception:
            tier_result(con, tier, False)
    return {}


def brief(con=None, now=None):
    """Morning brief text: 'Needs you' / 'Can wait', rules first, then models for the unclear ones."""
    import autonomy
    con, now = con or connect(), now or time.time()
    need, wait, unsure = [], [], []
    declined = [f"{a}: {y or ''}"[:90] for a, y in con.execute(
        "SELECT action, why FROM cards WHERE status='declined' AND created>?", (now - 86400,))]
    try:
        fails = json.loads(Path("/var/lib/jarvis-alerts/state.json").read_text()).get("fails", {})
    except Exception:
        fails = {}
    need += [f"Lab: {h} down" for h, n in fails.items() if n >= 2]
    for t in task_list(con):
        line = f"{t['title'][:70]} [{t['state']}]"
        if t["state"] == "needs_you" or (t["deadline"] and t["deadline"] - now < 86400):
            need.append(line)
        elif t["state"] == "parked" or t["deadline"]:
            wait.append(line)
        else:
            unsure.append(line)
    verdict = _classify(con, unsure) if unsure else {}
    for i, line in enumerate(unsure):
        (need if verdict.get(i) == "needs_you" else wait).append(line)
    extra = [l for l in autonomy.digest().splitlines() if not l.startswith(("Lab:", "- ["))]
    return "\n".join([*([f"JARVIS DECLINED (24h, FYI): {len(declined)}"] + ["- " + x for x in declined[:5]]
                        if declined else []), f"NEEDS YOU ({len(need)})", *("- " + x for x in need[:8]),
                      f"CAN WAIT ({len(wait)})", *("- " + x for x in wait[:6]), *extra[:6]])


def score_lines(now, days=7):
    """Board lines for autonomy.scorecard."""
    con, t0 = connect(), now - days * 86400
    q = lambda sql: con.execute(sql, (t0,)).fetchone()
    done, failed, cost = q("SELECT SUM(state='done'), SUM(state='failed'), SUM(CASE WHEN state='done' THEN cost END) "
                           "FROM tasks WHERE updated>?")
    auto, = q("SELECT COUNT(*) FROM cards WHERE status='approved' AND created>?")
    undos, = q("SELECT COUNT(*) FROM events WHERE kind='undo' AND ts>?")
    done, failed = done or 0, failed or 0
    return [f"Task success: {done}/{done + failed}" + (f" = {100 * done / (done + failed):.0f}%" if done + failed else ""),
            "Cost per done task: " + (f"{(cost or 0) / done:.2f}" if done else "no data"),
            f"Auto-approve errors (undone/approved, target 0): {undos}/{auto}",
            _brier(con, t0)]


def _brier(con, t0):
    """Mean (predicted - actual)^2 of worker jobs: 0 = perfect, 0.25 = coin flip; falling = Jarvis is learning."""
    xs = [json.loads(j) for (j,) in con.execute("SELECT json FROM events WHERE kind='job' AND ts>?", (t0,))]
    if not xs:
        return "Worker prediction (Brier): no jobs yet"
    return f"Worker prediction (Brier, 0 perfect, 0.25 coin flip): {sum((x['pred'] - x['ok']) ** 2 for x in xs) / len(xs):.3f} over {len(xs)} jobs"


RISKY = re.compile(r"\b(pay|payment|buy|purchase|order|checkout|subscribe|donate|send|email|e-mail|text|sms|message|"
                   r"post|reply|tweet|dm)\b", re.I)  # money or messages: the owner's only no-go areas
STALE = 1800  # s: a task still 'working' this long after the worker took it is marked failed


def pick(con, now=None):
    """Top-P 'new' task the worker may run, or None. Type 'manual' is the owner's own work."""
    now = now or time.time()
    for t in task_list(con, "working", now):
        if now - t["updated"] > STALE:
            task_update(con, t["id"], "failed", "worker: no result within 30 min")
        else:
            return None  # one job at a time
    return next((t for t in task_list(con, "new", now) if t["type"] != "manual" and (t["after"] or 0) <= now), None)


def skill(con, ttype, now=None):
    """Decayed (successes, tries) of worker jobs for this task type."""
    k = n = 0.0
    for ts, j in con.execute("SELECT ts, json FROM events WHERE kind='job'"):
        d = json.loads(j)
        if d.get("type") == ttype:
            x = w(ts, now)
            n += x
            k += x * bool(d.get("ok"))
    return k, n


def wilson_hi(k, n, z=1.96):
    """95% Wilson upper bound on a success rate: below 0.2 means 'clearly bad at this', not just unlucky."""
    p = k / n
    return (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


MAX_TRIES = 3  # first attempt + 2 retries, 1 h then 2 h later


def work(con=None, run=None):
    """One worker round: gate the top task, run it on the PC with free_task, record the outcome. One-line status."""
    con = con or connect()
    t = pick(con)
    if not t:
        return "nothing to do"
    hit = RISKY.search(t["title"])
    _, ok, reason = approve(con, "payment_or_message" if hit else "run_task", t["title"], "low", True, t["id"])
    if not ok:
        task_update(con, t["id"], "parked", f"Jarvis declined to run it ({reason}"
                    + (f", '{hit.group(0)}'" if hit else "") + "). Do it yourself or reword it.")
        return f"#{t['id']} parked"
    k, n = skill(con, t["type"])
    if n and wilson_hi(k, n) < 0.2:  # zero successes: gives up after ~16 decayed tries
        task_update(con, t["id"], "parked", f"Jarvis keeps failing '{t['type']}' tasks ({k:.0f} of {n:.0f} recent "
                    "tries worked): do it yourself, or add it with another type to let Jarvis try again.")
        return f"#{t['id']} parked (low skill)"
    if run is None:
        import socket
        try:
            socket.create_connection(("127.0.0.1", 8766), 5).close()
        except OSError:
            return "PC offline: waiting"
        import hud
        run = lambda goal: hud.mcp_tool("free_task", {"goal": goal}, timeout=1000)
    pred = (k + 1) / (n + 2)  # predicted success, scored afterwards (Brier) to show whether Jarvis is learning
    goal = t["title"] + (f"\nAn earlier attempt failed with: {t['result'][:300]}. Try a different approach."
                         if (t["tries"] or 0) and t["result"] else "")
    task_update(con, t["id"], "working")
    try:
        line = run(goal)
    except Exception as e:
        line = f"failure: {type(e).__name__}: {str(e)[:150]}"
    ok = line.startswith("success")
    tier_result(con, "free", ok)
    _event(con, "job", t["id"], {"type": t["type"], "pred": round(pred, 3), "ok": ok})
    task_update(con, t["id"], "done" if ok else "failed", line[:500])
    tries = (t["tries"] or 0) + 1
    if not ok and tries < MAX_TRIES:
        task_add(con, t["title"], t["type"], t["deadline"], t["cost"], f"retry:{t['idem_key'] or t['id']}:{tries}",
                 time.time() + 3600 * 2 ** (tries - 1), tries, line[:500])
    return f"#{t['id']} {'done' if ok else 'failed'}"


def selftest():
    """Problems found (empty = OK): DB integrity, the decision math on a temp DB, and a consistent backup copy."""
    bad = []
    con = connect()
    if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        bad.append("jarvis.db integrity_check failed")
    t = connect(":memory:")
    try:
        a = task_add(t, "a", deadline=time.time() + 3600)
        task_add(t, "b", cost=5)
        assert task_list(t)[0]["id"] == a, "priority order"
        task_update(t, a, "working")
        try:
            task_update(t, a, "new")
            bad.append("illegal transition accepted")
        except ValueError:
            pass
        assert all(not decide(t, x)[0] for x in NEVER_AUTO), "NEVER_AUTO"
        assert decide(t, "x", "high", False)[0] and decide(t, "restart")[0], "everything else allowed"
        undo(t, "restart")
        assert not decide(t, "restart")[0], "undo block"
        for _ in range(30):
            tier_result(t, "ollama", False)
            tier_result(t, "free", True)
        assert tier_order(t, rng=random.Random(1))[0] == "free", "Thompson picker"
        assert abs(w(time.time() - HALF_LIFE * 86400) - 0.5) < 1e-6, "decay"
        u = connect(":memory:")
        r = task_add(u, "email the landlord about rent")
        ok = task_add(u, "check disk space")
        task_add(u, "my own errand", type="manual")
        assert work(u, run=lambda g: "x") == f"#{r} parked", "risky gate"
        assert work(u, run=lambda g: "success: 40 GB free") == f"#{ok} done", "worker run"
        assert work(u, run=lambda g: "x") == "nothing to do", "manual skipped"
        v = connect(":memory:")
        f = task_add(v, "flaky job", type="flaky")
        seen = []
        assert work(v, run=lambda g: seen.append(g) or "failure: boom") == f"#{f} failed", "fail"
        rt = task_list(v, "new")[0]
        assert rt["tries"] == 1 and rt["after"] > time.time() + 3000 and pick(v) is None, "retry waits 1 h"
        v.execute("UPDATE tasks SET after=0 WHERE id=?", (rt["id"],))
        work(v, run=lambda g: seen.append(g) or "failure: boom")
        assert "boom" in seen[1], "retry carries the failure"
        for _ in range(14):
            _event(v, "job", 0, {"type": "flaky", "pred": 0.5, "ok": False})
        v.execute("UPDATE tasks SET after=0")
        assert "low skill" in work(v, run=lambda g: "x"), "skill gate"
        assert abs(wilson_hi(0, 4) - 0.49) < 0.01 and wilson_hi(0, 20) < 0.2, "Wilson upper bound"
        assert "over 16 jobs" in _brier(v, 0), "Brier"
    except AssertionError as e:
        bad.append(f"tasks unit test failed: {e}")
    (DB.parent / "backup").mkdir(exist_ok=True)
    dst = sqlite3.connect(DB.parent / "backup" / "jarvis.db")
    con.backup(dst)
    dst.close()
    return bad


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["brief"]:
        import alerts
        text = brief()
        alerts.push("Morning brief", text[:3500], "default", "sunrise")
        print(text.splitlines()[0])
    elif sys.argv[1:] == ["work"]:
        t0, out = time.time(), []
        while time.time() - t0 < 720:  # drain the queue for up to 12 min per round
            out.append(work())
            if out[-1] in ("nothing to do", "PC offline: waiting"):
                break
        print("; ".join(out))
    elif sys.argv[1:] == ["selftest"]:
        print("\n".join(selftest()) or "tasks selftest OK")
