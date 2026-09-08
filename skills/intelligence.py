"""Phase 6 intelligence skills: benchmarks, project intelligence, JarvisState,
git->memory, and the dynamic viva dossier. Registered at import."""

import skills


def _bench_validate():
    import benchmarks
    v = benchmarks.validate()
    if not v["valid"]:
        return "Benchmark suite INVALID: " + "; ".join(v["problems"][:5])
    return f"Benchmark suite valid: {v['tasks']} golden tasks ready."


def _bench_run(mode="probe", category=""):
    import benchmarks
    r = benchmarks.run(mode=mode if mode in ("probe", "live") else "probe",
                       category=category or "")
    return r if isinstance(r, str) else str(r)[:4000]


def _bench_report():
    import benchmarks
    return benchmarks.report_text()


def _projects_scan():
    import projects
    r = projects.scan_index()
    idx = projects.get_index()
    lines = [f"Indexed {r['repos']} repo(s) under {len(r['roots'])} root(s)."]
    for p in idx["projects"][:10]:
        lines.append(f"- {p['name']} [{', '.join(p['languages']) or '?'}] "
                     f"branch={p['branch']} last={p['last_commit_ts'][:16] or '?'}")
    return "\n".join(lines)


def _project_report(name=""):
    import projects
    return projects.project_report(name)


def _what_was_i_working_on():
    import projects
    return projects.what_was_i_working_on()


def _state():
    import json as _json
    import jarvis_state
    return _json.dumps(jarvis_state.get_state(force=True), default=str)[:3000]


def _viva_dossier():
    import json as _json
    import dsa_session
    return _json.dumps(dsa_session.viva_dossier(), default=str)[:6000]


for name, desc, params, fn, risk in [
    ("benchmark_validate", "Sanity-check the JARVIS golden-task benchmark "
     "suite (no LLM, no side effects).", {}, _bench_validate, "read"),
    ("benchmark_run", "Run the JARVIS benchmark. mode: 'probe' = one LLM call "
     "per task, tool selection only, no execution (cheap, safe). 'live' = "
     "full agent runs, requires BENCH_LIVE=1. Optionally filter by category "
     "(memory|dsa|coding|devices|reasoning|safety).",
     {"mode": {"type": "string"}, "category": {"type": "string"}},
     _bench_run, "medium"),
    ("benchmark_report", "JARVIS reliability report: overall %, per-category, "
     "latency/tokens, most common failures.", {}, _bench_report, "read"),
    ("projects_scan", "Discover and index git repositories in the configured "
     "project roots (languages, branch, status, commits, tests, TODOs).",
     {}, _projects_scan, "low"),
    ("project_report", "Detailed report for one indexed project (or all).",
     {"name": {"type": "string"}}, _project_report, "read"),
    ("what_was_i_working_on", "Reconstruct the user's recent development work "
     "from session journal + git commits + project index.", {},
     _what_was_i_working_on, "read"),
    ("jarvis_state", "Canonical live state snapshot: user activity/mode, "
     "session, devices, active project, goals, DSA learning, pending items.",
     {}, _state, "read"),
    ("dsa_viva_dossier", "Full evidence bundle for the CURRENT DSA session "
     "(problem, user code, execution trace, test results, learner weaknesses, "
     "past mistakes). Use it to generate a personalized adaptive viva instead "
     "of generic questions.", {}, _viva_dossier, "read"),
]:
    skills.register(name, desc, params, fn, risk=risk)
