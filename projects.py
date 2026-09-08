"""Project Intelligence: discover repositories under configured roots and keep
a lightweight index (languages, key files, git branch/status/commits, last
activity, TODOs, test config). Feeds JarvisState's workspace section and makes
"what was I working on?" genuinely answerable.

Git -> memory: `log_git_activity` writes commits into the session journal so a
development timeline (session events + commits + test runs) is reconstructable
from memory alone.

Roots come from JARVIS_PROJECT_ROOTS (comma/semicolon separated); default is
the user's home + Documents + Desktop, scanned one level deep.
"""

import json
import os
import re
import sqlite3
import subprocess
import threading
from datetime import datetime

import config
import memory

_conn = None
_lock = threading.Lock()
_MAX_DEPTH = 2          # directory levels below a root
_MAX_FILE_READ = 40000  # bytes when sniffing languages
_SCAN_TIMEOUT_S = 120
TEST_MARKERS = ["pytest.ini", "tests", "test", "__tests__"]


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS projects(
            path TEXT PRIMARY KEY, name TEXT, languages TEXT,
            branch TEXT, dirty INTEGER, last_commit TEXT, last_commit_ts TEXT,
            last_activity TEXT, has_tests INTEGER, todos INTEGER,
            indexed_at TEXT);
        """)
        _conn.commit()
    return _conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def project_roots() -> list[str]:
    raw = os.getenv("JARVIS_PROJECT_ROOTS", "")
    roots = [r for r in re.split(r"[;,]", raw) if r.strip()]
    if not roots:
        home = os.path.expanduser("~")
        roots = [home, os.path.join(home, "Documents"), os.path.join(home, "Desktop")]
    return [os.path.abspath(r) for r in roots if os.path.isdir(r)]


def _git(path: str, args: list[str]) -> str | None:
    try:
        p = subprocess.run(["git", "-C", path, *args], capture_output=True,
                           text=True, timeout=20)
        if p.returncode != 0:
            return None
        return p.stdout.strip()
    except Exception:
        return None


def _is_git_repo(path: str) -> bool:
    return _git(path, ["rev-parse", "--is-inside-work-tree"]) == "true"


def _detect_languages(path: str) -> list[str]:
    found = set()
    try:
        entries = os.listdir(path)[:200]
    except OSError:
        return []
    exts = {os.path.splitext(e)[1].lower() for e in entries if os.path.isfile(os.path.join(path, e))}
    names = {e.lower() for e in entries}
    if ".py" in exts or "requirements.txt" in names or "pyproject.toml" in names:
        found.add("Python")
    if "package.json" in names:
        found.add("Node")
        try:
            with open(os.path.join(path, "package.json"), encoding="utf-8", errors="ignore") as f:
                data = f.read(_MAX_FILE_READ)
            if '"react"' in data:
                found.add("React")
        except OSError:
            pass
    if {".js", ".mjs"} & exts:
        found.add("JavaScript")
    if ".ts" in exts:
        found.add("TypeScript")
    if {".cpp", ".cc", ".h", ".hpp"} & exts or "CMakeLists.txt" in names:
        found.add("C++")
    if ".java" in exts:
        found.add("Java")
    if ".cs" in exts:
        found.add("C#")
    if "requirements.txt" in names and os.path.getsize(
            os.path.join(path, "requirements.txt")) < _MAX_FILE_READ:
        try:
            with open(os.path.join(path, "requirements.txt"), encoding="utf-8", errors="ignore") as f:
                if "fastapi" in f.read().lower():
                    found.add("FastAPI")
        except OSError:
            pass
    return sorted(found)


def _count_todos(path: str) -> int:
    """TODO/FIXME count in top-level source files (cheap heuristic)."""
    n = 0
    pat = re.compile(r"\b(TODO|FIXME)\b")
    try:
        for e in os.listdir(path):
            if not e.lower().endswith((".py", ".js", ".ts", ".cpp", ".h", ".md", ".java")):
                continue
            fp = os.path.join(path, e)
            if os.path.getsize(fp) > 200_000:
                continue
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    n += len(pat.findall(f.read(200_000)))
            except OSError:
                pass
    except OSError:
        pass
    return n


def _index_repo(path: str) -> dict | None:
    name = os.path.basename(path)
    branch = _git(path, ["rev-parse", "--abbrev-ref", "HEAD"]) or "?"
    status = _git(path, ["status", "--porcelain"]) or ""
    last_commit = _git(path, ["log", "-1", "--pretty=%s"]) or ""
    last_commit_ts = _git(path, ["log", "-1", "--pretty=%ci"]) or ""
    commit_count = _git(path, ["rev-list", "--count", "HEAD"]) or "0"
    try:
        entries = set(os.listdir(path))
    except OSError:
        entries = set()
    has_tests = int(bool(entries & set(TEST_MARKERS))
                    or any(e.lower().startswith("test") for e in entries))
    langs = _detect_languages(path)
    todos = _count_todos(path)
    row = {"path": path, "name": name, "languages": json.dumps(langs),
           "branch": branch, "dirty": 1 if status.strip() else 0,
           "last_commit": last_commit[:300], "last_commit_ts": last_commit_ts[:32],
           "last_activity": max([last_commit_ts[:19], _mtime(path)] or [""]),
           "has_tests": has_tests, "todos": todos, "indexed_at": _now()}
    vals = (row["path"], row["name"], row["languages"], row["branch"],
            row["dirty"], row["last_commit"], row["last_commit_ts"],
            row["last_activity"], row["has_tests"], row["todos"],
            row["indexed_at"])
    with _lock:
        _db().execute(
            "INSERT INTO projects(path,name,languages,branch,dirty,last_commit,"
            "last_commit_ts,last_activity,has_tests,todos,indexed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET name=?, languages=?, branch=?, "
            "dirty=?, last_commit=?, last_commit_ts=?, last_activity=?, "
            "has_tests=?, todos=?, indexed_at=?",
            vals + vals[1:])
        _conn.commit()
    return row


def _mtime(path: str) -> str:
    try:
        return datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
    except OSError:
        return ""


def scan_index() -> dict:
    """Discover repos under roots and (re)index them. Returns summary."""
    repos, roots = [], project_roots()
    t0 = datetime.now()
    for root in roots:
        try:
            for entry in os.listdir(root):
                p = os.path.join(root, entry)
                if not os.path.isdir(p) or entry.startswith(".") \
                        or entry in ("node_modules", "__pycache__", "venv", ".venv"):
                    continue
                if _is_git_repo(p):
                    if _index_repo(p):
                        repos.append(p)
                elif _MAX_DEPTH >= 2:
                    # one more level down for workspace-style folders
                    try:
                        for sub in os.listdir(p):
                            sp = os.path.join(p, sub)
                            if os.path.isdir(sp) and not sub.startswith(".") \
                                    and sub not in ("node_modules", "__pycache__",
                                                    "venv", ".venv") \
                                    and _is_git_repo(sp):
                                if _index_repo(sp):
                                    repos.append(sp)
                    except OSError:
                        pass
        except OSError:
            continue
    n = len(repos)
    memory.log_activity("projects_scan", f"{n} repo(s) indexed in "
                        f"{(datetime.now() - t0).total_seconds():.1f}s")
    return {"repos": n, "roots": roots}


def get_index() -> dict:
    rows = [dict(r) for r in _db().execute(
        "SELECT * FROM projects ORDER BY last_commit_ts DESC").fetchall()]
    for r in rows:
        r["languages"] = json.loads(r["languages"] or "[]")
    return {"projects": rows, "indexed_at": (rows[0]["indexed_at"] if rows else None)}


def project_report(name_or_path: str = "") -> str:
    idx = get_index()
    projs = idx["projects"]
    if not projs:
        return "No projects indexed yet. Say 'scan my projects'."
    q = (name_or_path or "").lower()
    picked = ([p for p in projs if q and (q in p["name"].lower()
                                          or q in p["path"].lower())] or projs)[:6]
    lines = []
    for p in picked:
        langs = ", ".join(p["languages"]) or "?"
        lines.append(f"{p['name']} [{langs}] branch={p['branch']}"
                     + (" (uncommitted changes)" if p["dirty"] else "")
                     + f"\n  last commit: {p['last_commit'] or '—'} ({p['last_commit_ts'][:16] or '?'})"
                     + f"\n  tests: {'✓ present' if p['has_tests'] else '✗ none'} · "
                       f"TODOs: {p['todos']} · indexed {p['indexed_at'][:16]}")
    return "\n".join(lines)


def match_foreground(index: dict, fg_window: str) -> str | None:
    """Guess the active project from the foreground window title (VS Code etc.
    put the folder name in the title)."""
    if not fg_window:
        return None
    for p in index.get("projects", []):
        if p["name"].lower() in fg_window.lower():
            return f"{p['name']} (branch {p['branch']})"
    return None


# ---------- git -> memory ----------
def log_git_activity(repo: str = "", max_commits: int = 5) -> str:
    """Write recent commits into the session journal (git -> memory bridge)."""
    if not repo:
        idx = get_index()
        projs = idx["projects"]
        if not projs:
            return "No projects indexed."
        repo = projs[0]["path"]
    if not _is_git_repo(repo):
        return f"Not a git repo: {repo}"
    out = _git(repo, ["log", f"-{max_commits}",
                      "--pretty=%h|%ci|%s"]) or ""
    name = os.path.basename(repo)
    sess = memory.current_session()
    n = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            sha, ts, msg = line.split("|", 2)
        except ValueError:
            continue
        if sess:
            memory.log_session_event(sess["id"], f"[{name}] commit {sha}: {msg}")
        memory.log_activity("git_commit", f"[{name}] {sha} {msg}")
        memory.add_fact(f"In project {name}, commit {sha} ({ts[:16]}): {msg}",
                        tags=f"git,{name}", source="git")
        n += 1
    return f"Recorded {n} commit(s) from {name} into memory."


def what_was_i_working_on() -> str:
    """Compose session events + recent git activity + project state."""
    parts = []
    sess = memory.current_session()
    if sess and sess["events"]:
        parts.append("This session: " + "; ".join(
            e["text"][:100] for e in sess["events"][-5:]))
    else:
        last = memory.last_finished_session()
        if last:
            parts.append(f"Last session (ended {last['ended'][:16]}): "
                         + "; ".join(e["text"][:100] for e in last["events"][-5:]))
    commits = [f for f in memory.all_facts() if "git," in (f["tags"] or "")][:5]
    if commits:
        parts.append("Recent commits: " + "; ".join(
            c["content"][:100] for c in commits))
    idx = get_index()
    if idx["projects"]:
        p = idx["projects"][0]
        parts.append(f"Most recent project: {p['name']} on {p['branch']}"
                     + (" with uncommitted changes" if p["dirty"] else "")
                     + f" — last commit {p['last_commit'][:80]}")
    return "\n".join(parts) or "No recent work found."
