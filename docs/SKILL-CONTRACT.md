# Deep Dive — `skills/` and the Plugin Contract

**Files:** `skills/__init__.py` · `tools_schema.py` (registry + loader) · 7 skill modules
**Audit date:** 2026-10-27

---

## 1. The contract, as written

```python
# skills/my_skill.py
import skills

skills.register(
    name,           # str, must be globally unique
    description,    # str — shown to the LLM ("[risk: X]" suffix appended)
    params,         # {arg: {"type": "string"|"integer"|"number"|"boolean"
                    #        |"object"|"array", "required": bool}}
    handler,        # callable, invoked as handler(**args)
    risk="medium",  # read | low | medium | high | critical
)
```

That is the **entire** contract — no base class, no decorator, no registry file
to edit. Drop the file in `skills/`, restart.

---

## 2. The exact load sequence

Order matters.

```
1. import tools_schema
     ├─ TOOLS   = [50 core tool dicts]
     ├─ _REGISTRY = {name: handler}         ← core handlers bound here
     ├─ RISK_LEVELS pre-populated by permissions.py
     └─ L362:  skills_pkg.set_sink(register_skill_tool)   ← THE SINK IS ARMED

2. runner.main()
     └─ tools_schema.load_all_skills()
          └─ skills.load_skills()
               └─ pkgutil.iter_modules(skills/__path__)   # skips names starting "_"
                    └─ importlib.import_module("skills.X")
                         └─ module body executes at import
                              └─ skills.register(...)  × N
                                   └─ _TOOL_SINK(...)   = register_skill_tool
                                        ├─ TOOLS.append({...})
                                        ├─ _REGISTRY[name] = handler
                                        └─ permissions.RISK_LEVELS[name] = risk

3. Every subsequent LLM call
     └─ tools_schema.to_openai_schema()  ← reads the now-complete TOOLS
```

**Failure isolation** is handled correctly: `load_skills()` wraps each module in
`try/except` and prints `[skills] failed to load 'X': ...`, so one broken skill
degrades the toolset instead of killing startup.

Measured result:

```
skills loaded: browser, clipboard, coding, dsa, intelligence, web, windows
tool count:    95     (50 core + 45 skill)
```

### 2.1 Dependency inversion

```
tools_schema ──set_sink──► skills.__init__ ◄──import── skills/browser, dsa, …
     │                          ▲
     └──load_all_skills() ──────┘
```

Skills never import `tools_schema`. `tools_schema` pushes its registrar into
the `skills` package. This keeps `skills/*` import-light and testable in
isolation.

---

## 3. Two registration styles in the codebase

**Style A — inline at import** (`browser`, `clipboard`, `coding`, `web`,
`windows`):

```python
def _open(url: str) -> str: ...
skills.register("web_open", "Open a URL...", {"url": {...}}, _open, risk="low")
```

**Style B — table-driven** (`dsa`, `intelligence`):

```python
TOOLS = [dict(name="dsa_profile", ..., handler=None, risk="low"), ...]
_HANDLERS = {"dsa_profile": _profile, ...}
for t in TOOLS:
    skills.register(t["name"], t["description"], t["params"],
                    _HANDLERS[t["name"]], risk=t["risk"])
```

`dsa` uses *both*: the `TOOLS`-list loop for its classic tools, plus a separate
`for name, desc, params, fn, risk in [...]` tuple loop for the session/sandbox
tools. `intelligence` uses only the tuple style.

Style B exists so `handler=None` placeholders can sit in a declarative table —
but it creates **two sources of truth** (`TOOLS` entries and `_HANDLERS` dict)
that must stay keyed identically. A typo in either → `KeyError` at import →
the whole `dsa` skill fails to load (caught and printed, 16 tools silently
missing).

---

## 4. The central defect: `required` declared 10×, survives 0×

Measured directly against the live registry:

```
declared required=True in skills/*.py : 10
tools whose schema actually lists required : 0

browser_open  declared {"url": required}
            →  {"properties": {"url": {"type": "string"}}, "required": []}

web_fetch     declared {"url": required, "max_chars": optional}
            →  {"properties": {...}, "required": []}
```

Two lines are responsible:

```python
# tools_schema.py:~356 — register_skill_tool KEEPS ONLY "type"
TOOLS.append({... "params": {k: {"type": v["type"]} for k, v in params.items()}})

# tools_schema.py:~378 — to_openai_schema HARDCODES empty
"required": [],
```

So `skills/web.py`, `skills/browser.py`, `skills/windows.py`,
`skills/clipboard.py` all **wrote the contract correctly** and the registry
discards it. Every skill author already agreed to the protocol; the framework
broke its own promise.

Combined with the ~30 core tools that have required Python parameters, this is
the **single highest-leverage line in the project**: compute `required` from
`inspect.signature(handler)` (or honour the declared flag) and the entire
`"Bad arguments: missing 1 required positional argument: 'fire_at'"` error
class disappears.

Note that the same line also drops any `"desc"` key a skill declares — so
per-parameter hint text never reaches the model either.

---

## 5. Per-skill inventory

