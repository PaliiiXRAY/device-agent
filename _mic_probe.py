"""One-off diagnostic: replicates the exact voice-loop pipeline and prints
per-chunk energy + what whisper hears, to find why the wake word isn't detected."""
import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

SR = 16000
FRAME = int(SR * 0.5)
THRESHOLD = 0.005

print("loading whisper tiny...", flush=True)
m = WhisperModel("tiny", device="cpu", compute_type="int8")
print(">>> SPEAK NOW: say 'hey aarvi, what can you do' — recording 15s >>>", flush=True)

for i in range(30):
    chunk = sd.rec(FRAME, samplerate=SR, channels=1, dtype="float32")
    sd.wait()
    e = float(np.abs(chunk).mean())
    if e >= THRESHOLD:
        text = " ".join(s.text.strip() for s in m.transcribe(chunk.flatten(), language="en")[0]).strip()
        print(f"chunk {i:02d} energy={e:.4f} HEARD: {text!r}", flush=True)
    else:
        print(f"chunk {i:02d} energy={e:.4f} (below threshold)", flush=True)
print("done", flush=True)
