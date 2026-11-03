# Aarvi — Engineering Log

This folder is the living record of everything that was changed to turn the original
**JARVIS device-agent** into **Aarvi** — an offline, always-listening voice assistant on
this Windows laptop.

It is written as a **chronological log**: what was changed first, then next, why each
change was made, and what it fixed (or failed to fix). New work should be appended to
`CHANGELOG.md` as Phase N+1.

## Files in this folder

| File | What it is |
|------|------------|
| `README.md` | This index. |
| `CHANGELOG.md` | **Main file.** Every change, in order, with the reason behind it. |
| `ARCHITECTURE.md` | How the pieces talk to each other (mic → STT → brain → TTS → HUD). |
| `MIC-INVESTIGATION.md` | Deep dive into the "it can't hear me" problem and the SNR physics. |
| `FILE-MAP.md` | File-by-file summary of what was touched and why. |
| `STATUS.md` | Current state, known limitations, and next steps. |

## Quick summary

- **Name:** Aarvi (he/him), wake word **"hey aarvi"**.
- **Brain:** local **Ollama `llama3.2:3b`** via an OpenAI-compatible endpoint at
  `http://localhost:11434/v1`. No cloud keys.
- **Voice out:** `en-US-ChristopherNeural` via **edge-tts** (SAPI fallback).
- **Voice in:** **faster-whisper `base`** + **Silero VAD** (offline), WASAPI capture.
- **UI:** floating HUD overlay **and** web dashboard (`http://localhost:8000`) both show
  what Aarvi heard, what it was asked, what it says, and a live mic energy bar.
- **Current limitation:** the laptop's built-in mic delivers only **~7 dB SNR** for
  speech, which is below what Whisper needs (~15–20 dB). Software has been hardened to
  **reject** noise instead of inventing sentences, but reliable recognition needs the
  mic closer to the mouth (earbuds / lean-in / external mic).

## Timeline at a glance

| Date | Phase | Headline |
|------|-------|----------|
| 2026-09-09 | 0 | Original JARVIS project (GPT-4o, ADB, Telegram). |
| 2026-10-17 | 1 | Rebrand to Aarvi, switch brain to local Ollama, silent autostart. |
| 2026-10-18 | 2–4 | Voice loop, TTS, conversation mode, HUD + dashboard + SSE. |
| 2026-10-22 | 5–6 | Audio pipeline: WASAPI, resampling, mic/speaker levels, `prep_speech`. |
| 2026-10-23 | 7–9 | "Can't hear me" investigation, SNR physics, hallucination gating. |
