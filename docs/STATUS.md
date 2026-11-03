# Status — current state, limits, next steps

_Last updated: 2026-10-23 (Phase 10)._

## Running now

- **Aarvi v15** is running (single Python process) with the noise-rejection gate at
  **5.5 dB SNR**.
- HUD overlay is up; dashboard at **http://localhost:8000**.
- Logs:
  - stdout: `%TEMP%\aarvi_v15.txt`
  - stderr: `%TEMP%\aarvi_v15_err.txt` (expected 0 lines)
- Kill switch: **Ctrl+Shift+Q**.
- Autostart: `start_aarvi.vbs` in the Startup folder.

## What works ✅

- Wake word **"hey aarvi"** (plus fuzzy variants) — matching logic is solid.
- Continuous conversation for 180 s after a command; stop phrases end it.
- Spoken replies with **Christopher** (edge-tts), offline SAPI fallback.
- HUD + dashboard show heard / asked / says / energy in real time.
- Local Ollama brain (`llama3.2:3b`), no cloud keys.
- Mic/speaker levels correct (100 % / 45 %, both unmuted).
- Correct audio channel (the live one, not dead ch0).
- Noise is **rejected instead of hallucinated** (Phase 9).
- Silent autostart; kill switch; barge-in.

## Known limitation ⚠️

**The built-in mic gives only ~7 dB SNR** for speech (need ~15–20 dB). Consequences:

- Background rumble is now correctly ignored.
- **Real speech often still transcribes wrong or gets rejected as low-SNR.**
- This cannot be fixed in software — see `MIC-INVESTIGATION.md`.

### How to raise SNR (in order of effort)

1. **Speak 15–20 cm from the laptop** — usually enough (~17 dB).
2. **Connect the paired Bluetooth buds** (`Noise Buds VS102 NEO` / `N1`) — best result,
   mic at the mouth (~25 dB). Currently `NotPresent` (not connected).
3. **Wired earphones with a mic** into the 3.5 mm jack → Realtek mic input appears.
4. **Cheap USB / lavalier mic** (~₹300–800) — permanent fix.

If a better mic is connected, `_resolve_mic()` should be extended to prefer it
(it currently prefers WASAPI "Microphone Array").

## Tuning knobs

| Knob | Where | Current |
|------|-------|---------|
| SNR rejection | `voice_service.py` gate | `5.5 dB` |
| Endpointing silence | run loop `quiet >= 3` | 1.5 s |
| Transcription window | `window_s` | 4.0 s |
| Energy gate | `threshold = max(0.0035, noise_floor*1.6)` | adaptive |
| Conversation timeout | `_CONVERSATION_TIMEOUT` | 180 s |
| Voice history | `agent_brain.py` | 4 turns |
| Whisper model | `_stt` / `VoiceLoop(model_size=...)` | `base` |

## Next steps

1. **Test real speech** and read `%TEMP%\aarvi_v15.txt` for the `snr=` and rejection
   reasons. This tells us whether the user's voice passes 5.5 dB.
2. If it passes but mis-transcribes → still the SNR wall; push for close-mic / earbuds.
3. If it's rejected → lower the gate to ~5.0 or raise `prep_speech` gain (trade-off:
   more hallucinations).
4. When a better mic (earbuds) is present → add **auto-preference** for
   Bluetooth/headset/USB inputs in `_resolve_mic()`.
5. Then, and only then, build the **Gemini-Live-style UX** (live waveform, streaming
   partial transcript) — pointless over garbled text.
6. Phase-2 wishlist: **speaker verification** (only respond to the user's voice). With
   the current SNR this is not yet viable.
7. Remove verbose `[voice-debug]` lines once the pipeline is stable.

## Verification commands

```powershell
# is Aarvi running?
Get-Process python | Where-Object { $_.Path -like "*device-agent*.venv*" }

# stop it
Get-Process python | Where-Object { $_.Path -like "*device-agent*.venv*" } | Stop-Process -Force

# see what it heard / why it rejected
Get-Content "$env:TEMP\aarvi_v15.txt" | Select-String 'snr=|heard:|REJECTED'

# stderr (should be empty)
Get-Content "$env:TEMP\aarvi_v15_err.txt"
```
