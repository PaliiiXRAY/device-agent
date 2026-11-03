# Deep Dive — DSA Learning OS

**Files:** `dsa.py` (524) · `dsa_session.py` (507) · `sandbox.py` (234) · `skills/dsa.py` (265)
**Audit date:** 2026-10-27

---

## 1. Shape: four files, four surfaces

```
                    ┌── LLM surface ── skills/dsa.py        16 tools
ENTRY POINTS ───────┼── REST surface ── server.py           10 endpoints
                    ├── event surface ── event_bus._watch_dsa  (nag on due)
                    └── text surface ── memory.daily_briefing  (briefing_lines)
                                        jarvis_state._section_learning (context)
                                        proactive (suggestion bar)
                              │
                              ▼
        ┌─────────────────────────────────────────────┐
        │  dsa_session.py  (507 lines)                │  STATE MACHINE
        │  8 stages + problem bank (dsa_bank)         │  + viva_dossier()
        ├─────────────────────────────────────────────┤
        │  dsa.py  (524 lines)                        │  DOMAIN LOGIC
        │  roadmap · mastery · SM-2 · mistakes · viva │
        ├─────────────────────────────────────────────┤
        │  sandbox.py  (234 lines)                    │  EXECUTION
        │  g++ compile · timeout · watchdog · trace   │
        └─────────────────────────────────────────────┘
                              │
                              ▼
        SQLite `jarvis.db` — 8 tables — 3rd independent connection
```

Three modules, **three separate `_conn` + three separate `_lock`**, all on one
file (verified by inspection). See §1.10 D10 for why that matters.

---

## 2. Data model — 8 tables

| Table | Role | Key columns |
|---|---|---|
| `dsa_problems` | registry of problems you've *attempted* | title, concept, difficulty |
| `dsa_attempts` | one row per attempt | score 0-100, **mode** (assisted/cold), hints_used, explanation_score, pattern_score |
| `dsa_mistakes` | mistake DB, deduped | concept, description, **times_seen**, status open/recurring/fixed |
| `dsa_reviews` | **SM-2 scheduler** | ease, interval_days, next_review, reps (PK = problem_id) |
| `dsa_quizzes` | pattern-recognition guesses — *separate skill from solving* | guessed vs concept, was_correct |
| `dsa_goal` | key/value goal string | `('goal', '...')` |
| `dsa_sessions` | session rows | stage, mode, hints_revealed, **state_json** |
| `dsa_bank` | curated runnable problems | statement, aim, signature, **skeleton**, tests, hints, viva_questions |

The important design decision: **`dsa_problems` (what you tried) and `dsa_bank`
(what exists) are separate.** The bank is a *curated, fully runnable* problem
set — statement + C++ skeleton + stdin/expected tests + hints + viva questions,
all in one row. You can attempt something that isn't in the bank; you can only
be *guided* through something that is.

---

## 3. The state machine — 8 stages

```
   ┌──────┐  pick    ┌────────────┐  guess   ┌────────────┐  explain  ┌──────────┐
   │ pick │─────────►│ recognize  │─────────►│ understand │──────────►│ scaffold │
   └──────┘  (random │ (pattern   │          │ (paraphrase│           │ (hints,  │
                bank │  quiz)     │          │  no code)  │           │  1/action│
                row) └────────────┘          └────────────┘           └────┬─────┘
                                                                          │ submit
        mode=cold jumps pick ──────────────────────────────┐               │
        (skips recognize/understand/scaffold)              ▼               ▼
                                                    ┌──────────────────────────┐
   ┌────────┐   viva   ┌───────┐   finish  ┌──────┐ │  code                    │
   │  done  │◄─────────│ viva  │◄──────────│review│◄┤  compile+test+trace      │
   └────────┘          └───────┘           └──────┘ │  pass → review           │
                             ▲                      │  fail → stay in code     │
                             └───── (from review)   └──────────────────────────┘
```

Transition rules, straight from `advance()`:

