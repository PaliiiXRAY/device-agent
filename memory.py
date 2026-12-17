"""Persistent memory for the assistant (SQLite): conversations, tasks,
reminders, notes, habits and a full activity log of everything it did."""

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta

import config

_tls = threading.local()
_lock = threading.RLock()
_init_lock = threading.Lock()
_initialized_schemas: set[tuple[str, str]] = set()


def get_thread_conn(schema_name: str = "memory", init_fn=None) -> sqlite3.Connection:
    """Return a thread-local SQLite connection to config.DB_PATH with WAL mode
    and busy_timeout enabled. Runs `init_fn(conn)` once per (db_path, schema_name)."""
    db_path = config.DB_PATH
    cached = getattr(_tls, "db", None)
    if cached is not None and cached[0] == db_path:
        conn = cached[1]
    else:
        if cached is not None:
            try:
                cached[1].close()
            except Exception:
                pass
        conn = sqlite3.connect(db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _tls.db = (db_path, conn)

    key = (db_path, schema_name)
    if init_fn is not None and key not in _initialized_schemas:
        with _init_lock:
            if key not in _initialized_schemas:
                init_fn(conn)
                conn.commit()
                _initialized_schemas.add(key)
    return conn


def _init_schema(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, channel TEXT, role TEXT, content TEXT);
        CREATE TABLE IF NOT EXISTS tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, title TEXT, status TEXT DEFAULT 'open',
            due TEXT, notes TEXT);
        CREATE TABLE IF NOT EXISTS reminders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, text TEXT, fire_at TEXT,
            repeat TEXT DEFAULT 'once',      -- once|daily|weekly|hourly
            done INTEGER DEFAULT 0, last_fired TEXT);
        CREATE TABLE IF NOT EXISTS notes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, title TEXT, content TEXT, tags TEXT);
        CREATE TABLE IF NOT EXISTS activity(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, kind TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS habits(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE, streak INTEGER DEFAULT 0,
            last_done TEXT, target TEXT);
        CREATE TABLE IF NOT EXISTS approvals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, tool TEXT, args TEXT, risk TEXT,
            channel TEXT, status TEXT DEFAULT 'pending',  -- pending|approved|denied|timeout
            resolved_ts TEXT,
            idempotency_key TEXT DEFAULT '',
            expires_ts TEXT DEFAULT '',
            executed INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS rules(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, name TEXT, when_expr TEXT, then_cmd TEXT,
            enabled INTEGER DEFAULT 1, last_fired TEXT, cooldown_s INTEGER DEFAULT 300);
        CREATE TABLE IF NOT EXISTS facts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, content TEXT, tags TEXT,
            embedding TEXT,                     -- JSON list of floats, nullable
            source TEXT DEFAULT 'user');
        CREATE TABLE IF NOT EXISTS preferences(
            key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started TEXT, ended TEXT, goal TEXT, summary TEXT);
        CREATE TABLE IF NOT EXISTS session_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER, ts TEXT, text TEXT);
        CREATE TABLE IF NOT EXISTS goals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, title TEXT, deadline TEXT,
            progress INTEGER DEFAULT 0,
            subgoals TEXT DEFAULT '[]',      -- JSON [{title, done}]
            status TEXT DEFAULT 'active',    -- active|done|paused
            notes TEXT);
        CREATE TABLE IF NOT EXISTS contacts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            aliases TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            email TEXT DEFAULT '',
            whatsapp_id TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            updated_ts TEXT);
        CREATE INDEX IF NOT EXISTS idx_contacts_phone ON contacts(phone);
        CREATE TABLE IF NOT EXISTS paired_devices(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT UNIQUE NOT NULL,
            device_name TEXT DEFAULT '',
            token_hash TEXT NOT NULL,
            created_ts TEXT,
            last_seen_ts TEXT,
            revoked INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_paired_devices_token ON paired_devices(token_hash);
        CREATE TABLE IF NOT EXISTS pairing_codes(
            code_hash TEXT PRIMARY KEY,
            device_name TEXT DEFAULT '',
            created_ts TEXT,
            expires_ts TEXT NOT NULL,
            used INTEGER DEFAULT 0,
            failed_attempts INTEGER DEFAULT 0);
    """)
    _migrate_approvals(conn)
    _migrate_pairing_codes(conn)


def _migrate_pairing_codes(conn: sqlite3.Connection):
    """Safely add failed_attempts column to pre-existing pairing_codes tables."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pairing_codes)").fetchall()}
    if "failed_attempts" not in cols:
        conn.execute("ALTER TABLE pairing_codes ADD COLUMN failed_attempts INTEGER DEFAULT 0")


