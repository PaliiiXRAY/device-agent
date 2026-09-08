"""DSA Learning OS module: concept roadmap, problem attempts, mistake database,
skill profile and SM-2 style spaced repetition. Own SQLite tables, same DB.

Learning loop this supports:
  solve -> log attempt (self grade + time + hints) -> skill profile updates ->
  mistakes extracted -> spaced-repetition review scheduled -> JARVIS nags you.

Design notes:
  - mastery per concept = recency-weighted mean of attempt scores, scaled by
    how many distinct problems were solved (1 lucky solve != mastery).
  - a failed attempt still feeds the profile (low score) and the mistake DB.
  - reviews are per-problem: pass -> interval *= ease; fail -> reset to 1 day
    and the mistake counter goes up.
"""

import json
import sqlite3
import threading
from datetime import datetime, timedelta

import config
import memory

_conn = None
_lock = threading.Lock()

ROADMAP: list[dict] = [
    {"concept": "Arrays",          "sub": ["Traversal", "Two Pointer", "Sliding Window", "Prefix Sum", "Binary Search"]},
    {"concept": "Hashing",         "sub": ["Hash Map", "Hash Set", "Counting"]},
    {"concept": "Linked List",     "sub": ["Reversal", "Fast/Slow Pointers", "Doubly"]},
    {"concept": "Stacks & Queues", "sub": ["Monotonic Stack", "Queue Design", "Deque"]},
    {"concept": "Binary Search",   "sub": ["On Answer", "Boundaries", "Rotated Arrays"]},
    {"concept": "Recursion",       "sub": ["Backtracking", "Subsets", "Permutations"]},
    {"concept": "Trees",           "sub": ["Traversals", "BST", "LCA"]},
    {"concept": "Heaps",           "sub": ["Top-K", "Two Heaps", "Merge K"]},
    {"concept": "Graphs",          "sub": ["BFS/DFS", "Topological Sort", "Union-Find", "Shortest Path"]},
    {"concept": "Greedy",          "sub": ["Intervals", "Sorting Greedy"]},
    {"concept": "DP",              "sub": ["1D", "2D Grid", "Knapsack", "LIS/LCS", "State Machine"]},
    {"concept": "Tries",           "sub": ["Prefix Tree", "Word Search"]},
]

CONCEPTS = [c["concept"] for c in ROADMAP]

# Concept dependency graph: you should not attack a concept before its
# prerequisites are solid. (DP genuinely needs recursion + arrays; graphs
# need trees which need recursion, etc.)
PREREQS: dict[str, list[str]] = {
    "Hashing": ["Arrays"],
    "Linked List": ["Arrays"],
    "Stacks & Queues": ["Arrays"],
    "Binary Search": ["Arrays"],
    "Recursion": ["Arrays", "Hashing"],
    "Trees": ["Recursion", "Linked List"],
    "Heaps": ["Trees", "Arrays"],
    "Graphs": ["Trees", "Recursion", "Hashing"],
    "Greedy": ["Arrays", "Heaps"],
    "DP": ["Recursion", "Arrays"],
    "Tries": ["Trees", "Hashing"],
}

