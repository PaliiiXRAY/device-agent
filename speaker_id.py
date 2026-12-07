"""Lightweight offline speaker verification (numpy + scipy, zero cloud keys).

Extracts a speaker embedding from active speech frames:
  - 20 MFCCs (mean + standard deviation across voiced/active frames, CMVN)
  - median fundamental pitch (F0 via frame autocorrelation, 75-350 Hz)

When a voiceprint is enrolled in `data/voiceprint.json`, `verify(audio)` checks
whether an incoming utterance matches the enrolled speaker's voice, blocking
other voices in the room or TV audio. If no voiceprint is enrolled yet, it
passes through cleanly so new setups are never locked out.
"""

import json
import os
from datetime import datetime

import numpy as np

import config

VOICEPRINT_PATH = os.path.join(config.DATA_DIR, "voiceprint.json")
DEFAULT_THRESHOLD = float(os.getenv("SPEAKER_THRESHOLD", "0.78"))


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _mel_filterbank(sr: int = 16000, n_fft: int = 512, n_mels: int = 26) -> np.ndarray:
    low_mel = _hz_to_mel(np.array([80.0]))[0]
    high_mel = _hz_to_mel(np.array([sr / 2.0 * 0.95]))[0]
    mels = np.linspace(low_mel, high_mel, n_mels + 2)
    hz = _mel_to_hz(mels)
    bins = np.floor((n_fft + 1) * hz / sr).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center > left:
            for k in range(left, min(center, fb.shape[1])):
                fb[m - 1, k] = (k - left) / (center - left)
        if right > center:
            for k in range(center, min(right, fb.shape[1])):
                fb[m - 1, k] = (right - k) / (right - center)
    return fb


_FB_CACHE: dict[tuple[int, int, int], np.ndarray] = {}


def _get_fb(sr: int = 16000, n_fft: int = 512, n_mels: int = 26) -> np.ndarray:
    key = (sr, n_fft, n_mels)
    if key not in _FB_CACHE:
        _FB_CACHE[key] = _mel_filterbank(sr, n_fft, n_mels)
    return _FB_CACHE[key]


def _estimate_f0(frame: np.ndarray, sr: int = 16000) -> float | None:
    """Autocorrelation pitch estimate in 75-350 Hz for voiced frames."""
    x = frame - frame.mean()
    energy = float(np.dot(x, x))
    if energy < 1e-6:
        return None
    ac = np.correlate(x, x, mode="full")[len(x) - 1:]
    min_lag = max(1, int(sr / 350))
    max_lag = min(len(ac) - 1, int(sr / 75))
    if max_lag <= min_lag:
        return None
    peak_idx = int(np.argmax(ac[min_lag:max_lag])) + min_lag
    clarity = float(ac[peak_idx] / (ac[0] + 1e-9))
    if clarity < 0.35:
        return None
    return float(sr / peak_idx)


def extract_embedding(audio: np.ndarray, sr: int = 16000) -> dict | None:
    """Compute a normalized MFCC + F0 speaker embedding from 16 kHz audio."""
    from scipy.fft import dct

    x = np.asarray(audio, dtype=np.float32).flatten()
    if x.size < int(sr * 0.4):
        return None
    x = x - x.mean()
    # Pre-emphasis
    x = np.append(x[0], x[1:] - 0.97 * x[:-1])

    n_fft, hop = 512, 160  # 32 ms window, 10 ms hop
    if x.size < n_fft:
        return None
    win = np.hamming(n_fft).astype(np.float32)
    starts = range(0, len(x) - n_fft, hop)
    frames = np.stack([x[i:i + n_fft] for i in starts])
    rms = np.sqrt((frames ** 2).mean(axis=1))
    # Keep only active speech frames above 35% of 85th-percentile RMS
    gate = max(1e-4, float(np.percentile(rms, 85)) * 0.35)
    active = frames[rms >= gate]
    if len(active) < 8:
        active = frames

    spec = np.abs(np.fft.rfft(active * win, axis=1)) ** 2
    fb = _get_fb(sr, n_fft, 26)
    mel_e = np.log(np.maximum(spec @ fb.T, 1e-9))
    mfcc = dct(mel_e, type=2, axis=1, norm="ortho")[:, 1:21]  # skip c0 (overall energy)

    # Cepstral mean + std captures vocal-tract timbre independently of loudness
    mean_v = mfcc.mean(axis=0)
    std_v = mfcc.std(axis=0)
    vec = np.concatenate([mean_v, std_v * 0.5]).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    if norm < 1e-6:
        return None
    vec = vec / norm

    f0s = [p for f in active[::2] if (p := _estimate_f0(f, sr)) is not None]
    f0_med = float(np.median(f0s)) if len(f0s) >= 3 else None
    return {"vec": vec.tolist(), "f0": f0_med, "frames": int(len(active))}


