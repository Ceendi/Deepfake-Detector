"""RawBoost data augmentation for audio deepfake / anti-spoofing detection.

Reference:
    H. Tak, M. Kamble, J. Patino, M. Todisco, and N. Evans,
    "RawBoost: A Raw Data Boosting and Augmentation Method applied to
    Automatic Speaker Verification Anti-Spoofing", ICASSP 2022.

Implements the three canonical RawBoost algorithms (LnL, ISD, SSI) plus
standard channel/codec augmentations (telephony 8 kHz band-limit, random gain)
in pure NumPy/SciPy so CPU data loading stays fast without introducing
vocoder-like phase artifacts (unlike pitch shift / time stretch).
"""

import numpy as np
from scipy import signal


def _rand_range(rng: np.random.Generator, low: float, high: float) -> float:
    return float(rng.uniform(low, high))


def _norm_wav(x: np.ndarray) -> np.ndarray:
    peak = np.max(np.abs(x))
    if peak > 1e-8:
        return x / peak
    return x


def _gen_notch_coeffs(
    n_bands: int,
    min_f: float,
    max_f: float,
    min_bw: float,
    max_bw: float,
    min_coeff: int,
    max_coeff: int,
    min_g: float,
    max_g: float,
    fs: int,
    rng: np.random.Generator,
) -> np.ndarray:
    b = np.array([1.0], dtype=np.float64)
    for _ in range(n_bands):
        fc = _rand_range(rng, min_f, max_f)
        bw = _rand_range(rng, min_bw, max_bw)
        c = int(rng.integers(min_coeff, max_coeff + 1))
        if c % 2 == 0:
            c += 1
        f1 = max(fc - bw / 2.0, 1.0 / 1000.0)
        f2 = min(fc + bw / 2.0, fs / 2.0 - 1.0 / 1000.0)
        if f1 >= f2:
            continue
        b = np.convolve(
            signal.firwin(c, [f1, f2], window="hamming", fs=fs),
            b,
        )
    g = _rand_range(rng, min_g, max_g)
    _, h = signal.freqz(b, 1, fs=fs)
    b = (10.0 ** (g / 20.0)) * b / (np.max(np.abs(h)) + 1e-8)
    b[0] = b[0] - 1.0
    return b


def _filter_fir(x: np.ndarray, b: np.ndarray) -> np.ndarray:
    n = b.shape[0] + 1
    xpad = np.pad(x, (0, n), mode="constant")
    y = signal.lfilter(b, 1.0, xpad)
    return y[int(n / 2) : int(n / 2) + x.shape[0]]


