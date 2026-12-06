"""24/7 scheduler: fires reminders and scheduled automations even when you're
away. Runs as a background thread inside the main process.

Reminder types:
  - plain reminders: text is spoken/toasted ("Meeting in 10 minutes")
  - automations: text starting with "run:" is sent to the agent brain
    (e.g. "run: take a screenshot of my phone and save it to D:\\shots")

Also fires a daily briefing at BRIEFING_HOUR if enabled."""

import threading
import time
from datetime import datetime

import agent_brain
import config
import memory
import tools_schema


def _notify(title: str, message: str):
    tools_schema.execute_tool("desktop_notify", {"title": title, "message": message})


def _deliver(text: str, is_automation: bool):
    if config.VOICE_ENABLED:
        agent_brain._speak("voice", text)
    _notify(config.ASSISTANT_NAME.capitalize(), text)
    memory.log_activity("reminder_fired" if not is_automation else "automation_fired", text)


def _fire(r: dict):
    text = r["text"]
    if text.lower().startswith("run:"):
        cmd = text[4:].strip()
        memory.log_activity("automation_start", cmd)
        result = agent_brain.run_agent(cmd, channel="scheduler",
                                       context="This command was fired automatically by the scheduler.")
        _deliver(f"Automation finished: {result['summary'][:200]}", True)
    else:
        _deliver(f"Reminder: {text}", False)
    memory.mark_fired(r["id"])


class Scheduler(threading.Thread):
    def __init__(self, check_interval: int = 20, briefing_hour: int = 8,
                 briefing_enabled: bool = True, evening_hour: int = 21):
        super().__init__(daemon=True, name="scheduler")
        self.check_interval = check_interval
        self.briefing_hour = briefing_hour
        self.evening_hour = evening_hour
        self.briefing_enabled = briefing_enabled
        self._last_briefing_date = None
        self._last_evening_date = None

    def run(self):
        memory.log_activity("scheduler", "Scheduler started.")
        while True:
            try:
                for r in memory.due_reminders():
                    _fire(r)
                self._maybe_briefing()
                self._maybe_evening()
            except Exception as e:  # never let the loop die
                memory.log_activity("scheduler_error", f"{type(e).__name__}: {e}")
            time.sleep(self.check_interval)

    def _maybe_briefing(self):
        if not self.briefing_enabled:
            return
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        last = self._last_briefing_date or memory.get_pref("last_briefing_date")
        if self.briefing_hour <= now.hour < self.briefing_hour + 3 and last != today:
            self._last_briefing_date = today
            memory.set_pref("last_briefing_date", today)
            brief = memory.daily_briefing()
            _deliver(brief, False)

    def _maybe_evening(self):
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        last = self._last_evening_date or memory.get_pref("last_evening_date")
        if now.hour >= self.evening_hour and last != today:
            self._last_evening_date = today
            memory.set_pref("last_evening_date", today)
            done = memory.list_tasks("done")
            acts = [a for a in memory.recent_activity(60) if a["kind"] == "command"]
            goals = memory.list_goals("active")
            lines = [f"Evening wrap-up for {today}:"]
            lines.append(f"- {len(done)} task(s) completed today.")
            if acts:
                lines.append(f"- {len(acts)} command(s) handled; latest: {acts[0]['detail'][:120]}")
            if goals:
                lines.append("Active goals: " + "; ".join(
                    f"{g['title']} ({g['progress']}%)" for g in goals[:3]))
            open_t = memory.list_tasks("open")
            if open_t:
                lines.append("Tomorrow starts with: " + ", ".join(t["title"] for t in open_t[:3]))
            memory.end_session("Auto-closed at evening wrap-up.")
            _deliver("\n".join(lines), False)