| stage | accepted action | → stage | side effects |
|---|---|---|---|
| `pick` | *any* | `recognize` (or `code` if cold) | `_pick_problem` random from bank; writes `problem_id` |
| `recognize` | `guess` | `understand` | `log_pattern_quiz` → `dsa_quizzes` |
| `understand` | `explain` / `reveal_aim` | `scaffold` (or `code` if cold) | stores paraphrase; reveals `aim` |
| `scaffold` | `hint` | *stays* `scaffold` | `hints_revealed += 1`, capped at len(hints) |
| `code`/`scaffold`/`review` | `submit` | `review` if all pass else `code` | `sandbox.run_tests(trace=True)` |
| `review` | `viva` / `explain` | `viva` | returns `viva_questions[0]` |
| `viva` | `finish` | `done` | `log_viva` + `log_attempt` + `end()` |
| any | `end` | `done` | closes **without** logging an attempt |
| any | `status` | *stays* | returns `HELP_STAGE[stage]` |

Anything else → `Can't '{action}' at stage '{stage}'` + the help string for
that stage. **The state machine rejects invalid transitions rather than
guessing**, and every rejection tells the caller what *is* legal.

`state_json` is the side-channel that survives restarts — it holds
`problem_id`, `pattern_ok`, `paraphrase`, `last_code`, `last_result`. So a
session persists across a process restart: stage + state are both in SQLite.

---

## 4. The mastery math

```python
# dsa.py::_concept_stats
w        = 0.5 ** (age_days / 14)      # half-life: a 2-week-old attempt counts half
avg      = Σ(w·score) / Σ(w)           # recency-weighted mean quality
coverage = min(1.0, distinct_problems / 5)
mastery  = round(avg × coverage)       # ← the key line
overall  = mean(mastery over 12 concepts)
```

Three ideas fused there:

1. **Recency weighting** — `0.5^(age/14)` means you can't coast on an old good
   score; it decays.
2. **Coverage multiplier** — `min(1, distinct/5)` is the *"one lucky solve ≠
   mastery"* rule from the docstring. You need **5 distinct problems** in a
   concept before its weighted average counts at full value. Solve 1 problem at
   100 → mastery 20.
3. **Weak signals** — three independent detectors:
   - `avg < 60` → `"low attempt quality"`
   - `hints/attempt > 1.0` → `"hint dependent"`
   - `pass_rate < 50%` → `"low pass rate"`

Asymmetry worth keeping: `weakest` only considers **attempted** concepts
(`mastery < 60`); `strongest` requires `mastery >= 60`. Unattempted concepts
sit at 0 and are excluded from both — otherwise every untouched topic would
flood the "weakest" list.

---

## 5. Spaced repetition (`_update_review`)

```python
if passed and quality >= 0.6:                 # quality = score/100
    interval = 1            if reps == 0      # 1st pass  → 1 day
               3            if reps == 1      # 2nd pass  → 3 days
               else interval * ease           # then geometric
    reps  += 1
    ease += 0.1 - (5 - int(quality*5)) * 0.02 # score→SM-2 grade 0..5
else:
    interval, reps = 1, 0                     # hard reset
    ease -= 0.2                               # floor 1.3
next_review = now + max(1, interval) days
```

SM-2 with two deliberate departures:

- **Grade comes from the quality score**, not a 0-5 self-rating —
  `int(quality*5)` maps 0-100 → 0-5 automatically.
- **A pass with quality < 0.6 counts as a failure** — you can "pass" a problem
  at 40/100 and it still resets to 1 day.

`due_reviews()` does `WHERE next_review <= now`. Both sides are
`isoformat()` — **unlike the `memory.due_reminders()` bug, this one is
correct.**

---

## 6. Dependency graph + recommendation

```python
PREREQS = {"Hashing":["Arrays"], "Trees":["Recursion","Linked List"],
           "Graphs":["Trees","Recursion","Hashing"], "DP":["Recursion","Arrays"],
           "Tries":["Trees","Hashing"], ...}          # 11 of 12 concepts gated
READY_THRESHOLD = 50                                  # prereq mastery needed
```

`recommend_next()` is a **4-tier priority ladder**:

