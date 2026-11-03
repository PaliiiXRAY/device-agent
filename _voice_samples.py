"""One-off: generate & play 3 male voice samples for Aarvi."""
import asyncio
import os
import sys
import time

import edge_tts

SAMPLES = [
    ("A - Ryan (Deep British)", "en-GB-RyanNeural"),
    ("B - Prabhat (Indian male)", "en-IN-PrabhatNeural"),
    ("C - Christopher (Deep American)", "en-US-ChristopherNeural"),
]
TEXT = ("Hello, I am Aarvi, your personal assistant. Hey Aarvi, what's on "
        "my schedule today? Of course — you have three reminders today.")
OUT = os.path.join(os.path.dirname(__file__), "data", "voice_samples")
os.makedirs(OUT, exist_ok=True)


async def gen(name, voice, path):
    await edge_tts.Communicate(TEXT, voice).save(path)


for label, voice in SAMPLES:
    path = os.path.join(OUT, voice + ".mp3")
    asyncio.run(gen(label, voice, path))
    print(f"\n=== Playing sample: {label} ===")
    sys.stdout.flush()
    import playsound3
    playsound3.playsound(path)
    time.sleep(1.2)

print("\nAll samples played.")
