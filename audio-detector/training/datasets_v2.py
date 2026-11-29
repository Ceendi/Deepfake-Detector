"""Balanced, multi-domain, multi-duration audio deepfake DataModule (v2).

Key improvements over legacy `datasets.py`:
  1. Per-source stratified 1:1 REAL:FAKE sampling (re-sampled every epoch across
     full generator pools) -> eliminates WaveFake single-speaker & ITW 13:1 shortcuts.
  2. Uses leak-free CSV splits from `build_splits.py` (speaker-disjoint ITW/CodecFake,
     generator-disjoint MLAAD-tiny EN, untouched ASVspoof 2019 eval).
  3. RMS leading/trailing silence trimming -> removes silence-duration shortcuts.
  4. Multi-duration batching ({1.5s, 2.0s, 3.0s, 4.0s}) -> learns rich 3-4s context
     while remaining robust on short 1-2s user clips.
  5. Canonical RawBoost + telephony band-limiting augmentations (fast pure NumPy).
  6. Cached `torchaudio.transforms.Resample` per sample rate + persistent workers
     + pin_memory -> removes CPU bottleneck.
"""

import csv
import os
import random
from collections import defaultdict

import lightning.pytorch as pl
import numpy as np
import soundfile as sf
import torch
import torchaudio
from torch.utils.data import DataLoader, Dataset

try:
    from rawboost import RawBoostAugmenter
except ImportError:
    from training.rawboost import RawBoostAugmenter

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data")
SPLITS_DIR = os.path.join(DATA_DIR, "splits")


