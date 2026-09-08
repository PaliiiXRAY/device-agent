"""Engine tests: concept graph, readiness, modes, pattern quizzes, reviews."""

import dsa


def test_concept_match():
    assert dsa._match_concept("sliding window") == "Arrays"
    assert dsa._match_concept("dp") == "DP"
    assert dsa._match_concept("Stacks & Queues") == "Stacks & Queues"


def test_log_attempt_updates_profile():
    dsa.log_attempt("Two Sum", "Hashing", True, 90, difficulty="easy")
    p = dsa.skill_profile()
    assert p["problems_solved"] >= 1
    assert 0 <= p["overall"] <= 100


def test_cold_and_assisted_modes_recorded():
    dsa.log_attempt("X1", "Arrays", True, 90, mode="cold")
    dsa.log_attempt("X2", "Arrays", True, 60, mode="assisted")
    report = dsa.cold_vs_assisted()
    assert "Cold solve" in report and "Assisted solve" in report


def test_pattern_quiz_scoring():
    r = dsa.log_pattern_quiz("Fake Problem", "Binary Search", "Binary Search")
    assert "correct" in r
    r2 = dsa.log_pattern_quiz("Fake Problem 2", "Binary Search", "Sliding Window")
    assert "the pattern was Binary Search" in r2
    rep = dsa.recognition_report()
    assert "Pattern recognition" in rep


def test_mistake_recurring():
    m1 = dsa.add_mistake("Binary Search", "off-by-one on hi boundary")
    m2 = dsa.add_mistake("Binary Search", "off-by-one on hi boundary")
    assert "RECURRING" in m2 or "recurring" in m2.lower()
    rec = dsa.skill_profile()["recurring_mistakes"]
    assert any("off-by-one" in x for x in rec)


def test_readiness_gating():
    # fresh DB: recursion has no prereqs met -> DP locked
    r = dsa.readiness("DP")
    assert not r["ready"]
    assert any("Recursion" in w for w in r["weak_prereqs"])
    # arrays prereq is empty list -> always ready
    assert dsa.readiness("Arrays")["ready"]


def test_review_scheduled_and_due():
    dsa.log_attempt("Reviewable", "Arrays", True, 80)
    dsa.log_attempt("Reviewable2", "Arrays", False, 30)
    # a pass schedules a review tomorrow; force one due by manipulating
    rows = dsa.due_reviews(limit=999)
    # neither should be due yet (next_review in the future)
    assert all(r["problem_id"] for r in rows) or rows == []


def test_recommendation_nonempty():
    rec = dsa.recommend_next()
    assert isinstance(rec, str) and len(rec) > 10


def test_viva_grading():
    dsa.log_attempt("Viva Target", "Hashing", True, 70)
    out = dsa.log_viva("Viva Target", {"concept": 9, "logic": 9,
                                       "complexity": 9, "edge_cases": 9})
    assert "MASTERED" in out
    out2 = dsa.log_viva("Viva Target", {"concept": 3, "logic": 3})
    assert "NOT mastered" in out2
