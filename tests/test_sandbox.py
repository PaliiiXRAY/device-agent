"""Sandbox tests: real compilation against the local g++ (skipped if absent)."""

import shutil
import subprocess

import sandbox

import pytest


def _gxx_available() -> bool:
    try:
        subprocess.run([sandbox.GXX, "--version"], capture_output=True, timeout=15)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _gxx_available(), reason="g++ not installed")

ADD = """#include <bits/stdc++.h>
using namespace std;
int main(){ long long a,b; if(!(cin>>a>>b)) return 1; cout<<a+b<<endl; }"""

ADD_BROKEN = ADD.replace("a+b", "a*b")

INFINITE = "int main(){ while(true); }"

TESTS = [{"stdin": "2 3", "expected": "5"},
         {"stdin": "10 -4", "expected": "6"},
         {"stdin": "7 1", "expected": "8"}]


def test_correct_solution_all_pass():
    r = sandbox.run_tests(ADD, TESTS)
    assert r["compiled"]
    assert r["all_passed"]
    assert r["passed"] == 3
    assert r["avg_time_ms"] >= 0


def test_wrong_solution_fails():
    r = sandbox.run_tests(ADD_BROKEN, TESTS)
    assert r["compiled"]
    assert not r["all_passed"]
    assert r["passed"] == 0
    assert r["results"][0]["got"] == "6"  # 2*3 instead of 2+3


def test_compile_error_reported():
    r = sandbox.run_tests("int main() { oops", TESTS)
    assert not r["compiled"]
    assert r["compile_error"]


def test_infinite_loop_killed_by_timeout():
    r = sandbox.run_tests(INFINITE, [{"stdin": "", "expected": "x"}],
                          timeout_ms=800)
    assert r["results"][0]["timeout"]
    assert not r["all_passed"]


def test_memory_breach_killed():
    # touch every page of a 512 MB allocation; limit is 64 MB. The volatile
    # write stops -O2 from dead-store-eliminating the loop.
    hog = ("int main(){ char* p = new char[512*1024*1024];"
           " for(long i=0;i<512*1024*1024;i+=4096){ ((volatile char&)p[i])=1; }"
           " return 0; }")
    r = sandbox.run_tests(hog, [{"stdin": "", "expected": ""}], memory_mb=64,
                          timeout_ms=8000)
    assert r["results"][0]["memory_breached"] or r["results"][0]["exit"] != 0


def test_trace_steps_captured():
    code = """#include <bits/stdc++.h>
using namespace std;
int main(){ int a[4]={1,2,3,4}; int L=0,R=3;
  for(int i=0;i<2;++i){ TRACE_STEP(iter); TRACE_VAR(L,L); TRACE_VAR(R,R);
    TRACE_ARRAY(arr,a,4,"L,R",L,R); ++L; --R; }
  cout<<"ok"; }"""
    r = sandbox.run_tests(code, [{"stdin": "", "expected": "ok"}], trace=True)
    assert r["all_passed"]
    steps = r["trace_steps"]
    assert len(steps) >= 6
    arrays = [s for s in steps if "array" in s]
    assert arrays and arrays[0]["array"]["v"] == ["1", "2", "3", "4"]
    assert {"i": 0, "n": "L"} in arrays[0]["array"]["ptr"]
    assert {"i": 3, "n": "R"} in arrays[0]["array"]["ptr"]


def test_workspace_cleaned():
    import glob
    import os
    import tempfile
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "jarvis_sandbox_*")))
    sandbox.run_tests(ADD, TESTS[:1])
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "jarvis_sandbox_*")))
    assert after - before == set()
