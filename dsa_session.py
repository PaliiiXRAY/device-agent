"""Unified DSA session: one state machine driving the full learning loop
instead of nine disconnected tools.

  pick -> recognize (pattern quiz) -> understand -> scaffold -> code ->
  compile/test (sandbox, traced) -> review -> viva -> mastery update

State persists in SQLite so a session survives restarts and can be driven
from voice ("start my DSA session"), chat, dashboard or Telegram.
The LLM tool `dsa_session` advances the machine; each reply carries the
message to show the user plus data (skeleton, test results, trace steps).

Scaffolds embed TRACE_* macros so the sandbox records the user's OWN
execution; the dashboard plays those steps back (their code, visualized).
"""

import json
import sqlite3
import threading

import config
import dsa
import sandbox

_conn = None
_lock = threading.Lock()

STAGES = ["pick", "recognize", "understand", "scaffold", "code", "review",
          "viva", "done"]

HELP_STAGE = {
    "pick": "Choose a concept or accept the recommendation.",
    "recognize": "Guess which pattern applies BEFORE solving anything.",
    "understand": "Restate the problem and your approach in one short paragraph.",
    "scaffold": "Reveal hints only if stuck; read the skeleton structure.",
    "code": "Implement the function. TRACE_* macros visualize your execution.",
    "review": "Look at pass/fail, time and the complexity discussion.",
    "viva": "Explain your solution; expect adversarial follow-up questions.",
    "done": "Session complete. Mastery updated, review scheduled.",
}


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS dsa_sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, mode TEXT DEFAULT 'assisted',
            problem_id INTEGER, stage TEXT DEFAULT 'pick',
            finished INTEGER DEFAULT 0, hints_revealed INTEGER DEFAULT 0,
            state_json TEXT DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS dsa_bank(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT UNIQUE, concept TEXT, difficulty TEXT DEFAULT 'medium',
            statement TEXT, aim TEXT, signature TEXT, skeleton TEXT,
            tests TEXT, hints TEXT, viva_questions TEXT);
        """)
        _conn.commit()
    return _conn


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


# ---------- problem bank ----------
def seed_bank() -> int:
    """Seed real runnable problems once. Returns number added."""
    added = 0
    P = [
        dict(
            title="Max Sum Subarray of Size K",
            concept="Arrays", difficulty="easy",
            statement="Given n integers and k, print the maximum sum of any "
                      "contiguous subarray of size exactly k. Input: first line n k, "
                      "second line n integers.",
            aim="Slide a window of size k: add the entering element, subtract the "
                "leaving one; track the max sum. O(n) instead of O(n*k).",
            signature="long long maxSumK(vector<long long>& a, int k)",
            skeleton="""#include <bits/stdc++.h>
using namespace std;

// 1. compute sum of first window
// 2. slide: add a[r], remove a[l-k]
// 3. track best; TRACE your window each step
long long maxSumK(vector<long long>& a, int k) {
    // YOUR CODE HERE
    return 0;
}

int main(){ int n,k; if(!(cin>>n>>k)) return 0;
    vector<long long> a(n); for(auto&x:a)cin>>x;
    cout<<maxSumK(a,k)<<endl; }""",
            tests=[{"stdin": "6 3\n2 1 5 1 3 2\n", "expected": "9"},
                   {"stdin": "5 1\n4 2 9 1 8\n", "expected": "9"},
                   {"stdin": "4 4\n1 2 3 4\n", "expected": "10"}],
            hints=["What do two adjacent windows share? Only k-2 elements change.",
                   "sum_new = sum_old - a[i-k] + a[i]. Maintain, don't recompute.",
                   "Track best = max(best, sum) inside the slide loop."],
            viva=["Why does the sliding window beat recomputing each window?",
                  "What breaks if k > n? Where does your code handle that?",
                  "Why is this O(n) — what exactly happens once per element?",
                  "Could you do it if the array was a stream you can't store?"]),
        dict(
            title="First Occurrence in Sorted Array",
            concept="Binary Search", difficulty="easy",
            statement="Given a sorted array (n integers) and target t, print the "
                      "index of the FIRST occurrence of t, or -1. Duplicates possible.",
            aim="Binary search the left boundary: even on a match, keep searching "
                "the left half. O(log n) with careful boundary handling.",
            signature="int firstOcc(vector<int>& a, int t)",
            skeleton="""#include <bits/stdc++.h>
