"""Confidence engine: autonomy driven by confidence, not just permissions.

Before the agent acts on an ambiguous interpretation it scores the decision:

  score = base
        - ambiguity penalties (pronouns without antecedent, multiple candidate
          targets, vague quantifiers)
        + grounding bonuses (exact name match in memory/state/projects)

get_decision() returns {score, decision: execute|ask|refuse, reason}. The
brain consults it before mutating/external tools and the system prompt tells
the model to say WHY it picked a target. Thresholds: >=0.70 execute,
>=0.45 ask, else refuse-with-explanation.

This is a heuristic layer — the LLM still reasons; this catches the classic
"send it to him" (who?) class of mistakes cheaply and consistently.
"""

import re

EXECUTE_THRESHOLD = 0.70
ASK_THRESHOLD = 0.45

VAGUE_PRONOUNS = [" it ", " him ", " her ", " them ", " that one ", " the thing "]
VAGUE_QUANTIFIERS = ["some", "stuff", "things", "whatever", "anything", "etc"]

# tools whose blast radius raises the cost of being wrong
HIGH_STAKES_TOOLS = ["desktop_run_command", "mobile_shell", "desktop_type",
                     "desktop_click", "git_checkpoint", "checkpoint_and_test",
                     "dsa_run_code"]

NAME_RE = re.compile(r"\b([A-Z][a-zA-Z0-9_+-]{2,})\b")


def score_command(text: str, context: dict | None = None,
                  target_tool: str = "") -> dict:
    """Heuristic intent-confidence score in [0,1]. context = jarvis_state dict."""
    t = f" {text.lower()} "
    context = context or {}
    s = 0.85  # most commands are explicit; start optimistic

    for p in VAGUE_PRONOUNS:
        if p in t:
            s -= 0.25  # unresolvable reference likely
            break
    for q in VAGUE_QUANTIFIERS:
        if f" {q} " in t:
            s -= 0.12
    if len(text.split()) <= 2 and any(p in t for p in VAGUE_PRONOUNS):
        s -= 0.15  # "send it" — nothing else to go on

    # grounding: a capitalized name that exists in known entities
    known = set()
    ws = (context.get("workspace") or {})
    if ws.get("active_project"):
        known.add(ws["active_project"].split(" (")[0].lower())
    for p in (ws.get("all_projects") or []):
        known.add(str(p).lower())
    sess = (context.get("session") or {})
    for e in (sess.get("recent_events") or []):
        for m in NAME_RE.findall(e):
            known.add(m.lower())
    for m in NAME_RE.findall(text):
        if m.lower() in known:
            s += 0.15
            break

    if target_tool in HIGH_STAKES_TOOLS:
        s -= 0.15
    if re.search(r"\b(delete|remove all|wipe|format|send to)\b", t):
        s -= 0.2

    score = max(0.0, min(1.0, round(s, 2)))
    if score >= EXECUTE_THRESHOLD:
        decision, reason = "execute", "explicit enough to act directly"
    elif score >= ASK_THRESHOLD:
        decision, reason = "ask", "ambiguous target — confirm before acting"
    else:
        decision, reason = "refuse", ("too ambiguous to act safely; ask the user "
                                      "to specify the target")
    return {"score": score, "decision": decision, "reason": reason}


def prompt_guidance() -> str:
    """System-prompt block telling the model how to behave w.r.t. confidence."""
    return (
        "CONFIDENCE RULES: For requests with a specific named target "
        "(app, file, project, person, problem) act directly. For vague "
        "references ('it', 'him', 'send it', 'that thing') resolve them from "
        "context; if you cannot identify the target with high confidence, ASK "
        "one short clarifying question instead of guessing. Never fire "
        "destructive or message-sending tools on a guessed target. When you "
        "act on an interpretation, briefly state it: 'I take this to mean X."
    )


if __name__ == "__main__":
    for cmd in ["Open Chrome", "send it to him", "Continue what I was doing",
                "Delete all tasks and wipe the database"]:
        print(cmd, "->", score_command(cmd, {"workspace": {"active_project": "Chrome"}}))
