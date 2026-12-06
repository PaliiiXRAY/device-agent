"""Coding skill: git-aware repository operations with checkpoint safety.
Every mutating operation takes a checkpoint (git stash-based snapshot) first
so autonomous fixes can be rolled back."""

import subprocess

import skills

DEFAULT_REPO = __import__("os").getcwd()


def _git(args: list[str], repo: str) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                       text=True, timeout=60)
    return (p.stdout + p.stderr).strip() or "(no output)"


def _checkpoint(repo: str) -> str:
    """Snapshot current work: WIP changes are committed to a checkpoint ref."""
    _git(["add", "-A"], repo)
    out = _git(["commit", "-m", "jarvis checkpoint (auto)", "--no-verify"], repo)
    return out if "nothing to commit" not in out else "working tree clean"


def _status(repo: str = DEFAULT_REPO) -> str:
    return _git(["status", "--short", "--branch"], repo)


def _diff(repo: str = DEFAULT_REPO) -> str:
    return _git(["diff", "HEAD", "--stat"], repo)[:3000] or "(no changes)"


_SAFE_TEST_RUNNERS = (
    ["pytest"], ["python", "-m", "pytest"], ["python", "-m", "unittest"],
    ["python3", "-m", "pytest"], ["python3", "-m", "unittest"],
    ["npm", "test"], ["cargo", "test"], ["go", "test"], ["ctest"],
)


def _run_tests(repo: str = DEFAULT_REPO, cmd: str = "python -m pytest -x -q") -> str:
    import shlex
    import sys
    if any(ch in cmd for ch in (";", "&&", "||", "|", "`", "$", ">", "<", "\n")):
        return "Refused: shell metacharacters are not allowed in run_tests."
    parts = shlex.split(cmd)
    if not any(parts[:len(pfx)] == pfx for pfx in _SAFE_TEST_RUNNERS):
        return ("Refused: run_tests only allows pytest, unittest, npm test, "
                "cargo test, go test, or ctest.")
    if parts and parts[0] in ("python", "python3"):
        parts[0] = sys.executable
    p = subprocess.run(parts, cwd=repo, capture_output=True, text=True,
                       timeout=600)
    tail = (p.stdout + p.stderr)[-2500:]
    return f"exit={p.returncode}\n{tail}"


def _checkpoint_and_run(repo: str = DEFAULT_REPO, cmd: str = "python -m pytest -x -q") -> str:
    """Safety pattern for autonomous fixes: snapshot, then run."""
    cp = _checkpoint(repo)
    return f"checkpoint: {cp}\n" + _run_tests(repo, cmd)


def _log(n: int = 10, repo: str = DEFAULT_REPO) -> str:
    return _git(["log", "--oneline", f"-{n}"], repo)


skills.register("git_status", "Show git status of a repository.",
                {"repo": {"type": "string"}}, _status, risk="read")
skills.register("git_diff", "Show a summary of uncommitted changes.",
                {"repo": {"type": "string"}}, _diff, risk="read")
skills.register("git_log", "Show recent commit history.",
                {"n": {"type": "integer"}, "repo": {"type": "string"}}, _log, risk="read")
skills.register("git_checkpoint", "Snapshot all current changes into an auto-commit "
                "so later work can be rolled back.",
                {"repo": {"type": "string"}}, _checkpoint, risk="medium")
skills.register("run_tests", "Run the project's test suite (default: pytest).",
                {"repo": {"type": "string"}, "cmd": {"type": "string"}},
                _run_tests, risk="medium")
skills.register("checkpoint_and_test", "Take a git checkpoint, then run tests — "
                "the safe entry point before autonomous code changes.",
                {"repo": {"type": "string"}, "cmd": {"type": "string"}},
                _checkpoint_and_run, risk="medium")
