"""HUD overlay: transparent always-on-top widget (tkinter) showing what JARVIS
is doing in real time — listening ring, current tool, plan steps, mode.

Runs in its own thread; subscribes to agent_brain's hud hook.
Toggle visibility with the 'h' key while it has focus, or close via right-click."""

import json
import threading

import config


class HUD(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="hud")
        self._q: "queue.Queue[dict]" = __import__("queue").Queue()
        self.visible = True

    def __str__(self):
        return "hud"

    # called from agent threads
    def push(self, event_json: str):
        try:
            self._q.put(json.loads(event_json))
        except Exception:
            pass

    def run(self):
        try:
            import tkinter as tk
        except Exception as e:
            print(f"[hud] tkinter unavailable: {e}")
            return

        root = tk.Tk()
        root.title("jarvis-hud")
        root.geometry("340x180+40+40")
        root.overrideredirect(True)               # borderless
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.82)
        root.configure(bg="#0b0f17")

        colors = {"bg": "#0b0f17", "accent": "#4fc3f7", "dim": "#8aa0bb",
                  "ok": "#7ee787", "err": "#ff7b72"}
        status = tk.Label(root, text=f"● {config.ASSISTANT_NAME.upper()}  idle",
                          fg=colors["accent"], bg=colors["bg"],
                          font=("Consolas", 11, "bold"))
        status.pack(anchor="w", padx=12, pady=(10, 2))
        mode_lbl = tk.Label(root, text="mode: normal", fg=colors["dim"], bg=colors["bg"],
                            font=("Consolas", 9))
        mode_lbl.pack(anchor="w", padx=12)
        energy_lbl = tk.Label(root, text="🔊 —", fg=colors["dim"], bg=colors["bg"],
                              font=("Consolas", 9))
        energy_lbl.pack(anchor="w", padx=12)
        heard_lbl = tk.Label(root, text="🎤 heard: —", fg=colors["dim"], bg=colors["bg"],
                             font=("Consolas", 9), wraplength=310, justify="left")
        heard_lbl.pack(anchor="w", padx=12, pady=(2, 0))
        asked_lbl = tk.Label(root, text="🧠 you asked: —", fg=colors["dim"], bg=colors["bg"],
                             font=("Consolas", 9), wraplength=310, justify="left")
        asked_lbl.pack(anchor="w", padx=12, pady=(2, 0))
        title = tk.Label(root, text="💬 says: —", fg=colors["dim"], bg=colors["bg"],
                         font=("Consolas", 9), wraplength=310, justify="left")
        title.pack(anchor="w", padx=12, pady=(2, 0))
        detail = tk.Label(root, text="", fg=colors["dim"], bg=colors["bg"],
                          font=("Consolas", 9), wraplength=310, justify="left")
        detail.pack(anchor="w", padx=12, pady=(2, 0))

        def toggle(_e=None):
            self.visible = not self.visible
            root.attributes("-alpha", 0.82 if self.visible else 0.25)

        def drag_start(e):
            root._dx, root._dy = e.x, e.y

        def drag_move(e):
            root.geometry(f"+{root.winfo_x() + e.x - root._dx}+"
                          f"{root.winfo_y() + e.y - root._dy}")

        root.bind("<h>", toggle)
        for w in (status, title, detail, heard_lbl, asked_lbl, energy_lbl, mode_lbl):
            w.bind("<Button-1>", drag_start)
            w.bind("<B1-Motion>", drag_move)
            w.bind("<Double-Button-1>", lambda e: root.destroy())

        def poll():
            try:
                while True:
                    ev = self._q.get_nowait()
                    st = ev.get("status", "")
                    if st == "planning":
                        status.config(text=f"● {config.ASSISTANT_NAME.upper()}  planning", fg=colors["accent"])
                        title.config(text=f"💬 says: {ev.get('plan') or 'thinking…'}"[:300])
                        detail.config(text="")
                    elif st == "tool":
                        args = json.dumps(ev.get("args", {}))[:160]
                        status.config(text=f"● {config.ASSISTANT_NAME.upper()}  working", fg=colors["ok"])
                        title.config(text=f"💬 says: {ev.get('tool', '')}")
                        detail.config(text=args)
                    elif st == "done":
                        status.config(text=f"● {config.ASSISTANT_NAME.upper()}  idle", fg=colors["accent"])
                        title.config(text="💬 says: ✓ complete")
                        detail.config(text="")
                    elif st == "error":
                        status.config(text=f"● {config.ASSISTANT_NAME.upper()}  error", fg=colors["err"])
                        detail.config(text=ev.get("detail", "")[:200])
                    if "heard" in ev:
                        heard_lbl.config(text=f"🎤 heard: {ev.get('heard')}"[:200])
                    if "asked" in ev:
                        asked_lbl.config(text=f"🧠 you asked: {ev.get('asked')}"[:200])
                    if "says" in ev:
                        title.config(text=f"💬 says: {ev.get('says')}"[:200])
                    if "energy" in ev:
                        e = float(ev.get("energy") or 0)
                        bars = "▁▂▃▄▅▆▇"[min(7, int(e * 12))]
                        energy_lbl.config(text=f"🔊 {bars} {e:.4f}")
            except Exception:
                pass
            import modes
            mode_lbl.config(text=f"mode: {modes.current_mode()}")
            root.after(300, poll)

        poll()
        root.mainloop()


def start_hud() -> HUD | None:
    try:
        hud = HUD()
        hud.start()
        # wire the brain's hud channel to the overlay
        import agent_brain
        agent_brain.set_speak_hook("hud", lambda ev_json: hud.push(ev_json)
                                   if isinstance(ev_json, str) else hud.push(json.dumps(ev_json)))
        return hud
    except Exception as e:
        print(f"[hud] not started: {e}")
        return None