def _migrate_approvals(conn: sqlite3.Connection):
    """Safely add S2b idempotency/expiry columns to pre-existing approvals tables."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(approvals)").fetchall()}
    if "idempotency_key" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN idempotency_key TEXT DEFAULT ''")
    if "expires_ts" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN expires_ts TEXT DEFAULT ''")
    if "executed" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN executed INTEGER DEFAULT 0")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_idem "
        "ON approvals(idempotency_key, executed)"
    )


def _db() -> sqlite3.Connection:
    return get_thread_conn("memory", _init_schema)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------- messages / conversation memory ----------
def log_message(channel: str, role: str, content: str):
    with _lock:
        _db().execute("INSERT INTO messages(ts,channel,role,content) VALUES(?,?,?,?)",
                      (_now(), channel, role, content[:8000]))
        _db().commit()


def recent_messages(channel: str = "all", limit: int = 20) -> list[dict]:
    q = "SELECT ts,channel,role,content FROM messages"
    args = []
    if channel != "all":
        q += " WHERE channel=?"
        args.append(channel)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with _lock:
        rows = _db().execute(q, args).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------- tasks ----------
def add_task(title: str, due: str = None, notes: str = None) -> int:
    with _lock:
        c = _db().execute("INSERT INTO tasks(ts,title,due,notes) VALUES(?,?,?,?)",
                          (_now(), title, due, notes))
        _db().commit()
        return c.lastrowid


def list_tasks(status: str = "open") -> list[dict]:
    q = "SELECT * FROM tasks" + (" WHERE status=?" if status != "all" else "") + " ORDER BY id DESC"
    with _lock:
        rows = _db().execute(q, (status,) if status != "all" else ()).fetchall()
    return [dict(r) for r in rows]


def complete_task(task_id: int):
    with _lock:
        _db().execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
        _db().commit()


# ---------- reminders ----------
def add_reminder(text: str, fire_at: str, repeat: str = "once") -> int:
    with _lock:
        c = _db().execute(
            "INSERT INTO reminders(ts,text,fire_at,repeat) VALUES(?,?,?,?)",
            (_now(), text, fire_at, repeat))
        _db().commit()
        return c.lastrowid


def due_reminders() -> list[dict]:
    now = _now()
    with _lock:
        rows = _db().execute(
            "SELECT * FROM reminders WHERE done=0 AND fire_at<=?", (now,)).fetchall()
    return [dict(r) for r in rows]


def mark_fired(reminder_id: int):
    with _lock:
        row = _db().execute("SELECT repeat, fire_at FROM reminders WHERE id=?",
                            (reminder_id,)).fetchone()
        if row and row["repeat"] in ("daily", "weekly", "hourly"):
            step = {"daily": 1, "weekly": 7, "hourly": 0}[row["repeat"]]
            base = datetime.fromisoformat(row["fire_at"])
            nxt = base + (timedelta(hours=1) if step == 0 else timedelta(days=step))
            _db().execute("UPDATE reminders SET fire_at=?, last_fired=? WHERE id=?",
                          (nxt.isoformat(timespec="seconds"), _now(), reminder_id))
        else:
            _db().execute("UPDATE reminders SET done=1, last_fired=? WHERE id=?",
                          (_now(), reminder_id))
        _db().commit()


def list_reminders(include_done=False) -> list[dict]:
    q = "SELECT * FROM reminders" + ("" if include_done else " WHERE done=0") + " ORDER BY fire_at"
    with _lock:
        rows = _db().execute(q).fetchall()
    return [dict(r) for r in rows]


# ---------- notes ----------
def add_note(title: str, content: str, tags: str = "") -> int:
    with _lock:
        c = _db().execute("INSERT INTO notes(ts,title,content,tags) VALUES(?,?,?,?)",
                          (_now(), title, content[:20000], tags))
        _db().commit()
        return c.lastrowid


def search_notes(query: str = "", limit: int = 10) -> list[dict]:
    with _lock:
        if query:
            rows = _db().execute(
                "SELECT * FROM notes WHERE title LIKE ? OR content LIKE ? OR tags LIKE ? "
                "ORDER BY id DESC LIMIT ?", (f"%{query}%",) * 3 + (limit,)).fetchall()
        else:
            rows = _db().execute("SELECT * FROM notes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------- activity log ----------
def log_activity(kind: str, detail: str):
    with _lock:
        _db().execute("INSERT INTO activity(ts,kind,detail) VALUES(?,?,?)",
                      (_now(), kind, detail[:4000]))
        _db().commit()


def recent_activity(limit: int = 50) -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def prune_activity(cutoff_iso: str) -> int:
    with _lock:
        c = _db().execute("DELETE FROM activity WHERE ts < ?", (cutoff_iso,))
        _db().commit()
        return c.rowcount


# ---------- habits ----------
def habit_done(name: str) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    with _lock:
        row = _db().execute("SELECT * FROM habits WHERE name=?", (name,)).fetchone()
        if row is None:
            _db().execute("INSERT INTO habits(name,streak,last_done) VALUES(?,?,?)",
                          (name, 1, today))
            _db().commit()
            return f"New habit '{name}' — day 1."
        if row["last_done"] == today:
            return f"'{name}' already done today (streak {row['streak']})."
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        streak = row["streak"] + 1 if row["last_done"] == yesterday else 1
        _db().execute("UPDATE habits SET streak=?, last_done=? WHERE name=?",
                      (streak, today, name))
        _db().commit()
        return f"'{name}' done — streak {streak} days."


def list_habits() -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM habits").fetchall()
    return [dict(r) for r in rows]


# ---------- approvals (permission system) ----------
def _expire_stale_approvals_locked(now_dt: datetime | None = None) -> int:
    """Mark pending approvals whose expires_ts has elapsed as status='timeout'."""
    now_dt = now_dt or datetime.now()
    rows = _db().execute(
        "SELECT id, expires_ts FROM approvals "
        "WHERE status='pending' AND expires_ts IS NOT NULL AND expires_ts != ''"
    ).fetchall()
    expired_ids = []
    for r in rows:
        try:
            exp = datetime.fromisoformat(r["expires_ts"])
        except ValueError:
            continue
        if exp.tzinfo is not None:
            exp = exp.replace(tzinfo=None)
        if exp <= now_dt:
            expired_ids.append(r["id"])
    if not expired_ids:
        return 0
    now_str = now_dt.isoformat(timespec="seconds")
    placeholders = ",".join("?" for _ in expired_ids)
    cur = _db().execute(
        f"UPDATE approvals SET status='timeout', resolved_ts=? "
        f"WHERE status='pending' AND id IN ({placeholders})",
        [now_str, *expired_ids],
    )
    _db().commit()
    return cur.rowcount


def add_approval(tool: str, args: dict, risk: str, channel: str,
                 idempotency_key: str = "", ttl_seconds: int | float = 120) -> int:
    now_dt = datetime.now()
    ts = now_dt.isoformat(timespec="seconds")
    ttl = float(120 if ttl_seconds is None else ttl_seconds)
    expires_ts = (now_dt + timedelta(seconds=ttl)).isoformat(timespec="microseconds")
    with _lock:
        _expire_stale_approvals_locked(now_dt)
        c = _db().execute(
            "INSERT INTO approvals(ts,tool,args,risk,channel,idempotency_key,expires_ts,executed) "
            "VALUES(?,?,?,?,?,?,?,0)",
            (ts, tool, json.dumps(args), risk, channel, idempotency_key or "", expires_ts))
        _db().commit()
        return c.lastrowid


def pending_approvals() -> list[dict]:
    with _lock:
        _expire_stale_approvals_locked()
        rows = _db().execute(
            "SELECT * FROM approvals WHERE status='pending' ORDER BY id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["args"] = json.loads(d["args"]) if isinstance(d["args"], str) else (d["args"] or {})
        out.append(d)
    return out


def resolve_approval(approval_id: int, status: str) -> bool:
    if status not in ("approved", "denied", "timeout"):
        return False
    with _lock:
        _expire_stale_approvals_locked()
        cur = _db().execute(
            "UPDATE approvals SET status=?, resolved_ts=? WHERE id=? AND status='pending'",
            (status, _now(), approval_id))
        _db().commit()
        return cur.rowcount > 0


def get_approval(approval_id: int) -> dict | None:
    with _lock:
        _expire_stale_approvals_locked()
        row = _db().execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["args"] = json.loads(d["args"]) if isinstance(d["args"], str) else (d["args"] or {})
    return d


def claim_approval_execution(approval_id: int) -> bool:
    """Atomically claim an approved request for execution so it executes at most once."""
    with _lock:
        cur = _db().execute(
            "UPDATE approvals SET executed=1 WHERE id=? AND status='approved' AND executed=0",
            (approval_id,))
        _db().commit()
        return cur.rowcount == 1


def was_executed_recently(idempotency_key: str, hours: int = 24) -> bool:
    """Return True if an identical idempotency_key was executed within `hours` hours."""
    if not idempotency_key:
        return False
    cutoff = datetime.now() - timedelta(hours=hours)
    with _lock:
        rows = _db().execute(
            "SELECT ts, resolved_ts FROM approvals "
            "WHERE idempotency_key=? AND executed=1 AND status='approved' "
            "ORDER BY id DESC LIMIT 20",
            (idempotency_key,),
        ).fetchall()
    for r in rows:
        raw_ts = (r["resolved_ts"] or r["ts"] or "").strip()
        if not raw_ts:
            continue
        try:
            dt = datetime.fromisoformat(raw_ts)
        except ValueError:
            continue
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        if dt > cutoff:
            return True
    return False


# ---------- event rules ----------
def add_rule(name: str, when_expr: str, then_cmd: str, cooldown_s: int = 300) -> int:
    with _lock:
        c = _db().execute(
            "INSERT INTO rules(ts,name,when_expr,then_cmd,cooldown_s) VALUES(?,?,?,?,?)",
            (_now(), name, when_expr, then_cmd, cooldown_s))
        _db().commit()
        return c.lastrowid


def list_rules(enabled_only: bool = True) -> list[dict]:
    q = "SELECT * FROM rules" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY id"
    with _lock:
        rows = _db().execute(q).fetchall()
    return [dict(r) for r in rows]


def set_rule_enabled(rule_id: int, enabled: bool):
    with _lock:
        _db().execute("UPDATE rules SET enabled=? WHERE id=?",
                      (1 if enabled else 0, rule_id))
        _db().commit()


def mark_rule_fired(rule_id: int, cooldown_s: int):
    with _lock:
        _db().execute("UPDATE rules SET last_fired=? WHERE id=?", (_now(), rule_id))
        _db().commit()


def rule_on_cooldown(rule: dict) -> bool:
    if not rule.get("last_fired"):
        return False
    last = datetime.fromisoformat(rule["last_fired"])
    return (datetime.now() - last).total_seconds() < rule.get("cooldown_s", 300)


# ---------- semantic facts (vector memory) ----------
def add_fact(content: str, tags: str = "", embedding: list | None = None,
             source: str = "user") -> int:
    with _lock:
        c = _db().execute(
            "INSERT INTO facts(ts,content,tags,embedding,source) VALUES(?,?,?,?,?)",
            (_now(), content[:4000], tags,
             json.dumps(embedding) if embedding else None, source))
        _db().commit()
        return c.lastrowid


def all_facts() -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM facts ORDER BY id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["embedding"] = json.loads(d["embedding"]) if d["embedding"] else None
        out.append(d)
    return out


def set_fact_embedding(fact_id: int, embedding: list):
    with _lock:
        _db().execute("UPDATE facts SET embedding=? WHERE id=?",
                      (json.dumps(embedding), fact_id))
        _db().commit()


# ---------- preferences / modes ----------
def set_pref(key: str, value: str):
    with _lock:
        _db().execute(
            "INSERT INTO preferences(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        _db().commit()


def get_pref(key: str, default: str = None) -> str | None:
    with _lock:
        row = _db().execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


# ---------- working sessions ----------
def start_session(goal: str = "") -> int:
    # close any dangling session first
    with _lock:
        _db().execute("UPDATE sessions SET ended=? WHERE ended IS NULL", (_now(),))
        c = _db().execute("INSERT INTO sessions(started,goal) VALUES(?,?)",
                          (_now(), goal))
        _db().commit()
        return c.lastrowid


def log_session_event(session_id: int, text: str):
    with _lock:
        _db().execute("INSERT INTO session_events(session_id,ts,text) VALUES(?,?,?)",
                      (session_id, _now(), text[:2000]))
        _db().commit()


def end_session(summary: str = "") -> int:
    with _lock:
        row = _db().execute(
            "SELECT id FROM sessions WHERE ended IS NULL ORDER BY id DESC").fetchone()
        if row is None:
            return -1
        _db().execute("UPDATE sessions SET ended=?, summary=? WHERE id=?",
                      (_now(), summary[:4000], row["id"]))
        _db().commit()
        return row["id"]


def current_session() -> dict | None:
    with _lock:
        row = _db().execute(
            "SELECT * FROM sessions WHERE ended IS NULL ORDER BY id DESC").fetchone()
        if row is None:
            return None
        d = dict(row)
        d["events"] = [dict(r) for r in _db().execute(
            "SELECT ts,text FROM session_events WHERE session_id=? ORDER BY id",
            (d["id"],)).fetchall()]
        return d


def last_finished_session() -> dict | None:
    with _lock:
        row = _db().execute(
            "SELECT * FROM sessions WHERE ended IS NOT NULL ORDER BY id DESC").fetchone()
        if row is None:
            return None
        d = dict(row)
        d["events"] = [dict(r) for r in _db().execute(
            "SELECT ts,text FROM session_events WHERE session_id=? ORDER BY id",
            (d["id"],)).fetchall()]
        return d


# ---------- long-running goals ----------
def add_goal(title: str, deadline: str = "", subgoals: list[str] | None = None) -> int:
    with _lock:
        c = _db().execute(
            "INSERT INTO goals(ts,title,deadline,subgoals) VALUES(?,?,?,?)",
            (_now(), title, deadline,
             json.dumps([{"title": s, "done": False} for s in (subgoals or [])])))
        _db().commit()
        return c.lastrowid


def list_goals(status: str = "active") -> list[dict]:
    q = "SELECT * FROM goals" + (" WHERE status=?" if status != "all" else "") + " ORDER BY id DESC"
    with _lock:
        rows = _db().execute(q, (status,) if status != "all" else ()).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["subgoals"] = json.loads(d["subgoals"])
        out.append(d)
    return out


def update_goal(goal_id: int, progress: int = None, status: str = None,
                subgoal_done: str = None, notes: str = None) -> str:
    with _lock:
        row = _db().execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
        if row is None:
            return f"Goal #{goal_id} not found."
        subs = json.loads(row["subgoals"])
        if subgoal_done:
            hit = False
            for s in subs:
                if not s["done"] and subgoal_done.lower() in s["title"].lower():
                    s["done"] = True
                    hit = True
                    break
            if not hit:
                subs.append({"title": subgoal_done, "done": True})
            done_n = sum(1 for s in subs if s["done"])
            progress = round(100 * done_n / len(subs)) if subs else progress
        _db().execute(
            "UPDATE goals SET progress=COALESCE(?,progress), status=COALESCE(?,status), "
            "subgoals=?, notes=COALESCE(?,notes) WHERE id=?",
            (progress, status, json.dumps(subs), notes, goal_id))
        _db().commit()
        return f"Goal #{goal_id} updated (progress {progress or row['progress']}%)."


# ---------- contacts ----------
def upsert_contact(name: str, aliases: str = "", phone: str = "",
                   email: str = "", whatsapp_id: str = "", notes: str = "") -> int:
    """Insert or update a contact matched by name (case-insensitive) or non-empty phone."""
    clean_name = (name or "").strip()
    clean_aliases = (aliases or "").strip()
    clean_phone = (phone or "").strip()
    clean_email = (email or "").strip()
    clean_wa = (whatsapp_id or "").strip()
    clean_notes = (notes or "").strip()
    now = _now()
    with _lock:
        row = None
        if clean_name:
            row = _db().execute(
                "SELECT * FROM contacts WHERE LOWER(name)=LOWER(?)",
                (clean_name,),
            ).fetchone()
        if row is None and clean_phone:
            row = _db().execute(
                "SELECT * FROM contacts WHERE phone=?",
                (clean_phone,),
            ).fetchone()
        if row is not None:
            _db().execute(
                "UPDATE contacts SET name=?, aliases=?, phone=?, email=?, "
                "whatsapp_id=?, notes=?, updated_ts=? WHERE id=?",
                (
                    clean_name or row["name"],
                    clean_aliases or row["aliases"],
                    clean_phone or row["phone"],
                    clean_email or row["email"],
                    clean_wa or row["whatsapp_id"],
                    clean_notes or row["notes"],
                    now,
                    row["id"],
                ),
            )
            _db().commit()
            return row["id"]
        c = _db().execute(
            "INSERT INTO contacts(name,aliases,phone,email,whatsapp_id,notes,updated_ts) "
            "VALUES(?,?,?,?,?,?,?)",
            (clean_name, clean_aliases, clean_phone, clean_email, clean_wa, clean_notes, now),
        )
        _db().commit()
        return c.lastrowid


def search_contacts(query: str = "", limit: int = 20) -> list[dict]:
    """Search contacts by name, aliases, phone, email, whatsapp_id, or notes."""
    q = (query or "").strip()
    with _lock:
        if not q:
            rows = _db().execute(
                "SELECT * FROM contacts ORDER BY LOWER(name) ASC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        like = f"%{q}%"
        digits = "".join(ch for ch in q if ch.isdigit())
        if len(digits) >= 4:
            rows = _db().execute(
                "SELECT * FROM contacts WHERE name LIKE ? OR aliases LIKE ? OR "
                "phone LIKE ? OR phone LIKE ? OR email LIKE ? OR whatsapp_id LIKE ? OR notes LIKE ? "
                "ORDER BY LOWER(name) ASC, id ASC LIMIT ?",
                (like, like, like, f"%{digits}%", like, like, like, limit),
            ).fetchall()
        else:
            rows = _db().execute(
                "SELECT * FROM contacts WHERE name LIKE ? OR aliases LIKE ? OR "
                "phone LIKE ? OR email LIKE ? OR whatsapp_id LIKE ? OR notes LIKE ? "
                "ORDER BY LOWER(name) ASC, id ASC LIMIT ?",
                (like, like, like, like, like, like, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def list_contacts(limit: int = 100) -> list[dict]:
    """List contacts ordered by name."""
    with _lock:
        rows = _db().execute(
            "SELECT * FROM contacts ORDER BY LOWER(name) ASC, id ASC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------- mobile pairing & paired devices ----------
def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_pairing_code(code: str, device_name: str = "", ttl_seconds: float = 300.0) -> dict:
    """Persist a SHA-256 hashed one-time pairing code with expiry."""
    now_dt = datetime.now()
    created_ts = now_dt.isoformat(timespec="seconds")
    expires_ts = (now_dt + timedelta(seconds=float(ttl_seconds))).isoformat(timespec="microseconds")
    code_hash = _hash_token(str(code).strip())
    clean_name = (device_name or "").strip()[:120]
    with _lock:
        _db().execute(
            "DELETE FROM pairing_codes WHERE used=1 OR expires_ts <= ?",
            (now_dt.isoformat(timespec="microseconds"),),
        )
        _db().execute(
            "INSERT OR REPLACE INTO pairing_codes(code_hash, device_name, created_ts, expires_ts, used, failed_attempts) "
            "VALUES(?,?,?,?,0,0)",
            (code_hash, clean_name, created_ts, expires_ts),
        )
        _db().commit()
    return {"created_ts": created_ts, "expires_ts": expires_ts, "ttl_seconds": int(ttl_seconds)}


def consume_pairing_code(code: str) -> dict | None:
    """Atomically verify and consume a non-expired one-time pairing code."""
    clean = (code or "").strip()
    if not clean:
        return None
    code_hash = _hash_token(clean)
    now_dt = datetime.now()
    with _lock:
        row = _db().execute(
            "SELECT code_hash, device_name, created_ts, expires_ts, used "
            "FROM pairing_codes WHERE code_hash=? AND used=0",
            (code_hash,),
        ).fetchone()
        if row is None:
            return None
        try:
            exp_dt = datetime.fromisoformat(row["expires_ts"])
        except ValueError:
            return None
        if exp_dt.tzinfo is not None:
            exp_dt = exp_dt.replace(tzinfo=None)
        if exp_dt <= now_dt:
            _db().execute("UPDATE pairing_codes SET used=1 WHERE code_hash=?", (code_hash,))
            _db().commit()
            return None
        cur = _db().execute(
            "UPDATE pairing_codes SET used=1 WHERE code_hash=? AND used=0",
            (code_hash,),
        )
        _db().commit()
        if cur.rowcount != 1:
            return None
        return dict(row)


def record_pairing_code_failure(max_attempts: int = 5) -> int:
    """Increment failed_attempts on active pairing codes and invalidate any reaching max_attempts."""
    now_iso = datetime.now().isoformat(timespec="microseconds")
    with _lock:
        _db().execute(
            "UPDATE pairing_codes SET failed_attempts = COALESCE(failed_attempts, 0) + 1 "
            "WHERE used=0 AND expires_ts > ?",
            (now_iso,),
        )
        cur = _db().execute(
            "UPDATE pairing_codes SET used=1 "
            "WHERE used=0 AND COALESCE(failed_attempts, 0) >= ?",
            (int(max_attempts),),
        )
        _db().commit()
        return cur.rowcount


def register_paired_device(device_id: str, raw_token: str, device_name: str = "") -> dict:
    """Store or update a paired mobile device with a SHA-256 hashed session token."""
    clean_id = (device_id or "").strip()[:128]
    clean_name = (device_name or "").strip()[:120]
    if not clean_id or not raw_token:
        raise ValueError("device_id and raw_token are required")
    token_hash = _hash_token(raw_token)
    now = _now()
    with _lock:
        _db().execute(
            "INSERT INTO paired_devices(device_id, device_name, token_hash, created_ts, last_seen_ts, revoked) "
            "VALUES(?,?,?,?,?,0) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "device_name=excluded.device_name, token_hash=excluded.token_hash, "
            "last_seen_ts=excluded.last_seen_ts, revoked=0",
            (clean_id, clean_name, token_hash, now, now),
        )
        _db().commit()
    return {"device_id": clean_id, "device_name": clean_name, "created_ts": now}


def verify_paired_device(raw_token: str, device_id: str | None = None) -> dict | None:
    """Validate a paired device token (SHA-256 lookup) and update last_seen_ts."""
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token)
    now = _now()
    with _lock:
        if device_id:
            row = _db().execute(
                "SELECT id, device_id, device_name, created_ts, last_seen_ts, revoked "
                "FROM paired_devices WHERE token_hash=? AND device_id=? AND revoked=0",
                (token_hash, device_id),
            ).fetchone()
        else:
            row = _db().execute(
                "SELECT id, device_id, device_name, created_ts, last_seen_ts, revoked "
                "FROM paired_devices WHERE token_hash=? AND revoked=0",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        _db().execute(
            "UPDATE paired_devices SET last_seen_ts=? WHERE id=?",
            (now, row["id"]),
        )
        _db().commit()
        d = dict(row)
        d["last_seen_ts"] = now
        return d


def rotate_device_token(device_id: str, new_raw_token: str) -> bool:
    """Rotate the stored SHA-256 token hash for an active paired device."""
    if not device_id or not new_raw_token:
        return False
    token_hash = _hash_token(new_raw_token)
    with _lock:
        cur = _db().execute(
            "UPDATE paired_devices SET token_hash=?, last_seen_ts=? "
            "WHERE device_id=? AND revoked=0",
            (token_hash, _now(), device_id),
        )
        _db().commit()
        return cur.rowcount == 1


def revoke_paired_device(device_id: str) -> bool:
    """Mark a paired device as revoked so its token can no longer connect."""
    with _lock:
        cur = _db().execute(
            "UPDATE paired_devices SET revoked=1 WHERE device_id=?",
            (device_id,),
        )
        _db().commit()
        return cur.rowcount > 0


def list_paired_devices(include_revoked: bool = False) -> list[dict]:
    """Return paired device metadata (never exposes token hashes)."""
    q = (
        "SELECT id, device_id, device_name, created_ts, last_seen_ts, revoked "
        "FROM paired_devices"
        + ("" if include_revoked else " WHERE revoked=0")
        + " ORDER BY id DESC"
    )
    with _lock:
        rows = _db().execute(q).fetchall()
    return [dict(r) for r in rows]


# ---------- daily briefing ----------
def daily_briefing() -> str:
    open_tasks = list_tasks("open")
    due = list_reminders()
    habits = list_habits()
    lines = [f"Briefing for {datetime.now().strftime('%A %d %B, %H:%M')}:"]
    lines.append(f"- {len(open_tasks)} open task(s):"
                 + (", ".join(t["title"] for t in open_tasks[:5]) if open_tasks else " none"))
    lines.append(f"- {len(due)} active reminder(s)"
                 + (": " + "; ".join(r["text"] for r in due[:5]) if due else ""))
    if habits:
        lines.append("- Habits: " + ", ".join(
            f"{h['name']} (streak {h['streak']}, last {h['last_done']})" for h in habits))
    try:
        import dsa
        lines.extend("- " + ln for ln in dsa.briefing_lines())
    except Exception:
        pass
    return "\n".join(lines)


if __name__ == "__main__":
    print(daily_briefing())
    print(json.dumps(recent_activity(5), indent=2))