def lnl_convolutive_noise(
    x: np.ndarray,
    fs: int = 16000,
    n_f: int = 5,
    n_bands: int = 5,
    min_f: float = 20.0,
    max_f: float = 8000.0,
    min_bw: float = 100.0,
    max_bw: float = 1000.0,
    min_coeff: int = 10,
    max_coeff: int = 100,
    min_g: float = 0.0,
    max_g: float = 0.0,
    min_bias_lin_nonlin: float = 5.0,
    max_bias_lin_nonlin: float = 20.0,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """Algorithm 1: Linear and non-linear convolutive noise (channel/mic distortion)."""
    if rng is None:
        rng = np.random.default_rng(42)
    x64 = x.astype(np.float64, copy=False)
    y = np.zeros_like(x64)
    for i in range(n_f):
        if i == 1:
            min_g2 = min_g - max_bias_lin_nonlin
            max_g2 = max_g - min_bias_lin_nonlin
        else:
            min_g2 = min_g
            max_g2 = max_g
        b = _gen_notch_coeffs(
            n_bands, min_f, max_f, min_bw, max_bw,
            min_coeff, max_coeff, min_g2, max_g2, fs, rng,
        )
        y = y + _filter_fir(np.power(x64, i + 1), b)
    y = y - np.mean(y)
    y = _norm_wav(y)
    return y.astype(np.float32)


def isd_additive_noise(
    x: np.ndarray,
    p_percent: float = 10.0,
    g_sd: float = 2.0,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """Algorithm 2: Impulsive signal-dependent additive noise."""
    if rng is None:
        rng = np.random.default_rng(42)
    beta = int(_rand_range(rng, 0.0, p_percent))
    n = x.shape[0]
    n_pts = int(n * (beta / 100.0))
    if n_pts <= 0:
        return x.astype(np.float32, copy=False)
    y = x.astype(np.float64, copy=True)
    idx = rng.integers(0, n, size=n_pts)
    f_r = ((2.0 * rng.random(n_pts)) - 1.0) * ((2.0 * rng.random(n_pts)) - 1.0)
    y[idx] += g_sd * x[idx] * f_r
    y = _norm_wav(y)
    return y.astype(np.float32)


def ssi_additive_noise(
    x: np.ndarray,
    fs: int = 16000,
    snr_min: float = 10.0,
    snr_max: float = 40.0,
    n_bands: int = 5,
    min_f: float = 20.0,
    max_f: float = 8000.0,
    min_bw: float = 100.0,
    max_bw: float = 1000.0,
    min_coeff: int = 10,
    max_coeff: int = 100,
    min_g: float = 0.0,
    max_g: float = 0.0,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """Algorithm 3: Stationary signal-independent colored additive noise."""
    if rng is None:
        rng = np.random.default_rng(42)
    x64 = x.astype(np.float64, copy=False)
    noise = rng.normal(0.0, 1.0, size=x64.shape[0])
    b = _gen_notch_coeffs(
        n_bands, min_f, max_f, min_bw, max_bw,
        min_coeff, max_coeff, min_g, max_g, fs, rng,
    )
    noise = _filter_fir(noise, b)
    noise = _norm_wav(noise)
    snr = _rand_range(rng, snr_min, snr_max)
    noise = noise / (np.linalg.norm(noise, 2) + 1e-8) * (np.linalg.norm(x64, 2) + 1e-8) / (10.0 ** (snr / 20.0))
    return (x64 + noise).astype(np.float32)


def telephony_bandlimit(
    x: np.ndarray,
    fs: int = 16000,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """Simulate narrowband telephony / VoIP / messaging codec bandwidth loss (e.g. 8 kHz)."""
    if rng is None:
        rng = np.random.default_rng(42)
    # Low-pass between 3200 Hz and 6800 Hz + optional mild mu-law companding
    cutoff = _rand_range(rng, 3200.0, 6800.0)
    sos = signal.butter(4, cutoff / (fs / 2.0), btype="low", output="sos")
    y = signal.sosfiltfilt(sos, x.astype(np.float64))
    if rng.random() < 0.5:
        # 8-bit mu-law quantization simulation (G.711 telephony)
        mu = 255.0
        peak = np.max(np.abs(y)) + 1e-8
        yn = np.clip(y / peak, -1.0, 1.0)
        encoded = np.sign(yn) * np.log1p(mu * np.abs(yn)) / np.log1p(mu)
        quant = np.round(encoded * 127.0) / 127.0
        y = np.sign(quant) * (1.0 / mu) * ((1.0 + mu) ** np.abs(quant) - 1.0) * peak
    return y.astype(np.float32)


class RawBoostAugmenter:
    """Fast anti-spoofing augmentation pipeline for training waveforms at 16 kHz.

    Combines canonical RawBoost (LnL + ISD / SSI) with telephony band-limiting
    and random gain. Leaves a clean fraction untouched so studio recordings
    remain in-distribution as well.
    """

    def __init__(
        self,
        fs: int = 16000,
        p_rawboost: float = 0.65,
        p_telephony: float = 0.25,
        p_gain: float = 0.5,
        seed: int = 42,
    ):
        self.fs = fs
        self.p_rawboost = p_rawboost
        self.p_telephony = p_telephony
        self.p_gain = p_gain
        self.seed = seed
        self._rng_pid: int | None = None
        self._rng: np.random.Generator | None = None

    def _get_rng(self) -> np.random.Generator:
        import os

        pid = os.getpid()
        if self._rng is None or self._rng_pid != pid:
            self._rng_pid = pid
            self._rng = np.random.default_rng(self.seed + pid)
        return self._rng

    def __call__(self, x: np.ndarray) -> np.ndarray:
        rng = self._get_rng()
        y = x.astype(np.float32, copy=True)

        if rng.random() < self.p_rawboost:
            # Sample between LnL+ISD (Algo 5, strongest for DF/in-the-wild), SSI (Algo 3), or LnL+SSI
            choice = rng.random()
            if choice < 0.55:
                y = lnl_convolutive_noise(y, fs=self.fs, n_f=3, rng=rng)
                y = isd_additive_noise(y, rng=rng)
            elif choice < 0.80:
                y = ssi_additive_noise(y, fs=self.fs, snr_min=10.0, snr_max=35.0, rng=rng)
            else:
                y = lnl_convolutive_noise(y, fs=self.fs, n_f=3, rng=rng)
                y = ssi_additive_noise(y, fs=self.fs, snr_min=12.0, snr_max=35.0, rng=rng)

        if rng.random() < self.p_telephony:
            y = telephony_bandlimit(y, fs=self.fs, rng=rng)

        if rng.random() < self.p_gain:
            gain_db = _rand_range(rng, -12.0, 6.0)
            y = y * (10.0 ** (gain_db / 20.0))

        # Safety guard against NaNs / extreme spikes
        y = np.nan_to_num(y, nan=0.0, posinf=1.0, neginf=-1.0)
        return np.clip(y, -1.0, 1.0).astype(np.float32)
