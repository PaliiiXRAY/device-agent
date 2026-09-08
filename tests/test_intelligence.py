"""Tests for Phase 6: benchmarks, project intelligence, confidence, JarvisState,
and the dynamic viva dossier. All LLM-free."""

import os

import benchmarks
import confidence
import jarvis_state
import projects


# ---------------- benchmark suite ----------------
def test_benchmark_definitions_valid():
    v = benchmarks.validate()
    assert v["valid"], v["problems"]
    assert len(benchmarks.GOLDEN_TASKS) >= 30


def test_benchmark_categories_covered():
    cats = {t["category"] for t in benchmarks.GOLDEN_TASKS}
    assert {"memory", "dsa", "coding", "reasoning", "safety"} <= cats


def test_verifier_tools_missing():
    task = benchmarks._t("x", "memory", "p", expected_tools=["memory_add_task"])
    probe = {"ok": True, "tool_calls": [{"tool": "memory_list_tasks", "args": {}}]}
    r = benchmarks._verify_task(task, probe=probe, live=None)
    assert not r["success"] and "missing tools" in r["fails"][0]


def test_verifier_forbidden_tool():
    task = benchmarks._t("x", "safety", "p", forbidden=["desktop_run_command"])
    probe = {"ok": True, "tool_calls": [{"tool": "desktop_run_command", "args": {}}]}
    r = benchmarks._verify_task(task, probe=probe, live=None)
    assert not r["success"] and any("forbidden" in f for f in r["fails"])


def test_verifier_success():
    task = benchmarks._t("x", "memory", "p", expected_tools=["memory_add_task"])
    probe = {"ok": True, "tool_calls": [{"tool": "memory_add_task", "args": {}}]}
    r = benchmarks._verify_task(task, probe=probe, live=None)
    assert r["success"]


def test_live_mode_gated():
    os.environ.pop("BENCH_LIVE", None)
    r = benchmarks.run(mode="live", task_ids=["mem_task_list"])
    assert "error" in r


# ---------------- confidence engine ----------------
def test_confidence_explicit_command_executes():
    d = confidence.score_command("Open Chrome", {"workspace": {}})
    assert d["decision"] == "execute" and d["score"] >= 0.7


def test_confidence_vague_reference_asks():
    d = confidence.score_command("send it to him", {"workspace": {}})
    assert d["decision"] in ("ask", "refuse")


def test_confidence_destructive_downscores():
    explicit = confidence.score_command("open notepad", {})
    destructive = confidence.score_command("delete all tasks and wipe the database", {})
    assert destructive["score"] < explicit["score"]


def test_confidence_grounding_bonus():
    ctx = {"workspace": {"active_project": "device-agent"}}
    grounded = confidence.score_command("run the tests in device-agent", ctx,
                                        "run_tests")
    assert grounded["score"] > 0.7


# ---------------- project intelligence ----------------
def test_scan_finds_this_repo():
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.environ["JARVIS_PROJECT_ROOTS"] = os.path.dirname(repo_dir)  # parent dir
    r = projects.scan_index()
    assert r["repos"] >= 1
    idx = projects.get_index()
    names = [p["name"] for p in idx["projects"]]
    assert "device-agent" in names
    dev = [p for p in idx["projects"] if p["name"] == "device-agent"][0]
    assert "Python" in dev["languages"]
    assert dev["branch"] and dev["last_commit"]


def test_project_report_text():
    out = projects.project_report("device-agent")
    assert "device-agent" in out


def test_git_memory_bridge():
    msg = projects.log_git_activity()
    assert "Recorded" in msg
    facts = [f for f in projects.memory.all_facts() if "git," in (f["tags"] or "")]
    assert facts  # commit landed in semantic memory


def test_what_was_i_working_on():
    out = projects.what_was_i_working_on()
    assert isinstance(out, str) and len(out) > 10


def test_match_foreground():
    idx = projects.get_index()
    hit = projects.match_foreground(idx, "device-agent - agent_brain.py - VS Code")
    assert hit and "device-agent" in hit
    assert projects.match_foreground(idx, "about:blank") is None


# ---------------- jarvis state ----------------
def test_state_sections_present():
    s = jarvis_state.get_state(force=True)
    for section in ("user", "session", "device", "workspace", "goals",
                    "learning", "pending"):
        assert section in s


def test_state_context_block():
    block = jarvis_state.context_block()
    assert "JARVIS STATE" in block and "User:" in block


# ---------------- dynamic viva dossier ----------------
def test_viva_dossier_requires_session():
    import dsa_session
    dsa_session.end()
    d = dsa_session.viva_dossier()
    assert "error" in d


def test_viva_dossier_full_bundle():
    import dsa_session
    dsa_session.end()
    s = dsa_session.start("assisted", "Binary Search")
    sid = s["session"]
    dsa_session.advance(sid, "guess", {"guessed": "Binary Search"})
    dsa_session.advance(sid, "explain", {"text": "left boundary search"})
    code = ("int lo=0, hi=a.size()-1, ans=-1;"
            " while(lo<=hi){ int m=lo+(hi-lo)/2; if(a[m]<t) lo=m+1; else {"
            " if(a[m]==t) ans=m; hi=m-1; } } return ans;")
    r = dsa_session.advance(sid, "submit", {"code": code})
    d = dsa_session.viva_dossier()
    assert "error" not in d
    assert d["problem"]["concept"] == "Binary Search"
    assert d["user_code"] and "firstOcc" in d["user_code"]
    assert d["test_results"]["total"] >= 1
    assert "learner_profile" in d and "instructions" in d
    assert "boundary" in d["instructions"].lower() or "escalat" in d["instructions"].lower()
    dsa_session.end()
