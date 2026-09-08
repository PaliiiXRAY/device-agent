"""DSA Learning OS skill — exposes the learning loop to the LLM brain.

Tools let JARVIS log attempts, grade vivas, track mistakes, run spaced
repetition and recommend the next problem — via voice, chat, dashboard or
Telegram. Data lives in the same SQLite DB (dsa_* tables, see dsa.py).
"""

import skills

TOOLS = [
    dict(
        name="dsa_log_attempt",
        description="Log a DSA practice attempt: problem title, concept, pass/fail, "
                    "quality score 0-100, time taken, hints used. Optionally record a "
                    "mistake made. Updates the skill profile and schedules spaced review.",
        params={"title": {"type": "string"}, "concept": {"type": "string"},
                "passed": {"type": "boolean"}, "score": {"type": "integer"},
                "difficulty": {"type": "string"}, "time_min": {"type": "number"},
                "hints_used": {"type": "integer"}, "mistake": {"type": "string"},
                "detail": {"type": "string"}},
        handler=None,  # filled below
        risk="low"),
    dict(
        name="dsa_profile",
        description="DSA skill profile: overall mastery, per-concept strengths/weaknesses, "
                    "recurring mistakes. Use for 'how is my DSA going?'",
        params={}, handler=None, risk="low"),
    dict(
        name="dsa_roadmap",
        description="Visual DSA roadmap with mastery per concept and sub-skills, "
                    "plus which concept to study next.",
        params={}, handler=None, risk="low"),
    dict(
        name="dsa_due_reviews",
        description="List problems due for spaced-repetition revision, and explain "
                    "the recall routine for one of them.",
        params={}, handler=None, risk="low"),
    dict(
        name="dsa_add_mistake",
        description="Record a mistake/failure pattern (e.g. off-by-one in binary search). "
                    "Duplicates become flagged 'recurring' — JARVIS nags about those.",
        params={"concept": {"type": "string"}, "description": {"type": "string"},
                "root_cause": {"type": "string"}},
        handler=None, risk="low"),
    dict(
        name="dsa_mistakes",
        description="List recorded DSA mistakes, worst first.",
        params={}, handler=None, risk="low"),
    dict(
        name="dsa_viva_grade",
        description="Grade the user's spoken/typed explanation of a solution (the viva): "
                    "pass per-criterion scores like concept/logic/complexity/edge_cases "
                    "out of 10 plus feedback. 75+ marks the problem Mastered.",
        params={"title": {"type": "string"}, "scores": {"type": "object"},
                "feedback": {"type": "string"}},
        handler=None, risk="low"),
    dict(
        name="dsa_recommend_next",
        description="Adaptive next-problem recommendation based on due reviews, weak "
                    "concepts and mistake patterns.",
        params={}, handler=None, risk="low"),
    dict(
        name="dsa_set_goal",
        description="Set the user's current DSA goal (e.g. 'finish graphs by Sunday').",
        params={"text": {"type": "string"}}, handler=None, risk="low"),
]


def _log(title, concept, passed, score, difficulty="medium", time_min=None,
         hints_used=0, mistake="", detail="", mode="assisted",
         pattern_score=None):
    import dsa
    return dsa.log_attempt(title, concept, passed, score, difficulty, time_min,
                           hints_used, mistake=mistake, detail=detail,
                           mode=mode, pattern_score=pattern_score)


def _add_mistake(concept, description, root_cause=""):
    import dsa
    return dsa.add_mistake(concept, description, root_cause)


def _set_goal(text):
    import dsa
    return dsa.set_goal(text)


def _profile():
    import dsa
    p = dsa.skill_profile()
    lines = [f"Overall skill {p['overall']}/100 across "
             f"{p['problems_solved']} problem(s)."]
    for c, m in sorted(p["concepts"].items(), key=lambda kv: -kv[1]):
        if m:
            s = p["stats"][c]
            lines.append(f"- {c}: {m}/100 ({s['attempts']} attempts, "
                         f"{s['pass_rate']}% pass, hints/solve {s['avg_hints']})")
    if p["recurring_mistakes"]:
        lines.append("Recurring mistakes: " + "; ".join(p["recurring_mistakes"]))
    return "\n".join(lines) or "No DSA attempts logged yet. Solve one and say 'log my attempt'."