READY_THRESHOLD = 50  # prereq mastery needed before a concept is "unlocked"


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS dsa_problems(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, title TEXT NOT NULL, url TEXT,
            concept TEXT NOT NULL, difficulty TEXT DEFAULT 'medium',
            notes TEXT);
        CREATE TABLE IF NOT EXISTS dsa_attempts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, problem_id INTEGER NOT NULL,
            passed INTEGER DEFAULT 0, score INTEGER DEFAULT 0,   -- 0-100 quality
            time_min REAL, hints_used INTEGER DEFAULT 0,
            explanation_score INTEGER,                          -- 0-100 or NULL if no viva
            detail TEXT);
        CREATE TABLE IF NOT EXISTS dsa_mistakes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, concept TEXT, description TEXT,
            root_cause TEXT, status TEXT DEFAULT 'open',        -- open|recurring|fixed
            times_seen INTEGER DEFAULT 1, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS dsa_reviews(
            problem_id INTEGER PRIMARY KEY,
            ease REAL DEFAULT 2.5, interval_days REAL DEFAULT 1,
            next_review TEXT, last_review TEXT, reps INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS dsa_quizzes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, problem_title TEXT, concept TEXT,
            guessed TEXT, correct TEXT, was_correct INTEGER);
        CREATE TABLE IF NOT EXISTS dsa_goal(
            key TEXT PRIMARY KEY, value TEXT);
        """)
        # light migrations for columns added after first release
        cols = {r[1] for r in _conn.execute("PRAGMA table_info(dsa_attempts)")}
        if "mode" not in cols:
            _conn.execute("ALTER TABLE dsa_attempts ADD COLUMN mode TEXT DEFAULT 'assisted'")
        if "pattern_score" not in cols:
            _conn.execute("ALTER TABLE dsa_attempts ADD COLUMN pattern_score INTEGER")
        _conn.commit()
    return _conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------- problems ----------
def add_problem(title: str, concept: str, difficulty: str = "medium",
                url: str = "", notes: str = "") -> int:
    concept = _match_concept(concept)
    with _lock:
        c = _db().execute(
            "INSERT INTO dsa_problems(ts,title,url,concept,difficulty,notes) "
            "VALUES(?,?,?,?,?,?)",
            (_now(), title, url, concept, difficulty, notes[:4000]))
        _db().commit()
        return c.lastrowid


def find_or_add_problem(title: str, concept: str, difficulty: str = "medium",
                        url: str = "") -> int:
    row = _db().execute(
        "SELECT id FROM dsa_problems WHERE title=? COLLATE NOCASE",
        (title,)).fetchone()
    if row:
        return row["id"]
    return add_problem(title, concept, difficulty, url)


def get_problem(problem_id: int) -> dict | None:
    row = _db().execute("SELECT * FROM dsa_problems WHERE id=?",
                        (problem_id,)).fetchone()
    return dict(row) if row else None


def list_problems(concept: str = "", limit: int = 50) -> list[dict]:
    q, args = "SELECT * FROM dsa_problems", []
    if concept:
        q += " WHERE concept=?"
        args.append(_match_concept(concept))
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in _db().execute(q, args).fetchall()]


def _match_concept(name: str) -> str:
    n = name.strip().lower()
    for c in CONCEPTS:
        if n in (c.lower(), c.lower().replace(" & ", " ")):
            return c
    for c in CONCEPTS:
        if n and (n in c.lower() or c.lower() in n):
            return c
    return "Arrays"  # safe default


# ---------- attempts ----------
# ---------- readiness (concept graph) ----------
def readiness(concept: str) -> dict:
    """Is the user ready for this concept given its prerequisites?"""
    concept = _match_concept(concept)
    prof = skill_profile()["concepts"]
    missing = []
    for pre in PREREQS.get(concept, []):
        if prof.get(pre, 0) < READY_THRESHOLD:
            missing.append(f"{pre} ({prof.get(pre, 0)}/100)")
    return {"concept": concept, "ready": not missing,
            "weak_prereqs": missing,
            "verdict": (f"Ready for {concept}."
                        if not missing else
                        f"Not ready for {concept} — strengthen: {', '.join(missing)}.")}


def log_attempt(title: str, concept: str, passed: bool, score: int,
                difficulty: str = "medium", time_min: float = None,
                hints_used: int = 0, explanation_score: int = None,
                mistake: str = "", detail: str = "",
                mode: str = "assisted", pattern_score: int = None) -> str:
    """One-stop logging used by the LLM tool. Score 0-100 quality.
    mode: 'assisted' (scaffold/hints allowed) or 'cold' (no help at all)."""
    pid = find_or_add_problem(title, concept, difficulty)
    score = max(0, min(100, int(score)))
    mode = mode if mode in ("assisted", "cold") else "assisted"
    with _lock:
        _db().execute(
            "INSERT INTO dsa_attempts(ts,problem_id,passed,score,time_min,"
            "hints_used,explanation_score,detail,mode,pattern_score) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (_now(), pid, 1 if passed else 0, score, time_min, hints_used,
             explanation_score, detail[:4000], mode, pattern_score))
        _update_review(pid, passed, score)
        _db().commit()
    out = [f"Attempt logged for '{title}' ({_match_concept(concept)}, {mode}): "
           f"{'PASS' if passed else 'FAIL'}, quality {score}/100."]
    if mistake:
        out.append(add_mistake(concept, mistake))
    profile = skill_profile()
    out.append(f"{_match_concept(concept)} mastery now "
               f"{profile['concepts'].get(_match_concept(concept), 0)}/100.")
    nxt = next_review_for(pid)
    if nxt:
        out.append(f"Next spaced review: {nxt['next_review']}.")
    memory.log_activity("dsa_attempt", out[0])
    return " ".join(out)


def _update_review(pid: int, passed: bool, score: int):
    row = _db().execute("SELECT * FROM dsa_reviews WHERE problem_id=?",
                        (pid,)).fetchone()
    quality = score / 100.0
    if row is None:
        ease, interval, reps = 2.5, 1, 0
    else:
        ease, interval, reps = row["ease"], row["interval_days"], row["reps"]
    if passed and quality >= 0.6:
        interval = 1 if reps == 0 else (3 if reps == 1 else interval * ease)
        reps += 1
        ease = max(1.3, ease + 0.1 - (5 - int(quality * 5)) * 0.02)
    else:
        interval, reps = 1, 0
        ease = max(1.3, ease - 0.2)
    nxt = datetime.now() + timedelta(days=max(1, interval))
    _db().execute(
        "INSERT INTO dsa_reviews(problem_id,ease,interval_days,next_review,"
        "last_review,reps) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(problem_id) DO UPDATE SET ease=?, interval_days=?, "
        "next_review=?, last_review=?, reps=?",
        (pid, ease, interval, nxt.isoformat(timespec="seconds"), _now(), reps,
         ease, interval, nxt.isoformat(timespec="seconds"), _now(), reps))


def next_review_for(pid: int) -> dict | None:
    row = _db().execute(
        "SELECT problem_id, next_review, interval_days, reps FROM dsa_reviews "
        "WHERE problem_id=?", (pid,)).fetchone()
    return dict(row) if row else None


def due_reviews(limit: int = 10) -> list[dict]:
    rows = _db().execute(
        "SELECT r.problem_id, r.next_review, p.title, p.concept, p.difficulty "
        "FROM dsa_reviews r JOIN dsa_problems p ON p.id=r.problem_id "
        "WHERE r.next_review<=? ORDER BY r.next_review LIMIT ?",
        (_now(), limit)).fetchall()
    return [dict(r) for r in rows]


def review_count() -> int:
    return len(due_reviews(limit=999))


# ---------- pattern recognition (a separate skill from solving) ----------
def log_pattern_quiz(problem_title: str, concept: str, guessed: str) -> str:
    """User saw the problem statement (not solving it) and guessed which
    pattern applies. Recognition accuracy is tracked separately."""
    concept = _match_concept(concept)
    guessed_c = _match_concept(guessed)
    was_correct = 1 if guessed_c == concept else 0
    with _lock:
        _db().execute(
            "INSERT INTO dsa_quizzes(ts,problem_title,concept,guessed,correct,"
            "was_correct) VALUES(?,?,?,?,?,?)",
            (_now(), problem_title[:300], concept, guessed_c, concept, was_correct))
        _db().commit()
    verdict = ("✓ correct." if was_correct else
               f"✗ — the pattern was {concept}, you said {guessed_c}.")
    total, ok = _quiz_stats()
    return (f"Pattern quiz '{problem_title}': {verdict} "
            f"Recognition accuracy overall: {ok}/{total} "
            f"({int(100 * ok / total) if total else 0}%).")


def _quiz_stats() -> tuple[int, int]:
    row = _db().execute("SELECT COUNT(*) c, SUM(was_correct) o FROM dsa_quizzes").fetchone()
    return row["c"] or 0, row["o"] or 0


def recognition_report() -> str:
    total, ok = _quiz_stats()
    if not total:
        return "No pattern quizzes taken yet."
    by_concept = {}
    for r in _db().execute(
            "SELECT concept, COUNT(*) c, SUM(was_correct) o FROM dsa_quizzes "
            "GROUP BY concept").fetchall():
        by_concept[r["concept"]] = f"{r['o'] or 0}/{r['c']}"
    misses = [dict(r) for r in _db().execute(
        "SELECT problem_title, concept, guessed FROM dsa_quizzes "
        "WHERE was_correct=0 ORDER BY id DESC LIMIT 5").fetchall()]
    lines = [f"Pattern recognition: {ok}/{total} "
             f"({int(100 * ok / total)}%).", "By concept: " +
             ", ".join(f"{c} {s}" for c, s in by_concept.items())]
    if misses:
        lines.append("Recent misses: " + "; ".join(
            f"{m['problem_title']} (saw {m['concept']}, guessed {m['guessed']})"
            for m in misses))
    return "\n".join(lines)


def cold_vs_assisted() -> str:
    """The honesty metric: how much does the user rely on scaffolding/hints?"""
    rows = _db().execute(
        "SELECT mode, AVG(score) s, COUNT(*) n FROM dsa_attempts GROUP BY mode").fetchall()
    m = {r["mode"]: (r["s"], r["n"]) for r in rows}
    if "cold" not in m:
        return "No cold solves yet — try 'cold solve mode' for an honest baseline."
    out = [f"Cold solve: {int(m['cold'][0])}/100 over {m['cold'][1]} attempt(s)."]
    if "assisted" in m:
        out.append(f"Assisted solve: {int(m['assisted'][0])}/100 over {m['assisted'][1]}.")
        drop = int(m["assisted"][0] - m["cold"][0])
        out.append(f"Drop without help: {drop} points "
                   + ("— hint dependency detected ⚠" if drop > 20 else "— healthy."))
    return " ".join(out)


# ---------- mistakes ----------
def add_mistake(concept: str, description: str, root_cause: str = "") -> str:
    concept = _match_concept(concept)
    with _lock:
        row = _db().execute(
            "SELECT id, times_seen FROM dsa_mistakes WHERE concept=? AND "
            "description=? COLLATE NOCASE", (concept, description)).fetchone()
        if row:
            status = "recurring" if row["times_seen"] >= 1 else "open"
            _db().execute(
                "UPDATE dsa_mistakes SET times_seen=times_seen+1, last_seen=?, "
                "status=? WHERE id=?", (_now(), status, row["id"]))
            msg = (f"Mistake seen again (#{row['times_seen'] + 1} time) — "
                   f"flagged RECURRING: [{concept}] {description}")
        else:
            c = _db().execute(
                "INSERT INTO dsa_mistakes(ts,concept,description,root_cause,"
                "last_seen) VALUES(?,?,?,?,?)",
                (_now(), concept, description[:1000], root_cause[:1000], _now()))
            msg = f"Mistake #{c.lastrowid} recorded: [{concept}] {description}"
        _db().commit()
    memory.log_activity("dsa_mistake", msg)
    return msg


def list_mistakes(status: str = "", limit: int = 20) -> list[dict]:
    q = "SELECT * FROM dsa_mistakes"
    args = []
    if status:
        q += " WHERE status=?"
        args.append(status)
    q += " ORDER BY times_seen DESC, id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in _db().execute(q, args).fetchall()]


def fix_mistake(mistake_id: int) -> bool:
    with _lock:
        cur = _db().execute("UPDATE dsa_mistakes SET status='fixed' WHERE id=?",
                            (mistake_id,))
        _db().commit()
        return cur.rowcount > 0


# ---------- skill profile ----------
def _concept_stats(concept: str) -> dict:
    rows = _db().execute(
        "SELECT a.score, a.passed, a.hints_used, a.ts, p.id "
        "FROM dsa_attempts a JOIN dsa_problems p ON p.id=a.problem_id "
        "WHERE p.concept=? ORDER BY a.id", (concept,)).fetchall()
    if not rows:
        return {"attempts": 0, "mastery": 0, "problems": 0, "pass_rate": 0,
                "avg_hints": 0, "weak_signals": []}
    # recency-weighted score: each attempt worth 2^(-age_days/14)
    wsum, ssum, passes, hints = 0.0, 0.0, 0, 0.0
    problems = set()
    now = datetime.now()
    for r in rows:
        age = max(0.0, (now - datetime.fromisoformat(r["ts"])).total_seconds() / 86400)
        w = 0.5 ** (age / 14)
        wsum += w
        ssum += w * r["score"]
        passes += 1 if r["passed"] else 0
        hints += r["hints_used"]
        problems.add(r["id"])
    avg = ssum / wsum if wsum else 0
    # mastery = skill * coverage, coverage grows with distinct problems
    coverage = min(1.0, len(problems) / 5)
    mastery = int(round(avg * coverage))
    weak = []
    if avg < 60:
        weak.append("low attempt quality")
    if hints / len(rows) > 1.0:
        weak.append("hint dependent")
    if passes / len(rows) < 0.5:
        weak.append("low pass rate")
    return {"attempts": len(rows), "mastery": mastery, "problems": len(problems),
            "pass_rate": int(100 * passes / len(rows)),
            "avg_hints": round(hints / len(rows), 1), "weak_signals": weak}


def skill_profile() -> dict:
    concepts = {c: _concept_stats(c) for c in CONCEPTS}
    attempted = {c: s for c, s in concepts.items() if s["attempts"]}
    overall = int(round(sum(s["mastery"] for s in concepts.values())
                        / len(CONCEPTS))) if concepts else 0
    total_problems = len({r["problem_id"] for r in
                          _db().execute("SELECT DISTINCT problem_id FROM dsa_attempts").fetchall()})
    by_mastery = sorted(attempted, key=lambda c: attempted[c]["mastery"])
    weakest = [c for c in by_mastery if attempted[c]["mastery"] < 60][:3]
    strongest = [c for c in reversed(by_mastery) if attempted[c]["mastery"] >= 60][:3]
    mistakes = list_mistakes(status="recurring", limit=5)
    return {"overall": overall, "problems_solved": total_problems,
            "concepts": {c: s["mastery"] for c, s in concepts.items()},
            "stats": concepts, "weakest": weakest, "strongest": strongest,
            "recurring_mistakes": [m["description"] for m in mistakes]}


def roadmap() -> list[dict]:
    prof = skill_profile()["concepts"]
    return [{**c, "mastery": prof[c["concept"]],
             "status": ("not started" if prof[c["concept"]] == 0
                        else "needs revision" if prof[c["concept"]] < 60
                        else "solid")} for c in ROADMAP]


def recommend_next() -> str:
    """Adaptive recommendation: due reviews first, then readiness-gated next
    concept (dependency graph), then weakest attempted area."""
    due = due_reviews(limit=3)
    if due:
        return ("Spaced review first: " + "; ".join(
            f"{d['title']} ({d['concept']})" for d in due)
            + ". Recall -> re-implement -> explain, then a fresh variant.")
    prof = skill_profile()
    # not-started concepts that ARE unlocked, in roadmap order
    unstarted = [c for c in CONCEPTS if prof["concepts"][c] == 0]
    for c in unstarted:
        r = readiness(c)
        if r["ready"]:
            return f"Next new concept: {c}. Start with an easy problem."
    # weakest attempted concept
    if prof["weakest"]:
        w = prof["weakest"][0]
        if prof["stats"][w]["mastery"] < 60:
            return (f"Weakest attempted concept is {w} "
                    f"({prof['stats'][w]['mastery']}/100, "
                    f"{prof['stats'][w]['pass_rate']}% pass rate). "
                    f"Do 2 easier {w} problems and explain them out loud.")
    # unstarted but blocked concepts: name the blocker
    for c in unstarted:
        r = readiness(c)
        if not r["ready"]:
            return (f"You want {c}, but you aren't ready: "
                    f"{r['verdict']} Do a {r['weak_prereqs'][0].split(' (')[0]} "
                    f"problem first.")
    return "All attempted concepts above 60 — go cold-solve a hard problem."


# ---------- viva (explanation grading) ----------
def log_viva(title: str, scores: dict, feedback: str = "") -> str:
    """Scores: {'concept':0-10,'logic':0-10,'complexity':0-10,'edge_cases':0-10}
    or similar free keys. Ties into the attempt's explanation_score."""
    pid = _db().execute("SELECT id FROM dsa_problems WHERE title=? COLLATE NOCASE",
                        (title,)).fetchone()
    total = sum(int(v) for v in scores.values()) if scores else 0
    maxtotal = 10 * max(1, len(scores))
    pct = int(100 * total / maxtotal) if maxtotal else 0
    detail = "viva: " + ", ".join(f"{k} {v}/10" for k, v in scores.items())
    if feedback:
        detail += f" — {feedback[:200]}"
    memory.log_activity("dsa_viva", f"{title}: {pct}/100")
    if pid:
        with _lock:
            _db().execute(
                "INSERT INTO dsa_attempts(ts,problem_id,passed,score,"
                "explanation_score,detail) VALUES(?,?,?,?,?,?)",
                (_now(), pid["id"], 1 if pct >= 60 else 0, pct, pct, detail[:4000]))
            _update_review(pid["id"], pct >= 60, pct)
            _db().commit()
    verdict = ("MASTERED — explanation accepted." if pct >= 75 else
               "close, but explain the weak parts again." if pct >= 50 else
               "NOT mastered — re-learn before retry.")
    return f"Viva for '{title}': {pct}/100 ({detail}). {verdict}"