| skill | tools | risk ceiling | what it does | gotcha |
|---|---|---|---|---|
| `browser` | 6 | `medium` | Playwright, **persistent Chromium profile** (logins survive restarts), DOM-level click/fill/scrape | module-level `_page` + one `threading.Lock`; **`_error` is sticky** — once launch fails, *every* later call re-raises the cached error forever, even after you fix the install |
| `clipboard` | 2 | `low` | `pyperclip` read/copy | `clipboard_read` risk `read` |
| `coding` | 6 | `medium` | git status/diff/log, `git_checkpoint`, `run_tests`, `checkpoint_and_test` | **`git add -A && git commit --no-verify`** as the "checkpoint" — commits *everything* with hooks bypassed. `DEFAULT_REPO = os.getcwd()` frozen at **import time** |
| `dsa` | 16 | `medium` | the whole learning loop + sandbox | two registration loops (§3) |
| `intelligence` | 8 | `read`/`medium` | benchmarks, project index, `jarvis_state`, `viva_dossier` | side-effect guards live inside `benchmarks.run`, not the skill |
| `web` | 4 | `read` | `web_open`/`web_search` via `webbrowser`, `web_weather` via wttr.in, `web_fetch` via urllib | see §6 — the two most-used tools return nothing |
| `windows` | 4 | `medium` | pygetwindow list/focus/`_layout` snapping | `_layout` calls `getActiveWindow().screenWidth` → raises if no active window |

---

## 6. Two contract gaps that matter in practice

### 6.1 `web_search` returns no data

```python
def _search(query: str) -> str:
    webbrowser.open(f"https://duckduckgo.com/?q={quote(query)}")
    return f"Searched the web for: {query}"   # ← the model gets a receipt, not results
```

`web_open` likewise returns `"Opened {url}"` after opening the **user's default
browser**. Meanwhile the observed plans in the DB look like:

```
[plan] 1. web_search query="DSA practice platform"
       2. web_open url=...
       3. web_search "DSA pattern recognition accuracy report" ...
```

The model believes it searched. It received a string confirming it searched. It
has **zero new information** and will happily "search" three more times.

Only `web_fetch` returns content — and it is the one tool with
`guard.filter_untrusted` wired in, which is correct and badly underused.

There are also **two overlapping browser tools**: `web_open` (user's browser,
no scraping possible) and `browser_open` (agent's Chromium, scrappable). A
model that picks the wrong one gets an unusable result.

**A tool that reports success without delivering data is worse than no tool** —
it consumes a step of the 30-step budget and inflates the model's confidence.

### 6.2 `skills.register` fails silently if the sink isn't armed

```python
def register(...):
    if _TOOL_SINK:          # ← no else, no warning
        _TOOL_SINK(...)
```

If any skill module is ever imported *before* `tools_schema` (a test file, a
`python -c`, a reordering in `runner`), registration vanishes with **no error
and no log** — the tool simply does not exist. Combined with the `try/except`
in `load_skills()`, there are two places where a skill can disappear silently.

---

## 7. Other contract gaps

| Gap | Consequence |
|---|---|
| No name-collision check | `TOOLS.append` is unconditional → a skill redefining a core name **shadows** it in `_REGISTRY` *and* duplicates it in the schema |
| No schema↔signature validation | a `params` key with no matching handler arg → `TypeError` at call time → `"Bad arguments"`; a handler arg not in `params` → invisible to the LLM |
| `risk` unvalidated | `risk="high-ish"` accepted; `permissions._RISK_ORDER.get(risk, 2)` silently treats it as **medium** |
| Default risk = `"medium"` | a skill that omits `risk` gets `medium`, which under `coding`/`meeting` mode (`min_risk: medium`) **requires approval** — surprising friction |
| Params keep only `type` | `required` **and** `desc` are both dropped (see §4) |
| Risk annotations are appended to descriptions | `[risk: X]` in the description is advisory only — the model cannot act on it, and an untrusted description could lie about it |

---

## 8. Adding a skill safely today

```python
# skills/foo.py
import skills

def _do_thing(x: str, n: int = 3) -> str:
    return f"did {x} {n} times"

skills.register(
    "foo_do_thing",
    "Do the thing. Explains itself to the model.",
    {"x": {"type": "string", "required": True},      # ← DECLARED but DROPPED
     "n": {"type": "integer", "required": False}},   #    by the registry
    _do_thing,
    risk="low",                                       # ← always pass explicitly
)
```

Then verify with:

```
.venv\Scripts\python.exe -c "import tools_schema; \
  tools_schema.load_all_skills(); print(len(tools_schema.TOOLS))"
```

**because there is no other feedback channel.**

---

## 9. Recommended fixes

| # | Fix | Where |
|---|---|---|
| S1 | Emit real `required` — honour the declared flag, or compute from `inspect.signature` | `register_skill_tool`, `to_openai_schema` |
| S2 | Emit `desc` as the parameter's `description` field in the schema | same |
| S3 | Warn (not swallow) when `_TOOL_SINK` is `None` | `skills.register` |
| S4 | Reject duplicate tool names at registration | `register_skill_tool` |
| S5 | Make `web_search` return results (or delete it and let `web_fetch` handle search URLs) | `skills/web.py` |
| S6 | Unify `web_open` and `browser_open`, or document the split in both descriptions | `skills/web.py`, `skills/browser.py` |
| S7 | Reset `_error` on a retry instead of caching it forever | `skills/browser._ensure` |
| S8 | Validate `risk` against the known set | `skills.register` |
| S9 | Make `coding.DEFAULT_REPO` resolve at call time, not import time | `skills/coding.py` |
| S10 | Narrow `_checkpoint` from `git add -A` to explicit paths, drop `--no-verify` | `skills/coding.py` |
