"""Robust speech preprocessing for a noisy laptop mic (numpy-only).

Improves signal-to-noise for Whisper / VAD by:
  1. removing DC offset
  2. high-pass filtering below ~150 Hz (removes fan / desk / chassis rumble)
  3. mild spectral-subtraction noise reduction (keeps speech formants intact)
  4. trimming background-only frames (energy gate with hysteresis)
  5. peak/percentile normalization (AGC) of the remaining speech
"""
import numpy as np


def _highpass_fft(x: np.ndarray, samplerate: int = 16000, cutoff_hz: float = 150.0) -> np.ndarray:
    """Smooth frequency-domain high-pass filter to strip low-frequency fan/chassis rumble."""
    if x.size < 256:
        return x
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(len(x), d=1.0 / samplerate)
    # Smooth cosine rolloff from 0.5*cutoff to cutoff avoids ringing artifacts
    lo, hi = cutoff_hz * 0.5, cutoff_hz
    gain = np.ones_like(freqs, dtype=np.float32)
    gain[freqs <= lo] = 0.0
    mid = (freqs > lo) & (freqs < hi)
    if mid.any():
        gain[mid] = 0.5 * (1.0 - np.cos(np.pi * (freqs[mid] - lo) / (hi - lo)))
    return np.fft.irfft(spec * gain, n=len(x)).astype(np.float32)


def _mild_denoise(x: np.ndarray, n_fft: int = 512, hop: int = 128,
                  noise_frac: float = 0.15, strength: float = 0.55) -> np.ndarray:
    """Gentle stationary spectral attenuation (numpy-only) that suppresses
    constant room/fan hiss without hollowing out speech formants."""
    if x.size < n_fft * 2:
        return x
    win = np.hanning(n_fft).astype(np.float32)
    starts = range(0, len(x) - n_fft, hop)
    frames = np.stack([x[i:i + n_fft] * win for i in starts])
    spec = np.fft.rfft(frames, axis=1)
    mag = np.abs(spec)
    phase = np.angle(spec)
    k = max(1, int(noise_frac * len(frames)))
    quiet_idx = np.argsort(mag.mean(axis=1))[:k]
    noise_prof = mag[quiet_idx].mean(axis=0)
    cleaned = np.maximum(mag - strength * noise_prof[None, :], mag * 0.25)
    recon = np.fft.irfft(cleaned * np.exp(1j * phase), n=n_fft, axis=1)
    out = np.zeros(len(x), dtype=np.float32)
    wsum = np.zeros(len(x), dtype=np.float32)
    for idx, i in enumerate(starts):
        out[i:i + n_fft] += recon[idx]
        wsum[i:i + n_fft] += win
    wsum[wsum < 1e-6] = 1e-6
    return (out / wsum).astype(np.float32)


def _frame_energy(x, frame):
    n = len(x) // frame
    if n < 1:
        return x, None
    frames = x[:n * frame].reshape(n, frame)
    energy = np.sqrt((frames ** 2).mean(axis=1))
    return frames, energy


def prep_speech(audio, samplerate=16000, target_p=0.45, margin=2.2,
                min_floor=0.003, keep_pad_ms=160):
    """High-pass -> mild denoise -> hysteresis gate -> normalize (float32)."""
    a = np.asarray(audio, dtype=np.float32).flatten()
    if a.size < samplerate // 10:
        return a
    a = a - a.mean()                                   # 1) remove DC
    a = _highpass_fft(a, samplerate=samplerate)        # 2) strip fan/desk rumble
    a = _mild_denoise(a)                               # 3) gentle stationary denoise

    frame = max(1, int(0.02 * samplerate))             # 20 ms frames
    frames, energy = _frame_energy(a, frame)
    if energy is None or energy.size < 3:
        return _normalize(a, target_p)

    # noise floor = low percentile; gate well above it
    noise = float(np.percentile(energy, 20))
    thresh = max(noise * margin, min_floor)

    # hysteresis: open gate above thresh, close well below (avoids chopping)
    open_t = thresh
    close_t = thresh * 0.55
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

    gated = frames[m].flatten()                        # 4) trim background
    if gated.size < samplerate // 20:
        gated = a
    return _normalize(gated, target_p)                 # 5) normalize (AGC)


def _normalize(x, target_p):
    p = float(np.percentile(np.abs(x), 95))
    if p < 1e-6:
        return np.clip(x, -1, 1).astype(np.float32)
    return np.clip(x * (target_p / p), -1.0, 1.0).astype(np.float32)