# ---------- briefing / goal ----------
def set_goal(text: str) -> str:
    with _lock:
        _db().execute("INSERT INTO dsa_goal(key,value) VALUES('goal',?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (text[:1000],))
        _db().commit()
    return f"DSA goal set: {text}"


def get_goal() -> str | None:
    row = _db().execute("SELECT value FROM dsa_goal WHERE key='goal'").fetchone()
    return row["value"] if row else None


def briefing_lines() -> list[str]:
    """Injected into the daily briefing and dashboard."""
    prof = skill_profile()
    due = review_count()
    lines = [f"DSA: overall skill {prof['overall']}/100, "
             f"{prof['problems_solved']} problem(s) attempted"]
    if prof["weakest"]:
        lines.append(f"Weakest: {', '.join(prof['weakest'])}")
    if due:
        lines.append(f"⚠ {due} spaced-revision(s) overdue — say 'dsa review' "
                     f"for the list")
    if prof["recurring_mistakes"]:
        lines.append(f"Recurring mistake: {prof['recurring_mistakes'][0]}")
    goal = get_goal()
    if goal:
        lines.append(f"Goal: {goal}")
    return lines


if __name__ == "__main__":
    print(json.dumps(roadmap(), indent=2))
    print(json.dumps(skill_profile()["concepts"], indent=2))
    print(recommend_next())
