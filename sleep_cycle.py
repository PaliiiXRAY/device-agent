"""Nightly sleep cycle (default 04:00): memory consolidation & pruning.

- Log distillation: compress the day's raw tool/activity trace into dense
  episodic summaries stored as notes (LLM if available, statistical fallback).
- Failure analysis: collect today's tool errors for review.
- Disk pruning: delete temp screenshots/audio older than 24h.
- Log pruning: drop raw activity rows older than 14 days (summaries persist).
"""

import glob
import json
import os
import threading
import time
from datetime import datetime, timedelta

import memory

TEMP_GLOBS = [os.path.join(os.path.dirname(__file__), "tmp", "*.png"),
              os.path.join(os.path.dirname(__file__), "*.png"),
              os.path.join(os.path.dirname(__file__), "data", "tts.mp3")]
KEEP_ACTIVITY_DAYS = 14


def _today_activity() -> list[dict]:
    since = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
    return [a for a in memory.recent_activity(2000) if a["ts"] >= since]


def _distill_llm(events: list[dict]) -> str | None:
    try:
        import agent_brain
        client = agent_brain.get_client()
        trace = "\n".join(f"{a['ts']} {a['kind']}: {a['detail'][:200]}"
                          for a in events[:400])
        resp = client.chat.completions.create(
            model=os.getenv("LLM_MODEL_FAST", os.getenv("LLM_MODEL", "gpt-4o")),
            messages=[{"role": "user", "content":
                       "Condense this agent activity trace into 4-5 dense episodic "
                       "summary lines (what happened, what was decided, what is "
                       "pending). Also extract any permanent facts about the user "
                       "as lines prefixed 'FACT:'.\n\n" + trace[:12000]}],
            max_tokens=600)
        return resp.choices[0].message.content
    except Exception:
        return None


def _distill_stats(events: list[dict]) -> str:
    from collections import Counter
    kinds = Counter(a["kind"] for a in events)
    tools = Counter(a["detail"].split("] ")[-1].split("(")[0]
                    for a in events if a["kind"] == "tool")
    cmds = [a["detail"] for a in events if a["kind"] == "command"][:10]
    return (f"Activity volume: {dict(kinds)}\n"
            f"Most-used tools: {dict(tools.most_common(5))}\n"
            f"Commands handled: " + " | ".join(c[:80] for c in cmds))


def run_cycle() -> dict:
    report = {"distilled": False, "errors_found": 0, "files_pruned": 0,
              "activity_pruned": 0}
    events = _today_activity()

    # 1. distill the day into episodic memory (as notes)
    if events:
        summary = _distill_llm(events) or _distill_stats(events)
        facts = [ln.split(":", 1)[1].strip() for ln in summary.splitlines()
                 if ln.strip().upper().startswith("FACT:")]
        for f in facts:
            try:
                import semantic
                semantic.remember(f, tags="auto", source="sleep_cycle")
            except Exception:
                pass
        memory.add_note(f"Episodic summary {datetime.now().strftime('%Y-%m-%d')}",
                        summary, tags="episodic")
        report["distilled"] = True

    # 2. failure analysis: surface today's tool errors
    errors = [a for a in events if a["kind"] == "tool" and '"error"' in a["detail"]]
    report["errors_found"] = len(errors)
    if errors:
        memory.add_note(f"Failures {datetime.now().strftime('%Y-%m-%d')}",
                        "\n".join(a["detail"][:200] for a in errors[:30]),
                        tags="failures")

    # 3. prune temp files (screenshots, tts audio) older than 24h
    cutoff = time.time() - 86400
    for pattern in TEMP_GLOBS:
        for path in glob.glob(pattern):
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    report["files_pruned"] += 1
            except OSError:
                pass

    # 4. prune raw activity older than KEEP_ACTIVITY_DAYS
    cutoff_iso = (datetime.now() - timedelta(days=KEEP_ACTIVITY_DAYS)).isoformat(
        timespec="seconds")
    memory.prune_activity(cutoff_iso)
    return report


class SleepCycle(threading.Thread):
    def __init__(self, hour: int = 4):
        super().__init__(daemon=True, name="sleep-cycle")
        self.hour = hour
        self._last_run = None

    def run(self):
        while True:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if now.hour == self.hour and self._last_run != today:
                self._last_run = today
                try:
                    report = run_cycle()
                    memory.log_activity("sleep_cycle", json.dumps(report))
                except Exception as e:
                    memory.log_activity("sleep_cycle_error", f"{type(e).__name__}: {e}")
            time.sleep(600)


def start_sleep_cycle(hour: int = 4) -> SleepCycle:
    t = SleepCycle(hour)
    t.start()
    return t