using namespace std;

// 1. lo/hi bounds; mid = lo + (hi-lo)/2
// 2. a[mid] < t -> right half; else this COULD be first -> keep left
// 3. TRACE lo, hi, mid each iteration
int firstOcc(vector<int>& a, int t) {
    // YOUR CODE HERE
    return -1;
}

int main(){ int n; if(!(cin>>n)) return 0;
    vector<int> a(n); for(auto&x:a)cin>>x; int t; cin>>t;
    cout<<firstOcc(a,t)<<endl; }""",
            tests=[{"stdin": "7\n1 2 2 2 3 5 7\n2\n", "expected": "1"},
                   {"stdin": "5\n1 3 5 7 9\n9\n", "expected": "4"},
                   {"stdin": "4\n2 4 6 8\n5\n", "expected": "-1"}],
            hints=["On a[mid]==t, the answer is still possibly to the LEFT.",
                   "hi = mid - 1 on match; record mid as candidate.",
                   "Beware mid overflow: mid = lo + (hi - lo) / 2."],
            viva=["Why do you keep searching left even after finding a match?",
                  "Your loop condition is lo <= hi (or lo < hi) — why exactly that one?",
                  "What happens with an empty array? Trace it.",
                  "When would you binary search on the ANSWER instead of the array?"]),
        dict(
            title="Climbing Stairs",
            concept="Recursion", difficulty="easy",
            statement="You can climb 1 or 2 steps at a time. Given n steps, print "
                      "the number of distinct ways to reach the top.",
            aim="ways(n) = ways(n-1) + ways(n-2); recursion is the definition, "
                "DP is the realization that subproblems repeat. Fibonacci in disguise.",
            signature="long long ways(int n)",
            skeleton="""#include <bits/stdc++.h>
using namespace std;

// base cases: ways(0)=1, ways(1)=1
// recurrence: ways(n) = ways(n-1) + ways(n-2)
// first write it recursive; if slow, memoize
long long ways(int n) {
    // YOUR CODE HERE
    return 0;
}

