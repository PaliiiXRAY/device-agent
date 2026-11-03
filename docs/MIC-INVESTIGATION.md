# Mic Investigation — "it transcribes wrong words"

This is the deep dive behind the most stubborn problem: Aarvi heard *sentences* that
were never spoken. This file records the measurements and the reasoning so we never
have to redo it.

## Symptom

Aarvi responded to things nobody said, and the HUD showed fluent-but-wrong text:

```
"We'll have to take the bus here."
"Thank you very much, thank you very much."
"Do you want it? Do you want it?"
"I love to be in front of my eyes."
```

That pattern — **coherent English that wasn't spoken** — is Whisper's classic behaviour
on speech-like audio that is too degraded to decode: it cannot output "I don't know", so
it fills in the most probable sentence.

## Hardware / endpoint facts

| Thing | Value |
|-------|-------|
| Microphone | `Microphone Array (2- Intel® Smart Sound Technology for Digital Microphones)` |
| Type | built-in DMIC array |
| WASAPI device | index `9`, 48 kHz, 2 ch |
| MME device | index `1`, 44.1 kHz, 4 ch |
| WDM-KS devices | `13/14` (Realtek), `17/18/19` (Array 1/2/3) |
| Volume | 100 %, unmuted (set via pycaw) |
| Microphone Boost | **not exposed** by this driver |
| System effects | already disabled (`PKEY_AudioEndpoint_Disable_SysFx = 1`) |
| Speakers | Realtek, 45 %, unmuted |

## Measurement 1 — channels

Recording 6 s at native rate while the user spoke:

| Device | ch0 | ch1 | ch2 | ch3 |
|--------|-----|-----|-----|-----|
| `[1]` MME 44.1 k | `0.0014` **dead** | `0.0507` live | `0.0000` | `0.0000` |
| `[9]` WASAPI 48 k | `0.0013` **dead** | `0.0746` live | — | — |
| `[18]` WDM-KS 48 k | `0.0371` live | `0.5336` **DC offset** | — | — |

**Findings**
- Channel 0 is dead on the real endpoints. The old code defaulted to it → the app was
  transcribing near-silence the whole time. **This was a genuine bug.**
- Device `[18]` ch1 is a constant DC value, not audio; it fooled the "loudest channel"
  picker. Fixed with per-channel DC removal.

## Measurement 2 — SNR

Frame-RMS profile of a 6 s capture (user speaking for the first ~3.5 s):

```
0.00s 0.00982 ###
0.50s 0.01081 ####
1.00s 0.00645 ##
1.50s 0.01502 ######   ← speech peak
2.00s 0.00621 ##
3.00s 0.00999 ###
3.50s 0.00942 ###
3.75s 0.00567 ##       ← silence / noise floor
5.50s 0.00629 ##
```

- **Speech RMS:** 0.010 – 0.015
- **Noise floor RMS:** 0.0056 – 0.0065
- **Ratio:** ~2.3–2.7× → **≈ 7 dB SNR**
- Whisper wants **15–20 dB**.

## Measurement 3 — spectrum

Octave-band analysis (quiet frames vs loud frames):

| Band | Noise | Speech | SNR |
|------|-------|--------|-----|
| 0–100 Hz | 0.1032 | 0.1353 | +2.4 dB |
| 100–300 Hz | 0.2122 | 0.4484 | +6.5 dB |
| 300–1000 Hz | 0.1217 | 0.4064 | **+10.5 dB** |
| 1000–3000 Hz | 0.0762 | 0.1319 | +4.8 dB |
| 3000–6000 Hz | 0.0186 | 0.0356 | +5.6 dB |
| 6000–8000 Hz | 0.0073 | 0.0091 | +1.9 dB |

Top quiet-frame peaks fell at 93.8, 101.6, 109.4, …, 226.6 Hz — **consecutive FFT bins**,
i.e. a broad **low-frequency rumble** (fan / desk vibration / chassis), not a single tone.

Speech formants sat at **430–560 Hz**, with a fundamental around 180–195 Hz.

## Measurement 4 — spectral flatness

| | Quiet frames | Loud frames |
|---|---|---|
| dev1 | 0.353 | 0.269 |
| dev9 | 0.248 | 0.197 |

Low flatness (≈0.2–0.35) means the background is **tonal**, consistent with rumble (and
possibly low hum), not white noise. It is **not** background conversation.

## Everything tried (all on the same saved audio)

| Attempt | Output |
|---------|--------|
| Whisper `base` | `"What's your name?"`, `"Every year, huh?"` |
| Whisper `base.en` | `"It's better."`, `"It'll be better."` |
| Whisper `small` | `"Salute."`, `"Last one, please."` |
| Auto language detect | `en` 0.50 / `ru` 0.13 — **no confident language** |
| `noisereduce` stationary 0.7 | `"Good."`, `"Thank you."` |
| `noisereduce` non-stationary 0.7 | long hallucination stream |
| Spectral subtraction α=1.5–3.0 | empty or `"One, two, three, four."` |
| Wiener filter (several settings) | empty |
| Butterworth HP 150/200/250/300 Hz (scipy, order 4) | `"What's that?"` ×4 |
| Band-pass 200–3800 Hz | `"I'll be right back."` |
| Band-pass 300–3800 Hz | `"Yes sir?"` |
| Hand-rolled FIR HP/BP | empty (filter implementation suspect) |

**Interpretation:** the speech is present but only ~2× the noise. Every denoiser either
leaves it unintelligible or removes it. The information needed to recognise the words is
**not recoverable** from this recording.

## Why distance is the lever

Microphone pressure falls off roughly with distance. Moving from ~60 cm to ~20 cm is a
3× closer → ~10 dB louder speech, with the room noise unchanged → SNR ≈ 17 dB. That is
squarely in Whisper's working range. Earbuds/headset go further (mic at the mouth,
~25 dB SNR).

## Ruled out

- ❌ Cloud vs local — irrelevant; local Whisper transcribes clean audio perfectly
  (proven: "quick brown fox" round-trip was exact).
- ❌ Language — auto-detect could not even identify a language at this SNR.
- ❌ Model size — `base`, `base.en`, `small` all failed identically.
- ❌ MME resampling — fixed (now WASAPI + anti-aliased resample), but SNR unchanged.
- ❌ Mic muted / low volume — verified 100 %, unmuted.
- ❌ System audio enhancements — already disabled.
- ❌ Vacuum/spectral noise reduction — destroys speech at this SNR.

## Conclusion

The remaining limit is **acoustic**: a quiet built-in DMIC array ~0.5 m from the mouth in
a room with low-frequency rumble. The software fix that was applied is **rejection**
(Phase 9), so Aarvi stays silent rather than inventing text.
