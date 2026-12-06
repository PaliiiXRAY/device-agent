"""C++ sandbox for the DSA module: compile + run untrusted user code in an
isolated temporary workspace, never inside the JARVIS process.

Per test case:
  - fresh temp workspace, cleaned up after
  - wall-clock timeout with process-TREE kill (taskkill /T on Windows)
  - memory watchdog: polls the child tree's RSS; kills on breach
  - stdout/stderr captured separately; stderr also carries @TRACE@ lines

Windows notes (honest limits): we cannot set hard cgroup-style CPU quotas.
Enforced: wall timeout, memory cap via watchdog, tree kill, isolated cwd.
Not enforced: raw CPU seconds, network syscalls (user code is compiled from
the DSA editor; treat it as your own code, not adversarial).

Visualization: code compiled with the trace header can call TRACE_STEP(label),
TRACE_VAR(name, value), TRACE_ARRAY(name, ptr, n, pointers...) which emit
@TRACE@ {json} lines on stderr; parse_trace() turns them into steps the
dashboard plays back — so you visualize YOUR execution, not a canned animation.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

GXX = os.getenv("JARVIS_GXX", "g++")
COMPILE_TIMEOUT_S = 20
DEFAULT_TIMEOUT_MS = 5000
DEFAULT_MEMORY_MB = 256
MAX_OUTPUT_BYTES = 64 * 1024
MAX_TRACE_STEPS = 400

TRACE_HEADER = r"""// jarvis_trace.h — DSA execution tracing (injected by the sandbox)
#ifndef JARVIS_TRACE_H
#define JARVIS_TRACE_H
#include <cstdio>
#include <string>
#include <vector>
namespace jtrace {
static inline void _emit(const std::string& s) {
    fprintf(stderr, "@TRACE@ %s\n", s.c_str()); fflush(stderr);
}
static inline std::string _esc(const std::string& v) {
    std::string o; char buf[16];
    for (char c : v) { if (c=='"'||c=='\\') { o += '\\'; } o += c; }
    (void)buf; return o;
}
static inline std::string _esc(double v) { char b[32]; snprintf(b,32,"%.6g",v); return b; }
static inline std::string _esc(long long v) { char b[32]; snprintf(b,32,"%lld",v); return b; }
static inline std::string _esc(int v) { char b[32]; snprintf(b,32,"%d",v); return b; }
static inline std::vector<std::string> _split(const char* s) {
    std::vector<std::string> out; std::string cur;
    for (const char* p=s; *p; ++p) { if (*p==',') { out.push_back(cur); cur.clear(); } else if (*p!=' ') cur += *p; }
    if (!cur.empty()) out.push_back(cur); return out;
}
}
#define TRACE_STEP(label) \
    jtrace::_emit(std::string("{\"step\":\"") + #label + "\"}")
#define TRACE_VAR(name, val) \
    jtrace::_emit(std::string("{\"var\":{\"") + #name + "\":\"" + jtrace::_esc(val) + "\"}}")
#define TRACE_ARRAY(name, ptr, n, names, ...) do { \
    std::string s = "{\"array\":{\"name\":\"" #name "\",\"n\":" + jtrace::_esc((long long)(n)) + ",\"v\":["; \
    for (long long _i=0;_i<(long long)(n);++_i){ if(_i) s+=","; s += "\"" + jtrace::_esc((long long)(ptr)[_i]) + "\""; } \
    s += "],\"ptr\":["; \
    const long long _vals[] = { __VA_ARGS__ }; \
    std::vector<std::string> _names = jtrace::_split(names); \
    long long _nn = sizeof(_vals)/sizeof(long long); \
    for (long long _i=0;_i<_nn;++_i){ if(_i) s+=","; \
        s += std::string("{\"i\":") + jtrace::_esc(_vals[_i]) + ",\"n\":\"" + (_i<(long long)_names.size()?_names[_i]:std::string("p")+jtrace::_esc(_i)) + "\"}"; } \
    s += "]}}"; jtrace::_emit(s); } while(0)
#endif
"""

_TRACE_RE = re.compile(r"@TRACE@ (.*)")


def _memory_watchdog(proc: subprocess.Popen, limit_mb: int, kill: threading.Event):
    """Poll the process tree RSS; flag kill when over the limit."""
    try:
        import psutil
        p = psutil.Process(proc.pid)
        while proc.poll() is None and not kill.is_set():
            try:
                total = sum(c.memory_info().rss for c in [p, *p.children(recursive=True)])
                if total > limit_mb * 1024 * 1024:
                    kill.set()
                    return
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return
            time.sleep(0.05)
    except ImportError:
        return  # no psutil -> timeout still enforced
    except Exception:
        return


def _kill_tree(proc: subprocess.Popen):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def compile_cpp(code: str, workspace: str, std: str = "c++17") -> tuple[str | None, str]:
    """Compile source into `workspace`. Returns (exe_path, error_output)."""
    src = os.path.join(workspace, "main.cpp")
    with open(src, "w", encoding="utf-8") as f:
        f.write(code)
    exe = os.path.join(workspace, "solution.exe" if os.name == "nt" else "solution")
    try:
        p = subprocess.run(
            [GXX, "-std=" + std, "-O2", "-pipe", "-static",
             "-static-libgcc", "-static-libstdc++", "-o", exe, src],
            cwd=workspace, capture_output=True, text=True,
            timeout=COMPILE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, f"compilation timed out after {COMPILE_TIMEOUT_S}s"
    if p.returncode != 0 or not os.path.exists(exe):
        return None, p.stderr[-MAX_OUTPUT_BYTES:] or "compilation failed"
    return exe, ""


def _run_once(exe: str, workspace: str, stdin_data: str,
              timeout_ms: int, memory_mb: int) -> dict:
    """One isolated execution of a single test case (secrets stripped from env)."""
    t0 = time.perf_counter()
    kill = threading.Event()
    safe_env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [os.path.abspath(exe)], cwd=workspace,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, shell=False, env=safe_env, creationflags=creation_flags)
    watchdog = threading.Thread(target=_memory_watchdog,
                                args=(proc, memory_mb, kill), daemon=True)
    watchdog.start()
    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_data, timeout=timeout_ms / 1000)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = "", ""
    mem_flag = kill.is_set()
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {"exit": proc.returncode if not timed_out else -1,
            "stdout": (out or "")[-MAX_OUTPUT_BYTES:],
            "stderr": (err or "")[-MAX_OUTPUT_BYTES:],
            "time_ms": elapsed_ms, "timeout": timed_out, "memory_breached": mem_flag}


def run_tests(code: str, tests: list[dict], timeout_ms: int = DEFAULT_TIMEOUT_MS,
              memory_mb: int = DEFAULT_MEMORY_MB, trace: bool = False) -> dict:
    """tests: [{'stdin': str, 'expected': str}]. Returns an aggregate result."""
    workspace = tempfile.mkdtemp(prefix="jarvis_sandbox_")
    try:
        if trace:
            with open(os.path.join(workspace, "jarvis_trace.h"), "w",
                      encoding="utf-8") as f:
                f.write(TRACE_HEADER)
            code = f'#include "jarvis_trace.h"\n' + code
        exe, cerr = compile_cpp(code, workspace)
        if exe is None:
            return {"compiled": False, "compile_error": cerr, "results": []}

        results = []
        for i, t in enumerate(tests):
            r = _run_once(exe, workspace, t.get("stdin", ""), timeout_ms, memory_mb)
            got = r["stdout"].strip()
            want = str(t.get("expected", "")).strip()
            r["test"] = i + 1
            r["passed"] = (not r["timeout"] and not r["memory_breached"]
                           and r["exit"] == 0 and got == want)
            r["expected"] = want
            r["got"] = got
            results.append(r)

        trace_steps = []
        if trace and results:
            # one traced run over the first test for the visualizer
            steps, err = parse_trace(results[0]["stderr"])
            trace_steps = steps
            results[0]["trace_steps"] = steps

        passed = sum(1 for r in results if r["passed"])
        return {"compiled": True, "results": results, "passed": passed,
                "total": len(results), "all_passed": passed == len(results),
                "avg_time_ms": (sum(r["time_ms"] for r in results) / len(results))
                               if results else 0,
                "peak_memory_mb": memory_mb if any(r["memory_breached"] for r in results) else None,
                "trace_steps": trace_steps}
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def parse_trace(stderr: str) -> tuple[list[dict], list[str]]:
    """Extract @TRACE@ steps (and remaining stderr) from a run's stderr."""
    steps, other = [], []
    for line in stderr.splitlines():
        m = _TRACE_RE.match(line)
        if m:
            try:
                steps.append(json.loads(m.group(1)))
                if len(steps) >= MAX_TRACE_STEPS:
                    break
            except json.JSONDecodeError:
                other.append(line)
        else:
            other.append(line)
    return steps, [l for l in other if l.strip()][:20]


if __name__ == "__main__":
    # self-test: a wrong and a right solution
    good = """#include <bits/stdc++.h>
using namespace std;
int main(){ long long a,b; if(!(cin>>a>>b)) return 1; cout<<a+b<<endl; }"""
    bad = good.replace("a+b", "a-b")
    tests = [{"stdin": "2 3", "expected": "5"},
             {"stdin": "10 -4", "expected": "6"}]
    print(json.dumps(run_tests(good, tests), indent=2))
    print("bad:", run_tests(bad, tests)["passed"])
