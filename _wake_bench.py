"""Record the user saying the wake phrase a few times, then benchmark
which whisper model transcribes 'aarvi' most accurately."""
import os
import time

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

SR = 16000
OUT = os.path.join(os.path.dirname(__file__), "data")
os.makedirs(OUT, exist_ok=True)

print(">>> RECORDING 15s — say 'HEY AARVI' three times, clearly, ~3s apart >>>", flush=True)
rec = sd.rec(int(SR * 15), samplerate=SR, channels=1, dtype="float32")
sd.wait()
wav = os.path.join(OUT, "wake_test.wav")
import wave
with wave.open(wav, "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(SR)
    w.writeframes((rec.flatten() * 32767).astype(np.int16).tobytes())
print("saved", wav, "| peak energy:", round(float(np.abs(rec).max()), 3), flush=True)

for size in ["base", "small"]:
    print(f"\n=== whisper {size} ===", flush=True)
    try:
        m = WhisperModel(size, device="cpu", compute_type="int8")
        segs, _ = m.transcribe(
            rec.flatten(), language="en",
            initial_prompt="Hey Aarvi, okay Aarvi. This is Aarvi, your personal assistant.",
            condition_on_previous_text=False)
        for s in segs:
            print(f"  [{s.start:5.2f}-{s.end:5.2f}] {s.text!r}", flush=True)
    except Exception as e:
        print("  error:", e, flush=True)
print("\ndone", flush=True)