int main(){ int n; if(!(cin>>n)) return 0; cout<<ways(n)<<endl; }""",
            tests=[{"stdin": "3\n", "expected": "3"},
                   {"stdin": "5\n", "expected": "8"},
                   {"stdin": "1\n", "expected": "1"}],
            hints=["To stand on step n, your last move was from n-1 or n-2.",
                   "That is exactly the Fibonacci recurrence.",
                   "Plain recursion is O(2^n) — memoize into an array for O(n)."],
            viva=["Why do ways(n-1) and ways(n-2) not overlap? Prove no double count.",
                  "What is the time complexity of the pure recursive version, and why?",
                  "Where exactly does the repeated work come from?",
                  "How would you convert this to bottom-up DP, and what's the state?"]),
    ]
    with _lock:
        for p in P:
            cur = _db().execute(
                "INSERT INTO dsa_bank(title,concept,difficulty,statement,aim,"
                "signature,skeleton,tests,hints,viva_questions) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(title) DO NOTHING",
                (p["title"], p["concept"], p["difficulty"], p["statement"],
                 p["aim"], p["signature"], p["skeleton"],
                 json.dumps(p["tests"]), json.dumps(p["hints"]),
                 json.dumps(p["viva"])))
            added += cur.rowcount
        _conn.commit()
    return added


def bank_list() -> list[dict]:
    return [dict(r) for r in _db().execute(
        "SELECT id,title,concept,difficulty FROM dsa_bank ORDER BY id").fetchall()]


def add_bank_problem(title, concept, difficulty, statement, aim, signature,
                     skeleton, tests, hints, viva_questions) -> str:
    with _lock:
        _db().execute(
            "INSERT INTO dsa_bank(title,concept,difficulty,statement,aim,"
            "signature,skeleton,tests,hints,viva_questions) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(title) DO UPDATE SET statement=excluded.statement",
            (title, concept, difficulty, statement, aim, signature, skeleton,
             json.dumps(tests), json.dumps(hints), json.dumps(viva_questions)))
        _conn.commit()
    return f"Problem '{title}' added to the bank."


# ---------- session state ----------
def current_session() -> dict | None:
    row = _db().execute(
        "SELECT * FROM dsa_sessions WHERE finished=0 ORDER BY id DESC").fetchone()
    return dict(row) if row else None


def _session_state(sess: dict) -> dict:
    return json.loads(sess["state_json"] or "{}")


def _save_state(sess_id: int, state: dict):
    with _lock:
        _db().execute("UPDATE dsa_sessions SET state_json=? WHERE id=?",
                      (json.dumps(state)[:20000], sess_id))
        _db().commit()


def _set_stage(sess_id: int, stage: str):
    with _lock:
        _db().execute("UPDATE dsa_sessions SET stage=? WHERE id=?",
                      (stage, sess_id))
        _db().commit()


def start(mode: str = "assisted", concept: str = "") -> dict:
    """Begin (or restart) a session. mode 'cold' = no scaffold/hints/aim."""
    seed_bank()
    end()  # close any dangling session
    with _lock:
        c = _db().execute(
            "INSERT INTO dsa_sessions(ts,mode,stage) VALUES(?,?,?)",
            (_now(), mode if mode in ("assisted", "cold") else "assisted",
             "pick"))
        _db().commit()
        sid = c.lastrowid
    msg = (f"DSA session #{sid} started in {mode.upper()} mode. "
           if mode == "cold" else f"DSA session #{sid} started. ")
    return advance(sid, "pick", {"concept": concept}, prefix=msg)


def end() -> str:
    sess = current_session()
    if not sess:
        return "No active DSA session."
    with _lock:
        _db().execute("UPDATE dsa_sessions SET finished=1, stage='done' WHERE id=?",
                      (sess["id"],))
        _db().commit()
    return f"Session #{sess['id']} closed."


def _pick_problem(concept: str) -> dict | None:
    q, args = "SELECT * FROM dsa_bank", []
    if concept:
        q += " WHERE concept=?"
        args.append(dsa._match_concept(concept))
    q += " ORDER BY RANDOM() LIMIT 1"
    row = _db().execute(q, args).fetchone()
    return dict(row) if row else None


def advance(sess_id: int, action: str, payload: dict, prefix: str = "") -> dict:
    """Advance the state machine. Returns {'stage','message',...extras}."""
    sess = _db().execute("SELECT * FROM dsa_sessions WHERE id=?",
                         (sess_id,)).fetchone()
    if sess is None:
        return {"stage": "idle", "message": "No such session."}
    sess = dict(sess)
    state = _session_state(sess)
    mode = sess["mode"]
    out = {"session": sess_id, "stage": sess["stage"], "mode": mode}

    if action == "status":
        out["message"] = (f"Stage: {sess['stage']}. " + HELP_STAGE.get(sess["stage"], ""))
        return out

    # ---- pick ----
    if sess["stage"] == "pick":
        p = _pick_problem(payload.get("concept", ""))
        if p is None:
            out["message"] = prefix + "No problem in the bank for that concept. " \
                "Add one with dsa_add_problem, or try Arrays/Binary Search/Recursion."
            return out
        state["problem_id"] = p["id"]
        state["pattern_ok"] = None
        _save_state(sess_id, state)
        with _lock:
            _db().execute("UPDATE dsa_sessions SET problem_id=? WHERE id=?",
                          (p["id"], sess_id))
            _db().commit()
        out["stage"] = "recognize"
        out["problem"] = {"id": p["id"], "title": p["title"],
                          "concept": p["concept"], "difficulty": p["difficulty"],
                          "statement": p["statement"]}
        if mode == "cold":
            # no pattern quiz warm-up framing either; straight to solving
            out["stage"] = "code"
            _set_stage(sess_id, "code")
            out["message"] = (prefix + "COLD SOLVE — no hints, no scaffold, no help. "
                              "Problem: " + p["statement"])
            out["skeleton"] = p["skeleton"]
        else:
            _set_stage(sess_id, "recognize")
            out["message"] = (prefix + "Problem: " + p["statement"] +
                              "  First: which pattern applies? (recognize stage)")
        return out

    # ---- recognize (pattern quiz) ----
    if sess["stage"] == "recognize" and action == "guess":
        p = _problem(sess["problem_id"])
        result = dsa.log_pattern_quiz(p["title"], p["concept"],
                                      payload.get("guessed", ""))
        state["pattern_ok"] = (dsa._match_concept(payload.get("guessed", "")) == p["concept"])
        pattern_score = 100 if state["pattern_ok"] else 0
        _save_state(sess_id, state)
        _set_stage(sess_id, "understand")
        out["stage"] = "understand"
        out["pattern_score"] = pattern_score
        out["message"] = (result + " Now UNDERSTAND: in 2-3 sentences, restate "
                          "the problem and your approach (no code).")
        return out

    # ---- understand ----
    if sess["stage"] == "understand" and action in ("explain", "reveal_aim"):
        p = _problem(sess["problem_id"])
        state["paraphrase"] = payload.get("text", "")
        _save_state(sess_id, state)
        if mode == "cold":
            _set_stage(sess_id, "code")
            out["stage"] = "code"
            out["message"] = "Noted. Now implement it."
            return out
        _set_stage(sess_id, "scaffold")
        out["stage"] = "scaffold"
        out["message"] = ("Reference aim (compare with yours): " + p["aim"] +
                          "  Next: study the skeleton, implement the function.")
        out["skeleton"] = p["skeleton"]
        out["signature"] = p["signature"]
        return out

    # ---- scaffold (hint reveal, one per action) ----
    if sess["stage"] == "scaffold" and action == "hint":
        p = _problem(sess["problem_id"])
        hints = json.loads(p["hints"])
        n = min(sess["hints_revealed"] + 1, len(hints))
        with _lock:
            _db().execute("UPDATE dsa_sessions SET hints_revealed=? WHERE id=?",
                          (n, sess_id))
            _db().commit()
        out["stage"] = "scaffold"
        out["hints_revealed"] = n
        out["message"] = f"Hint {n}/{len(hints)}: {hints[n - 1]}" if n <= len(hints) \
            else "All hints revealed."
        return out

    # ---- code: compile + run + trace ----
    if sess["stage"] in ("code", "scaffold", "review") and action == "submit":
        p = _problem(sess["problem_id"])
        code = payload.get("code", "")
        if "main(" not in code:
            # wrap bare function into the harness automatically
            code = p["skeleton"].replace("// YOUR CODE HERE", code)
        result = sandbox.run_tests(code, json.loads(p["tests"]),
                                   timeout_ms=int(payload.get("timeout_ms", 5000)),
                                   trace=True)
        state["last_code"] = code
        slim = {k: v for k, v in result.items() if k != "results"}
        slim["results"] = [{k: v for k, v in r.items() if k != "trace_steps"}
                           for r in result["results"]]
        slim.setdefault("passed", 0)
        slim.setdefault("total", len(result["results"]))
        slim.setdefault("all_passed", False)
        state["last_result"] = slim
        _save_state(sess_id, state)
        out["stage"] = "review" if result.get("all_passed") else "code"
        _set_stage(sess_id, out["stage"])
        out["tests"] = slim
        out["trace_steps"] = result.get("trace_steps", [])
        passed = result.get("passed", 0)
        total = result.get("total", 0)
        if not result.get("compiled"):
            out["message"] = "COMPILE ERROR:\n" + result.get("compile_error", "")[:1500]
        elif result.get("all_passed"):
            out["message"] = (f"✓ {passed}/{total} tests passed "
                              f"(avg {result['avg_time_ms']} ms). "
                              "Now the viva: explain your solution to a junior — "
                              "expect follow-up 'why' questions.")
        else:
            failed = [r for r in result["results"] if not r["passed"]]
            f0 = failed[0] if failed else {}
            out["message"] = (f"✗ {passed}/{total} tests passed. "
                              f"First failure: stdin={f0.get('stdout') is not None and ''}"
                              f"expected '{f0.get('expected')}', got "
                              f"'{f0.get('got')[:100] if not f0.get('timeout') else 'TIMEOUT'}'. "
                              "Rethink the logic and resubmit.")
        return out

    # ---- viva ----
    if sess["stage"] == "review" and action in ("viva", "explain"):
        p = _problem(sess["problem_id"])
        out["stage"] = "viva"
        _set_stage(sess_id, "viva")
        qs = json.loads(p["viva_questions"])
        out["message"] = "Explain your solution (teach it to a junior). " \
                         "When done, I will grade you and ask: " + qs[0]
        out["viva_questions"] = qs
        return out

    # ---- finish: mastery update ----
    if sess["stage"] == "viva" and action == "finish":
        p = _problem(sess["problem_id"])
        scores = payload.get("scores", {})
        feedback = payload.get("feedback", "")
        viva_msg = dsa.log_viva(p["title"], scores, feedback) if scores else ""
        test_score = 85 if (state.get("last_result") or {}).get("all_passed") else 45
        pattern_score = 100 if state.get("pattern_ok") else (
            50 if state.get("pattern_ok") is None else 0)
        hints_used = sess["hints_revealed"]
        attempt_msg = dsa.log_attempt(
            p["title"], p["concept"], True, test_score,
            p["difficulty"], hints_used=hints_used,
            mistake=payload.get("mistake", ""), mode=mode,
            pattern_score=pattern_score,
            detail=f"session #{sess_id}")
        end()
        out["stage"] = "done"
        out["message"] = (viva_msg + " " + attempt_msg + " " + dsa.recommend_next())
        return out

    if action == "end":
        end()
        out["stage"] = "done"
        out["message"] = "Session ended (progress kept, nothing logged as an attempt)."
        return out

    out["message"] = (f"Can't '{action}' at stage '{sess['stage']}'. "
                      + HELP_STAGE.get(sess["stage"], ""))
    return out


def _problem(pid) -> dict:
    row = _db().execute("SELECT * FROM dsa_bank WHERE id=?", (pid,)).fetchone()
    return dict(row)


# ---------- dynamic viva dossier ----------
def viva_dossier() -> dict:
    """Everything the LLM needs to generate a PERSONALIZED viva tree instead
    of fixed questions: problem, user's code, execution trace summary, test
    results, the user's own claim history, weaknesses and past mistakes.
    The brain composes escalating questions from this; dsa_viva_grade or
    session finish records the outcome."""
    sess = current_session()
    if not sess or not sess["problem_id"]:
        return {"error": "No active session — start one and submit code first."}
    p = _problem(sess["problem_id"])
    state = _session_state(sess)
    res = state.get("last_result") or {}
    import dsa
    prof = dsa.skill_profile()
    concept_stats = prof["stats"].get(p["concept"], {})
    fails = [m["description"] for m in dsa.list_mistakes(limit=10)
             if m["concept"] == p["concept"]]
    # squeeze the trace down to a story: first, middle, last steps
    steps = res.get("trace_steps") or state.get("trace_steps") or []
    trace_digest = steps[:5] + (["…"] if len(steps) > 10 else []) + steps[-5:] \
        if len(steps) > 10 else steps
    test_rows = [{k: r.get(k) for k in ("test", "passed", "expected", "got",
                                         "time_ms", "timeout")}
                 for r in res.get("results", [])]
    return {
        "problem": {"title": p["title"], "concept": p["concept"],
                    "difficulty": p["difficulty"], "statement": p["statement"],
                    "reference_aim": p["aim"],
                    "signature": p["signature"]},
        "user_code": (state.get("last_code") or "")[:4000] or None,
        "test_results": {"passed": res.get("passed"), "total": res.get("total"),
                         "all_passed": res.get("all_passed"),
                         "avg_time_ms": res.get("avg_time_ms"),
                         "cases": test_rows},
        "execution_trace": trace_digest,
        "mode": sess["mode"],
        "hints_used": sess["hints_revealed"],
        "learner_profile": {
            "concept_mastery": prof["concepts"].get(p["concept"], 0),
            "attempts": concept_stats.get("attempts", 0),
            "pass_rate": concept_stats.get("pass_rate", 0),
            "avg_hints": concept_stats.get("avg_hints", 0),
            "weakest_concepts": prof["weakest"],
            "past_mistakes_this_concept": fails[:5],
        },
        "instructions": (
            "Generate an adaptive viva: 3-5 questions MAXIMUM, escalating. "
            "Q1: why this approach/pattern. Then probe the invariant or a "
            "complexity claim. Then target the learner's ACTUAL weak points "
            "from learner_profile and past_mistakes (e.g. if boundaries weak, "
            "ask what happens at the edges; if complexity weak, demand the "
            "counting argument). Challenge one specific line of user_code. "
            "Reject buzzwords: every answer that names a complexity must be "
            "asked 'why' once. Grade each answer 0-10, and finish with "
            "dsa_viva_grade or session finish using the scores."),
    }