```
1. DUE REVIEWS           → retention beats acquisition
                           (recall, re-implement, explain, variant)
2. unlocked + unstarted  → breadth, in roadmap order, gated by prereq graph
3. weakest attempted     → depth, only if mastery < 60
4. blocked unstarted     → names the blocker: "you want DP but you aren't
                           ready: strengthen: Recursion (34/100). Do a
                           Recursion problem first."
5. fallback              → "All attempted concepts above 60 — go cold-solve
                           a hard problem."
```

Tier 4 is the nicest touch: instead of silently skipping a concept you can't
have yet, it **tells you the specific prerequisite and its current score**.

---

## 7. The sandbox

```
run_tests(code, tests, timeout_ms, memory_mb, trace)
  │
  ├─ tempfile.mkdtemp(prefix="jarvis_sandbox_")      ← fresh cwd per call
  ├─ if trace: write jarvis_trace.h, prepend #include
  ├─ g++ -std=c++17 -O2 -pipe -static -static-libgcc -static-libstdc++
  │       timeout 20s → {"compiled": False, "compile_error": ...}
  │
  └─ for each test:
        Popen(exe, cwd=ws, shell=False, stdin=PIPE)   ← never shell=True
        thread: _memory_watchdog → polls RSS of [proc, *children] every 50ms
        communicate(timeout=timeout_ms/1000)
        TimeoutExpired → _kill_tree (taskkill /F /T /PID) → tree kill
        result: {exit, stdout[-64KB], stderr[-64KB], time_ms, timeout,
                  memory_breached}
  finally: shutil.rmtree(workspace)
```

### 7.1 The tracing system

The best-engineered thing in the repo. `jarvis_trace.h` injects three macros:

```cpp
TRACE_STEP("slide")                      → {"step":"slide"}
TRACE_VAR("mid", lo+hi/2)                → {"var":{"mid":"3"}}
TRACE_ARRAY("a", a, n, "l,r,p", l, r, p) → {"array":{"name":"a","n":4,
                                              "v":[...],
                                              "ptr":[{"i":2,"n":"l"},...]}}
```

