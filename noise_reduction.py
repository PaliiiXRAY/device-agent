"""Spectral-gating noise reduction (numpy-only, offline).

Learns the background-noise spectrum from the quietest frames of a clip, then
subtracts it from every frame. Helps a noisy laptop array mic feed cleaner
audio to Whisper. No scipy/librosa/torch required.
"""
import numpy as np


def spectral_gate(audio, sr=16000, n_fft=512, hop=128,
                  noise_frac=0.15, noise_mult=1.6, prop_decrease=0.85):
    """Reduce stationary background noise (hiss/fan/hum) in a float32 clip.

    audio : 1-D float array in [-1, 1]
    returns: same-length float32 array, noise-reduced.
    """
    x = np.asarray(audio, dtype=np.float32).flatten()
    if x.size < n_fft * 2:
        return x

    window = np.hanning(n_fft).astype(np.float32)

    # frame the signal
    starts = range(0, len(x) - n_fft, hop)
    frames = np.stack([x[i:i + n_fft] * window for i in starts])

    # STFT
    spec = np.fft.rfft(frames, axis=1)
    mag = np.abs(spec)
    phase = np.angle(spec)

    # noise profile = mean magnitude of the quietest frames
    energy = mag.mean(axis=1)
    k = max(1, int(noise_frac * len(frames)))
    quiet = np.argsort(energy)[:k]
    noise_profile = mag[quiet].mean(axis=0)          # (n_bins,)

    # subtract scaled noise, but never below a floor of the original signal
    cleaned = mag - noise_mult * noise_profile[None, :]
    floor = mag * (1.0 - prop_decrease)
    cleaned = np.maximum(cleaned, floor)
    cleaned = np.maximum(cleaned, 0.0)

    # reconstruct via inverse STFT + overlap-add
    recon_frames = np.fft.irfft(cleaned * np.exp(1j * phase), n=n_fft, axis=1)
    out = np.zeros(len(x), dtype=np.float32)
    win_sum = np.zeros(len(x), dtype=np.float32)
    for idx, i in enumerate(starts):
        out[i:i + n_fft] += recon_frames[idx]
        win_sum[i:i + n_fft] += window
    win_sum[win_sum < 1e-6] = 1e-6
    return (out / win_sum).astype(np.float32)


def list_input_devices(sd):
    """Return a list of dicts describing usable input devices."""
    devs = []
    for i, d in enumerate(sd.query_devices()):
        if d.get("max_input_channels", 0) > 0:
            devs.append({
                "index": i,
                "name": d["name"],
                "channels": d["max_input_channels"],
                "default_sr": d.get("default_samplerate"),
            })
    return devs
