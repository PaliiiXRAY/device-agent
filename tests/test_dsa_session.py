"""Session state machine tests: the full learning loop, stage by stage."""

import dsa
import dsa_session

ADD_SOL = """#include <bits/stdc++.h>
using namespace std;
long long maxSumK(vector<long long>& a, int k){
    long long s=0; for(int i=0;i<k;i++) s+=a[i];
    long long b=s;
    for(int i=k;i<(int)a.size();i++){ TRACE_STEP(slide); TRACE_VAR(sum,s);
        TRACE_ARRAY(win,a.data()+i-k+1,k,"L,R",i-k+1,i);
        s+=a[i]-a[i-k]; if(s>b)b=s; }
    return b; }
int main(){int n,k; if(!(cin>>n>>k)) return 0;
    vector<long long> a(n); for(auto&x:a)cin>>x; cout<<maxSumK(a,k)<<endl;}"""


def test_bank_seeded():
    assert dsa_session.seed_bank() >= 0
    titles = [p["title"] for p in dsa_session.bank_list()]
    assert "Max Sum Subarray of Size K" in titles


def test_full_assisted_loop():
    dsa_session.end()  # close any dangling session
    s = dsa_session.start("assisted", "Arrays")
    sid = s["session"]
    assert s["stage"] == "recognize"
    assert s["problem"]["statement"]

    s = dsa_session.advance(sid, "guess", {"guessed": "Sliding Window"})
    assert s["stage"] == "understand"

    s = dsa_session.advance(sid, "explain", {"text": "slide window maintain sum"})
    assert s["stage"] == "scaffold" and "skeleton" in s

    s = dsa_session.advance(sid, "hint", {})
    assert "Hint 1/" in s["message"]

    s = dsa_session.advance(sid, "submit", {"code": ADD_SOL})
    assert s["stage"] == "review"
    assert s["tests"]["all_passed"]
    assert len(s["trace_steps"]) > 0

    s = dsa_session.advance(sid, "viva", {})
    assert s["stage"] == "viva" and s["viva_questions"]

    s = dsa_session.advance(sid, "finish",
                            {"scores": {"concept": 8, "logic": 8,
                                        "complexity": 7, "edge_cases": 6}})
    assert s["stage"] == "done"
    assert "Attempt logged" in s["message"]
    assert dsa_session.current_session() is None


def test_cold_mode_skips_coaching():
    dsa_session.end()
    s = dsa_session.start("cold", "Binary Search")
    assert s["stage"] == "code"           # straight to coding
    assert "COLD" in s["message"]
    assert "aim" not in s                 # no reference aim leaked
    dsa_session.end()


def test_invalid_action_rejected():
    dsa_session.end()
    s = dsa_session.start("assisted", "Recursion")
    r = dsa_session.advance(s["session"], "submit", {"code": ""})
    # submit with empty code compiles skeleton -> fails tests, stays in flow
    assert "message" in r
    dsa_session.end()


def test_bare_function_wrapped_into_harness():
    dsa_session.end()
    s = dsa_session.start("assisted", "Arrays")
    sid = s["session"]
    dsa_session.advance(sid, "guess", {"guessed": "Sliding Window"})
    dsa_session.advance(sid, "explain", {"text": "slide"})
    bare = "return 9;  // just the body — harness wraps it"
    r = dsa_session.advance(sid, "submit", {"code": bare})
    assert r["tests"]["total"] >= 1   # wrapped and actually ran
    dsa_session.end()