They emit `@TRACE@ {json}` on stderr; `parse_trace()` splits `@TRACE@` lines
from real stderr (so the program's own output survives), caps at 400 steps, and
the dashboard plays them back. **The result is a visualisation of the learner's
own execution**, not a canned animation. The header escaping (`_esc`) handles
`"` and `\` correctly, across `double`, `long long`, `int`, and `std::string`.

### 7.2 Honest limits (from the docstring)

> Enforced: wall timeout, memory cap via watchdog, tree kill, isolated cwd.
> Not enforced: raw CPU seconds, network syscalls.

The docstring is right about CPU and network — but it **overstates the memory
cap**: see defect D6.

---

## 8. The viva dossier — a prompt smuggled inside tool output

`viva_dossier()` returns not just data but **instructions to the LLM**:

```json
{
  "problem": {...},
  "user_code": "...",
  "test_results": {...},
  "execution_trace": [first 5, "…", last 5],
  "learner_profile": {
    "concept_mastery": 0, "attempts": 0, "pass_rate": 0,
    "avg_hints": 0, "weakest_concepts": [], "past_mistakes_this_concept": []
  },
  "instructions": "Generate an adaptive viva: 3-5 questions MAXIMUM,
     escalating. Q1: why this approach/pattern. Then probe the invariant or a
     complexity claim. Then target the learner's ACTUAL weak points … Challenge
     one specific line of user_code. Reject buzzwords: every answer that names
     a complexity must be asked 'why' once. Grade each answer 0-10, and finish
     with dsa_viva_grade…"
}
```

This is the right pattern for a small model: **put the pedagogy in the tool
result, not the system prompt.** The 3B model doesn't have to remember how to
run a viva — the tool hands it the script, personalised with the learner's
actual weak points and one line of their actual code to attack.

---

## 9. How DSA leaks into the rest of the app

| Integration | Where | What it does |
|---|---|---|
| Context injection | `jarvis_state._section_learning` | `"DSA: 0/100, 0 reviews due"` → **every** LLM prompt |
| Daily briefing | `memory.daily_briefing()` → `dsa.briefing_lines()` | overall, weakest, ⚠ due count, top recurring mistake, goal |
| Proactive nag | `event_bus._watch_dsa` → `STATE["dsa_due_reviews"]` | 0→N transition, 10:00-22:00 only, one toast |
| Rule engine | any `when_expr` using `dsa_due_reviews` / `dsa_problems_today` | LLM fires only on transition |
| Evening wrap | `scheduler._maybe_evening` | counts today's activity |
| Voice/chat | `skills/dsa.py` 16 tools | the whole loop is voice-drivable |
| Dashboard | 10 `/dsa/*` endpoints | `GET /dsa/session` returns stage + problem + skeleton + state |
| Benchmarks | `benchmarks.py` `dsa` category | golden tasks |

Because §9's first row injects learning state into *every* prompt, defect D1/D2
below (wrong mastery accounting) **degrades the context of every unrelated
command.**

---

## 10. Defects D1–D12

| # | Where | Defect |
|---|---|---|
| **D1** | `advance()` `finish` | **Passes `passed=True` unconditionally** to `log_attempt`, even when tests failed (`test_score=45`). → `pass_rate` inflated; the `"low pass rate"` weak signal can never fire from session-finished attempts |
| **D2** | `advance()` `finish` | **Two attempt rows per session** — `log_viva()` inserts one (score = viva%) *and then* `log_attempt()` inserts another (score = 85/45). Both call `_update_review`. Attempts double-count; mastery is skewed by the viva score |
| **D3** | `advance()` failure msg | `stdin={f0.get('stdout') is not None and ''}` always renders `stdin=`. `_run_once` **never records `stdin`** → the learner can't see which input failed |
| **D4** | `add_mistake` | `status = "recurring" if row["times_seen"] >= 1` — always true for an existing row → first duplicate immediately flagged `RECURRING`. Almost certainly meant `>= 2` |
| **D5** | `_concept_stats` | `pattern_score` is written to `dsa_attempts` but **never read** — write-only column. Recognition accuracy lives only in `dsa_quizzes` |
| **D6** | `sandbox._memory_watchdog` | **Sets a flag, never kills.** `kill.set()` is only read *after* `communicate()` returns. A process that blows the 256 MB cap but finishes inside the wall timeout runs to completion. It's a memory *detector*, not a cap |
| **D7** | `sandbox.run_tests` | Trace parsed from `results[0]["stderr"]` only — the other N−1 tests' traces are discarded |
| **D8** | `_match_concept` | Unknown concept → **silently returns `"Arrays"`**. A typo'd `"DPx"` becomes Arrays, and every subsequent query targets the wrong concept |
| **D9** | `seed_bank()` | **3 problems total.** `_pick_problem` does `ORDER BY RANDOM()` over 3 rows. The guided loop is a 3-problem carousel |
| **D10** | Cross-module | 3 independent connections + 3 independent locks, **no WAL, no `busy_timeout`** → cross-module `database is locked` is a matter of time (same root cause as the main DB's `InterfaceError`) |
| **D11** | `advance()` `submit` | `test_score` hardcoded 85/45 — ignores pass ratio, timing, and hints used |
| **D12** | `dsa_session._db` | Column migrations (`mode`, `pattern_score`) live only in `dsa._db`; `dsa_session` opens its own connection with **no migration path**. New columns added later would need a second, easily-missed migration |

---

## 11. Verdict

The DSA slice is the **most thoughtfully designed** part of this project. The
pedagogy (recognize → understand → scaffold → code → review → viva) is genuinely
good, the mastery formula is defensible, the recommendation ladder is smart,
and the tracer is elegant.

Its problems are **accounting** bugs — double-counted attempts, hardcoded
scores, an unenforced memory cap, a silently-wrong concept lookup — not design
flaws. Every one of D1–D12 is a small, localised fix.

**Highest-value fixes:** D1 + D2 (one call site), D8 (return `None` and let the
caller error), D6 (actually kill on the flag), D3 (record `stdin`).