def is_enrolled() -> bool:
    return os.path.exists(VOICEPRINT_PATH)


def load_voiceprint() -> dict | None:
    if not is_enrolled():
        return None
    try:
        with open(VOICEPRINT_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def enroll_samples(clips: list[np.ndarray], sr: int = 16000) -> dict:
    """Build and persist the enrolled speaker voiceprint from >=1 speech clips."""
    embs = [e for c in clips if (e := extract_embedding(c, sr)) is not None]
    if not embs:
        return {"ok": False, "error": "Not enough clear speech to enroll."}
    vecs = np.array([e["vec"] for e in embs], dtype=np.float32)
    centroid = vecs.mean(axis=0)
    centroid = centroid / max(1e-8, float(np.linalg.norm(centroid)))
    f0s = [e["f0"] for e in embs if e["f0"] is not None]
    data = {
        "vec": centroid.tolist(),
        "f0": float(np.median(f0s)) if f0s else None,
        "samples": len(embs),
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
    os.makedirs(os.path.dirname(VOICEPRINT_PATH), exist_ok=True)
    with open(VOICEPRINT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return {"ok": True, "samples": len(embs), "f0": data["f0"]}


def clear() -> str:
    if os.path.exists(VOICEPRINT_PATH):
        os.remove(VOICEPRINT_PATH)
        return "Speaker voiceprint cleared."
    return "No voiceprint was enrolled."


def status() -> dict:
    vp = load_voiceprint()
    if not vp:
        return {"enrolled": False, "samples": 0, "f0": None}
    return {"enrolled": True, "samples": vp.get("samples", 0),
            "f0": vp.get("f0"), "updated": vp.get("updated")}


def verify(audio: np.ndarray, sr: int = 16000, threshold: float = DEFAULT_THRESHOLD) -> dict:
    """Compare `audio` against the enrolled voiceprint.
    Returns {'match': bool, 'score': float, 'enrolled': bool, 'reason': str}."""
    vp = load_voiceprint()
    if not vp:
        return {"match": True, "score": 1.0, "enrolled": False, "reason": "not enrolled"}
    emb = extract_embedding(audio, sr)
    if emb is None:
        return {"match": False, "score": 0.0, "enrolled": True, "reason": "insufficient speech"}
    ref = np.asarray(vp["vec"], dtype=np.float32)
    cur = np.asarray(emb["vec"], dtype=np.float32)
    if ref.shape != cur.shape:
        return {"match": True, "score": 1.0, "enrolled": True, "reason": "dim mismatch"}
    cos = float(np.dot(ref, cur))
    # Gentle F0 sanity penalty only for large pitch divergence (> 55 Hz, e.g. child/opposite sex/TV)
    f0_penalty = 0.0
    if vp.get("f0") and emb.get("f0"):
        diff = abs(float(vp["f0"]) - float(emb["f0"]))
        if diff > 55.0:
            f0_penalty = min(0.18, (diff - 55.0) / 300.0)
    score = round(max(0.0, min(1.0, cos - f0_penalty)), 3)
    ok = score >= threshold
    return {
        "match": ok,
        "score": score,
        "enrolled": True,
        "reason": "matched" if ok else f"speaker mismatch ({score:.2f} < {threshold:.2f})",
    }
