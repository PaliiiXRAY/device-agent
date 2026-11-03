"""Robust speech preprocessing for a noisy laptop mic (numpy-only).

Improves signal-to-noise for Whisper by:
  1. removing DC offset
  2. trimming background-only frames (energy gate with hysteresis)
  3. peak/percentile normalization of the remaining speech

This gives Whisper mostly-speech audio instead of speech + loud background,
which is what stops the fluent-but-wrong hallucinated transcriptions.
"""
import numpy as np


def _frame_energy(x, frame):
    n = len(x) // frame
    if n < 1:
        return x, None
    frames = x[:n * frame].reshape(n, frame)
    energy = np.sqrt((frames ** 2).mean(axis=1))
    return frames, energy


def prep_speech(audio, samplerate=16000, target_p=0.4, margin=2.5,
                min_floor=0.004, keep_pad_ms=120):
    """Gate out background, then normalize. Returns float32 in [-1, 1]."""
    a = np.asarray(audio, dtype=np.float32).flatten()
    if a.size < samplerate // 10:
        return a
    a = a - a.mean()                                   # 1) remove DC

    frame = max(1, int(0.02 * samplerate))             # 20 ms frames
    frames, energy = _frame_energy(a, frame)
    if energy is None or energy.size < 3:
        return _normalize(a, target_p)

    # noise floor = low percentile; gate well above it
    noise = float(np.percentile(energy, 20))
    thresh = max(noise * margin, min_floor)

    # hysteresis: open gate above thresh, close well below (avoids chopping)
    open_t = thresh
    close_t = thresh * 0.6
    mask = np.zeros(len(energy), dtype=bool)
    engaged = False
    for i, e in enumerate(energy):
        if engaged:
            if e > close_t:
                mask[i] = True
            else:
                engaged = False
        else:
            if e > open_t:
                engaged = True
                mask[i] = True

    if not mask.any():                                 # nothing above gate
        return _normalize(a, target_p)

    # keep a little padding around speech so word edges aren't clipped
    pad = max(1, int(keep_pad_ms / 20))
    m = mask.copy()
    for _ in range(pad):
        m[1:] |= mask[:-1]
        m[:-1] |= mask[1:]
        mask = m.copy()

    gated = frames[m].flatten()                        # 2) trim background
    if gated.size < samplerate // 20:
        gated = a
    return _normalize(gated, target_p)                 # 3) normalize


def _normalize(x, target_p):
    p = float(np.percentile(np.abs(x), 95))
    if p < 1e-6:
        return np.clip(x, -1, 1).astype(np.float32)
    return np.clip(x * (target_p / p), -1.0, 1.0).astype(np.float32)
