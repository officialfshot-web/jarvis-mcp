"""Task board + approval cards (Duet-style) in SQLite. Every write to tasks/cards appends an event in the same
transaction; the HUD streams events from /feed. Pure Python, no AI calls."""
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DB = Path("/home/jarvis/work/data/jarvis.db")
TZ = ZoneInfo("UTC")
NEXT = {"new": {"working", "parked"}, "working": {"needs_you", "done", "parked", "failed"},
        "needs_you": {"working", "done", "parked", "failed"}, "parked": {"working"}, "done": set(), "failed": set()}
CARD_DONE = {"approved", "declined", "expired"}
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
    return con


def _event(con, kind, ref_id, data):
    con.execute("INSERT INTO events(kind, ref_id, ts, json) VALUES(?,?,?,?)",
                (kind, ref_id, time.time(), json.dumps(data, default=str)))


def _row(con, table, rid):
    r = con.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
    return dict(r) if r else None


def _when(s):
    """Deadline as epoch seconds from '' / epoch / ISO text (naive = UTC)."""
    if s in (None, ""):
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        d = datetime.fromisoformat(str(s))
        return (d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp()


def task_add(con, title, type="general", deadline=None, cost=0.0, idem_key=None):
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
        tid = con.execute("INSERT INTO tasks(title,type,state,created,updated,deadline,cost,idem_key) "
                          "VALUES(?,?,'new',?,?,?,?,?)",
                          (title.strip(), type or "general", now, now, _when(deadline), float(cost or 0),
                           idem_key or None)).lastrowid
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


def task_list(con, state=None):
    q, a = ("SELECT * FROM tasks WHERE state=?", (state,)) if state else \
        ("SELECT * FROM tasks WHERE state NOT IN ('done','failed')", ())
    return [dict(r) for r in con.execute(q + " ORDER BY id", a)]


def card_new(con, action, why="", risk="low", reversible=True, timeout_s=600, task_id=None, status="pending"):
    now = time.time()
    con.execute("BEGIN IMMEDIATE")
    try:
        cid = con.execute("INSERT INTO cards(task_id,action,why,risk,reversible,status,created,answered,expires) "
                          "VALUES(?,?,?,?,?,?,?,?,?)",
                          (task_id, action, why, risk, int(bool(reversible)), status, now,
                           None if status == "pending" else now, now + timeout_s)).lastrowid
        _event(con, "card", cid, _row(con, "cards", cid))
        con.execute("COMMIT")
        return cid
    except Exception:
        con.execute("ROLLBACK")
        raise


def card_answer(con, cid, status):
    """Approve/decline a pending card. Idempotent: an answered card is returned unchanged."""
    if status not in CARD_DONE:
        raise ValueError(f"bad status {status}")
    con.execute("BEGIN IMMEDIATE")
    try:
        c = _row(con, "cards", cid)
        if not c:
            raise ValueError(f"no card {cid}")
        if c["status"] == "pending":
            if status != "expired" and time.time() > c["expires"]:
                status = "expired"  # too late: counts as declined
            c.update(status=status, answered=time.time())
            con.execute("UPDATE cards SET status=?, answered=? WHERE id=?", (status, c["answered"], cid))
            _event(con, "card", cid, c)
        con.execute("COMMIT")
        return c
    except Exception:
        con.execute("ROLLBACK")
        raise


def expire_due(con):
    for (cid,) in con.execute("SELECT id FROM cards WHERE status='pending' AND expires<?", (time.time(),)).fetchall():
        card_answer(con, cid, "expired")


def cards_pending(con):
    expire_due(con)
    return [dict(r) for r in con.execute("SELECT * FROM cards WHERE status='pending' ORDER BY id")]


def events_after(con, after, limit=200):
    return [dict(r) for r in con.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit))]


def push_card(c):
    """Phone push with Approve/Decline buttons; they open the HUD (behind its login), which confirms with a POST."""
    import alerts
    u = f"{alerts.HUD}/cards/{c['id']}"
    try:
        alerts.push(f"Approve? {c['action']}", f"{c['why'] or ''} (risk {c['risk']}, "
                    f"{'reversible' if c['reversible'] else 'NOT reversible'})"[:300], "high", "question",
                    f"view, Approve, {u}/approve; view, Decline, {u}/decline")
    except Exception as e:  # the card still waits in the HUD
        with connect() as con:
            _event(con, "push_failed", c["id"], {"error": str(e)[:200]})


def _line(t):
    return f"#{t['id']} {t['title'][:40]} [{t['state']}]"


def register(mcp):
    """MCP tools; called from server.py like free_task.register."""
    import asyncio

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
        return f"{len(ts)}: " + "; ".join(map(_line, ts[:15])) if ts else "no tasks"

    @mcp.tool()
    async def ask_approval(action: str, why: str, risk: str = "low", reversible: bool = True,
                           timeout_s: int = 0, task_id: int = 0) -> str:
        """Ask the user to approve an action (card in the HUD + phone push). Blocks until approved, declined
        or expired (expired = declined). action: short type like restart_service or send_message.
        risk: low|medium|high. timeout_s 0 = learned default."""
        con = connect()
        cid = card_new(con, action, why, risk, reversible, timeout_s or 600, task_id or None)
        push_card(_row(con, "cards", cid))
        while True:
            c = _row(con, "cards", cid)
            if c["status"] == "pending" and time.time() > c["expires"]:
                c = card_answer(con, cid, "expired")
            if c["status"] != "pending":
                return f"card #{cid} {c['status']}"
            await asyncio.sleep(2)


def _classify(items):
    """{idx: 'needs_you'|'can_wait'} for items rules could not place: local Ollama first, free models second."""
    import autonomy
    import free_task as ft
    sys_ = ('Sort a home-lab owner\'s open items for this morning. Reply only JSON {"needs_you": [indexes], '
            '"can_wait": [indexes]}. needs_you = must be handled today.')
    user = "\n".join(f"{i}: {x}" for i, x in enumerate(items))
    for call in (lambda: ft._ollama([{"role": "system", "content": sys_}, {"role": "user", "content": user}], 120)[0],
                 lambda: autonomy.ask(sys_, user)):
        try:
            r = call()
            d = r if isinstance(r, dict) else ft._json(r if isinstance(r, str) else r[0])
            return {int(i): "needs_you" for i in d.get("needs_you", []) if str(i).isdigit()}
        except Exception:
            continue
    return {}


def brief(con=None, now=None):
    """Morning brief text: 'Needs you' / 'Can wait', rules first, then models for the unclear ones."""
    import autonomy
    con, now = con or connect(), now or time.time()
    need, wait, unsure = [], [], []
    for c in cards_pending(con):
        need.append(f"Card: {c['action']} - {c['why'] or ''}"[:100])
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
    verdict = _classify(unsure) if unsure else {}
    for i, line in enumerate(unsure):
        (need if verdict.get(i) == "needs_you" else wait).append(line)
    extra = [l for l in autonomy.digest().splitlines() if not l.startswith(("Lab:", "- ["))]
    return "\n".join([f"NEEDS YOU ({len(need)})", *("- " + x for x in need[:8]),
                      f"CAN WAIT ({len(wait)})", *("- " + x for x in wait[:6]), *extra[:6]])


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["brief"]:
        import alerts
        text = brief()
        alerts.push("Morning brief", text[:3500], "default", "sunrise")
        print(text.splitlines()[0])