def trim_silence(
    wav: np.ndarray,
    top_db: float = 35.0,
    frame_len: int = 512,
    hop_len: int = 128,
    min_keep: int = 8000,
) -> np.ndarray:
    """Fast pure-NumPy leading/trailing silence trim based on frame RMS energy."""
    n = wav.shape[0]
    if n <= min_keep:
        return wav
    n_frames = 1 + (n - frame_len) // hop_len
    if n_frames <= 1:
        return wav
    # Strided framing without copies
    shape = (n_frames, frame_len)
    strides = (wav.strides[0] * hop_len, wav.strides[0])
    frames = np.lib.stride_tricks.as_strided(wav, shape=shape, strides=strides)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.max(rms))
    if peak < 1e-6:
        return wav
    thresh = peak * (10.0 ** (-top_db / 20.0))
    active = np.flatnonzero(rms > thresh)
    if active.size == 0:
        return wav
    start = max(0, int(active[0]) * hop_len)
    end = min(n, int(active[-1]) * hop_len + frame_len)
    if end - start < min_keep:
        center = (start + end) // 2
        start = max(0, center - min_keep // 2)
        end = min(n, start + min_keep)
    return wav[start:end]


def _load_csv_rows(csv_path: str) -> list[tuple[str, int, str, str]]:
    """Returns list of (abs_path, label, source, generator)."""
    rows = []
    if not os.path.exists(csv_path):
        return rows
    with open(csv_path, "r", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            rows.append((os.path.join(DATA_DIR, r["path"]), int(r["label"]), r["source"], r["generator"]))
    return rows


def _sample_balanced_by_generator(
    items: list[tuple[str, int, str, str]],
    target_n: int,
    rng: random.Random,
) -> list[tuple[str, int, str, str]]:
    """Sample `target_n` items uniformly across distinct generators in `items`."""
    if not items or target_n <= 0:
        return []
    by_gen = defaultdict(list)
    for row in items:
        by_gen[row[3]].append(row)
    gens = sorted(by_gen.keys())
    if len(gens) == 1:
        if len(items) >= target_n:
            return rng.sample(items, target_n)
        return rng.choices(items, k=target_n)

    per_gen = target_n // len(gens)
    remainder = target_n % len(gens)
    out = []
    for i, g in enumerate(gens):
        pool = by_gen[g]
        k = per_gen + (1 if i < remainder else 0)
        if len(pool) >= k:
            out.extend(rng.sample(pool, k))
        else:
            out.extend(pool)
            out.extend(rng.choices(pool, k=k - len(pool)))
    return out


class MultiSourceTrainDataset(Dataset):
    """Per-source 1:1 balanced dataset that draws fresh files from full generator pools.

    Uses fixed generator-stratified slots so `persistent_workers=True` on Windows
    avoids worker respawn overhead while still covering the entire dataset across epochs.
    """

    DEFAULT_SOURCE_BUDGETS: dict[str, tuple[int, int]] = {  # noqa: RUF012
        # source_csv: (real_per_epoch, fake_per_epoch)
        "asvspoof_train.csv": (2580, 2580),
        "itw_train.csv": (5000, 5000),
        "ljspeech_wavefake_train.csv": (4000, 4000),
        "mlaad_en_train.csv": (4500, 4500),
        "codecfake_train.csv": (3000, 3000),
    }

    def __init__(
        self,
        splits_dir: str = SPLITS_DIR,
        source_budgets: dict[str, tuple[int, int]] | None = None,
        target_sr: int = 16000,
        max_window_sec: float = 4.0,
        augmenter: RawBoostAugmenter | None = None,
        trim_sil: bool = True,
        seed: int = 42,
    ):
        self.target_sr = target_sr
        self.max_samples = round(max_window_sec * target_sr)
        self.augmenter = augmenter
        self.trim_sil = trim_sil
        self.resamplers: dict[int, torchaudio.transforms.Resample] = {}
        self.budgets = source_budgets or self.DEFAULT_SOURCE_BUDGETS

        # Build generator pools: (source_name, label, generator) -> list[abs_path]
        self.gen_pools: dict[tuple[str, int, str], list[str]] = defaultdict(list)
        self.slots: list[tuple[str, int, str]] = []
        summary = []

        for csv_name, (n_r, n_f) in self.budgets.items():
            rows = _load_csv_rows(os.path.join(splits_dir, csv_name))
            reals = [r for r in rows if r[1] == 0]
            fakes = [r for r in rows if r[1] == 1]
            if not reals or not fakes:
                print(f"  [WARN] Skipping {csv_name}: reals={len(reals)}, fakes={len(fakes)}")
                continue

            src_name = reals[0][2]
            for fpath, lbl, src, gen in reals + fakes:
                self.gen_pools[(src, lbl, gen)].append(fpath)

            real_gens = sorted({r[3] for r in reals})
            fake_gens = sorted({r[3] for r in fakes})

            # Distribute slots evenly across generators within each class
            for i in range(n_r):
                self.slots.append((src_name, 0, real_gens[i % len(real_gens)]))
            for i in range(n_f):
                self.slots.append((src_name, 1, fake_gens[i % len(fake_gens)]))

            summary.append(
                f"{src_name}: {n_r}R/{n_f}F (pool {len(reals)}R/{len(fakes)}F, {len(fake_gens)} fake gens)"
            )

        rng = random.Random(seed)
        rng.shuffle(self.slots)
        print(f"  [Train epoch] total={len(self.slots)} | " + " | ".join(summary))

    def __len__(self) -> int:
        return len(self.slots)

    def __getitem__(self, idx: int):
        source, label, gen = self.slots[idx]
        pool = self.gen_pools[(source, label, gen)]
        fpath = pool[random.randrange(len(pool))]
        try:
            audio, sr = sf.read(fpath, dtype="float32")
        except (OSError, RuntimeError, ValueError):
            return self.__getitem__(random.randrange(len(self.slots)))

        if audio.ndim == 2:
            audio = audio.mean(axis=1)
        if self.trim_sil:
            audio = trim_silence(audio)

        wav = torch.from_numpy(np.ascontiguousarray(audio, dtype=np.float32))
        if sr != self.target_sr:
            if sr not in self.resamplers:
                self.resamplers[sr] = torchaudio.transforms.Resample(sr, self.target_sr)
            wav = self.resamplers[sr](wav.unsqueeze(0)).squeeze(0)

        # Crop or repeat-pad to max_samples (collator may crop shorter for multi-duration batch)
        n = wav.shape[0]
        if n > self.max_samples:
            start = torch.randint(0, n - self.max_samples + 1, (1,)).item()
            wav = wav[start : start + self.max_samples]
        elif n < self.max_samples:
            if n > 0:
                reps = (self.max_samples + n - 1) // n
                wav = wav.repeat(reps)[: self.max_samples]
            else:
                wav = torch.zeros(self.max_samples, dtype=torch.float32)

        if self.augmenter is not None:
            wav = torch.from_numpy(self.augmenter(wav.numpy()))

        return wav, torch.tensor(label, dtype=torch.float32), source


class MultiDomainValDataset(Dataset):
    """Fixed, deterministic multi-domain validation set across ITW, MLAAD, CodecFake, ASVspoof dev."""

    DEFAULT_VAL_CAPS: dict[str, tuple[int, int]] = {  # noqa: RUF012
        "itw_val.csv": (1500, 1500),
        "mlaad_en_val.csv": (1500, 1500),
        "codecfake_val.csv": (1000, 1000),
        "asvspoof_dev.csv": (1000, 1000),
    }

    def __init__(
        self,
        splits_dir: str = SPLITS_DIR,
        val_caps: dict[str, tuple[int, int]] | None = None,
        target_sr: int = 16000,
        window_sec: float = 3.0,
        trim_sil: bool = True,
        seed: int = 42,
    ):
        self.target_sr = target_sr
        self.num_samples = round(window_sec * target_sr)
        self.trim_sil = trim_sil
        self.resamplers: dict[int, torchaudio.transforms.Resample] = {}

        caps = val_caps or self.DEFAULT_VAL_CAPS
        rng = random.Random(seed)
        samples = []
        summary = []
        for csv_name, (max_r, max_f) in caps.items():
            rows = _load_csv_rows(os.path.join(splits_dir, csv_name))
            reals = [r for r in rows if r[1] == 0]
            fakes = [r for r in rows if r[1] == 1]
            if not reals or not fakes:
                continue
            chosen_r = rng.sample(reals, min(len(reals), max_r))
            chosen_f = _sample_balanced_by_generator(fakes, min(len(fakes), max_f), rng)
            samples.extend(chosen_r)
            samples.extend(chosen_f)
            summary.append(f"{csv_name.replace('.csv','')}: {len(chosen_r)}R/{len(chosen_f)}F")
        self.samples = samples
        print(f"  [Val multi-domain] total={len(self.samples)} | " + " | ".join(summary))

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int):
        fpath, label, source, _gen = self.samples[idx]
        audio, sr = sf.read(fpath, dtype="float32")
        if audio.ndim == 2:
            audio = audio.mean(axis=1)
        if self.trim_sil:
            audio = trim_silence(audio)

        wav = torch.from_numpy(np.ascontiguousarray(audio, dtype=np.float32))
        if sr != self.target_sr:
            if sr not in self.resamplers:
                self.resamplers[sr] = torchaudio.transforms.Resample(sr, self.target_sr)
            wav = self.resamplers[sr](wav.unsqueeze(0)).squeeze(0)

        n = wav.shape[0]
        if n > self.num_samples:
            start = (n - self.num_samples) // 2
            wav = wav[start : start + self.num_samples]
        elif n < self.num_samples:
            if n > 0:
                reps = (self.num_samples + n - 1) // n
                wav = wav.repeat(reps)[: self.num_samples]
            else:
                wav = torch.zeros(self.num_samples, dtype=torch.float32)

        return wav, torch.tensor(label, dtype=torch.float32), source


class MultiDurationCollator:
    """Collate function that randomly crops each training batch to {1.5, 2.0, 3.0, 4.0}s."""

    def __init__(
        self,
        target_sr: int = 16000,
        durations_sec: tuple[float, ...] = (1.5, 2.0, 3.0, 4.0),
        probs: tuple[float, ...] = (0.15, 0.20, 0.40, 0.25),
    ):
        self.lengths = [round(d * target_sr) for d in durations_sec]
        self.probs = probs

    def __call__(self, batch):
        wavs, labels, sources = zip(*batch)
        batch_wav = torch.stack(wavs, dim=0)
        batch_lbl = torch.stack(labels, dim=0)
        target_len = random.choices(self.lengths, weights=self.probs, k=1)[0]
        cur_len = batch_wav.shape[1]
        if target_len < cur_len:
            start = random.randint(0, cur_len - target_len)
            batch_wav = batch_wav[:, start : start + target_len]
        return batch_wav, batch_lbl, list(sources)


class DeepfakeDataModuleV2(pl.LightningDataModule):
    def __init__(
        self,
        splits_dir: str = SPLITS_DIR,
        batch_size: int = 8,
        val_batch_size: int = 24,
        num_workers: int = 4,
        target_sr: int = 16000,
        val_window_sec: float = 3.0,
        multi_duration: bool = True,
        use_rawboost: bool = True,
    ):
        super().__init__()
        self.splits_dir = splits_dir
        self.batch_size = batch_size
        self.val_batch_size = val_batch_size
        self.num_workers = num_workers
        self.target_sr = target_sr
        self.val_window_sec = val_window_sec
        self.multi_duration = multi_duration
        self.augmenter = RawBoostAugmenter(fs=target_sr) if use_rawboost else None
        self.collator = MultiDurationCollator(target_sr=target_sr) if multi_duration else None

    def setup(self, stage=None):
        if stage == "fit" or stage is None:
            self.train_dataset = MultiSourceTrainDataset(
                splits_dir=self.splits_dir,
                target_sr=self.target_sr,
                max_window_sec=4.0,
                augmenter=self.augmenter,
            )
            self.val_dataset = MultiDomainValDataset(
                splits_dir=self.splits_dir,
                target_sr=self.target_sr,
                window_sec=self.val_window_sec,
            )

    def train_dataloader(self):
        return DataLoader(
            self.train_dataset,
            batch_size=self.batch_size,
            shuffle=True,
            num_workers=self.num_workers,
            pin_memory=True,
            persistent_workers=self.num_workers > 0,
            drop_last=True,
            collate_fn=self.collator,
        )

    def val_dataloader(self):
        return DataLoader(
            self.val_dataset,
            batch_size=self.val_batch_size,
            shuffle=False,
            num_workers=self.num_workers,
            pin_memory=True,
            persistent_workers=self.num_workers > 0,
        )