def _roadmap():
    import dsa
    lines = []
    for c in dsa.roadmap():
        bar = "█" * (c["mastery"] // 10) + "░" * (10 - c["mastery"] // 10)
        lines.append(f"{c['concept']:<15} {bar} {c['mastery']}% — {c['status']}")
    return "\n".join(lines)


def _due():
    import dsa
    due = dsa.due_reviews()
    if not due:
        return "Nothing due — nice. Solve a new problem to build the queue."
    lines = [f"{len(due)} revision(s) due:"]
    for d in due:
        lines.append(f"- {d['title']} ({d['concept']}, {d['difficulty']}) "
                     f"— was due {d['next_review']}")
    lines.append("Routine per problem: recall the approach from memory, "
                 "re-implement in 10 min, explain it out loud, then do a variant.")
    return "\n".join(lines)


def _mistakes():
    import dsa
    ms = dsa.list_mistakes()
    if not ms:
        return "No mistakes recorded yet."
    return "\n".join(f"#{m['id']} [{m['concept']}] x{m['times_seen']} "
                     f"({m['status']}): {m['description']}" for m in ms)


def _viva(title, scores, feedback=""):
    import dsa
    return dsa.log_viva(title, scores or {}, feedback)


def _recommend():
    import dsa
    return dsa.recommend_next()


_HANDLERS = {"dsa_log_attempt": _log, "dsa_profile": _profile,
             "dsa_roadmap": _roadmap, "dsa_due_reviews": _due,
             "dsa_add_mistake": _add_mistake, "dsa_mistakes": _mistakes,
             "dsa_viva_grade": _viva, "dsa_recommend_next": _recommend,
             "dsa_set_goal": _set_goal}

# ---- session / sandbox tools (the unified learning loop) ----

def _as_json(v) -> str:
    import json as _json
    return _json.dumps(v) if isinstance(v, (dict, list)) else (v or "{}")


def _session(action="status", payload="{}", mode="assisted", concept=""):
    """The unified DSA learning loop. actions: start|guess|explain|hint|
    submit|viva|finish|end|status. payload is JSON (e.g. {'guessed': 'Sliding
    Window'}, {'code': '<C++>'}, {'scores': {...}})."""
    import json as _json
    import dsa_session
    if action == "start":
        r = dsa_session.start(mode, concept)
    else:
        sess = dsa_session.current_session()
        if sess is None:
            return "No active DSA session. Use action 'start'."
        r = dsa_session.advance(sess["id"], action,
                                _json.loads(_as_json(payload)))
    return _json.dumps(r, default=str)[:6000]


def _run_code(code, tests_json, timeout_ms=5000):
    """Compile+run C++ against stdin/expected test cases in the sandbox.
    tests_json: [{'stdin': '...', 'expected': '...'}]."""
    import json as _json
    import sandbox
    r = sandbox.run_tests(code, _json.loads(_as_json(tests_json)),
                          timeout_ms=int(timeout_ms), trace=True)
    slim = {k: v for k, v in r.items() if k != "results"}
    slim["results"] = [{k: v for k, v in t.items() if k != "trace_steps"}
                       for t in r.get("results", [])]
    return _json.dumps(slim, default=str)[:6000]


def _add_problem(title, concept, difficulty, statement, aim, signature,
                 skeleton, tests_json, hints_json, viva_json):
    import json as _json
    import dsa_session
    return dsa_session.add_bank_problem(
        title, concept, difficulty, statement, aim, signature, skeleton,
        _json.loads(_as_json(tests_json)), _json.loads(_as_json(hints_json)),
        _json.loads(_as_json(viva_json)))


def _pattern_quiz(problem_title, concept, guessed):
    import dsa
    return dsa.log_pattern_quiz(problem_title, concept, guessed)


def _readiness(concept):
    import dsa
    r = dsa.readiness(concept)
    return r["verdict"]


def _recognition():
    import dsa
    return dsa.recognition_report()


def _cold_report():
    import dsa
    return dsa.cold_vs_assisted()


for name, desc, params, fn, risk in [
    ("dsa_session",
     "Drive the unified DSA learning loop: start a session, present problems, "
     "take pattern guesses, reveal hints, submit C++ code (compiled+tested in "
     "the sandbox with execution tracing for visualization), run the viva and "
     "finish with mastery updates. ALWAYS use this instead of the individual "
     "dsa tools when the user wants a guided session or 'start my DSA session'.",
     {"action": {"type": "string"}, "payload": {"type": "object"},
      "mode": {"type": "string"}, "concept": {"type": "string"}},
     _session, "low"),
    ("dsa_run_code",
     "Compile and run arbitrary C++ against test cases in the isolated sandbox. "
     "Returns per-test pass/fail, timing, and trace steps for visualization.",
     {"code": {"type": "string"}, "tests_json": {"type": "object"},
      "timeout_ms": {"type": "integer"}},
     _run_code, "medium"),
    ("dsa_add_problem",
     "Add a problem to the session bank: statement, reference aim, function "
     "signature, C++ skeleton, stdin/expected tests, hints, viva questions.",
     {"title": {"type": "string"}, "concept": {"type": "string"},
      "difficulty": {"type": "string"}, "statement": {"type": "string"},
      "aim": {"type": "string"}, "signature": {"type": "string"},
      "skeleton": {"type": "string"}, "tests_json": {"type": "object"},
      "hints_json": {"type": "object"}, "viva_json": {"type": "object"}},
     _add_problem, "low"),
    ("dsa_pattern_quiz",
     "Record a pattern-recognition guess: user saw a problem and guessed which "
     "pattern applies. Correct only if the guess matches the real pattern.",
     {"problem_title": {"type": "string"}, "concept": {"type": "string"},
      "guessed": {"type": "string"}},
     _pattern_quiz, "low"),
    ("dsa_readiness",
     "Check concept-graph readiness: is the user ready for a concept given its "
     "prerequisite masteries (e.g. DP needs recursion)?",
     {"concept": {"type": "string"}}, _readiness, "low"),
    ("dsa_recognition_report",
     "Pattern-recognition accuracy report (separate skill from solving).",
     {}, _recognition, "low"),
    ("dsa_cold_report",
     "Compare cold-solve vs assisted-solve scores — measures hint dependency.",
     {}, _cold_report, "low"),
]:
    skills.register(name, desc, params, fn, risk=risk)

for t in TOOLS:
    skills.register(t["name"], t["description"], t["params"],
                    _HANDLERS[t["name"]], risk=t["risk"])
