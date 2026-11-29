"""Unified evaluation benchmark for current and new audio deepfake detectors.

Evaluates models across multiple leak-free generalization benchmarks:
  - ASVspoof 2019 LA eval (13 unseen attacks A07-A19)
  - In-the-Wild val (12 held-out speakers, speaker-disjoint)
  - MLAAD-tiny EN val (14 held-out modern 2023-2025 TTS models, generator-disjoint)
  - CodecFake val (held-out VCTK speakers across 6 neural audio codecs)

Supports:
  - Legacy Wav2Vec2 checkpoint (`--model legacy_w2v2 --ckpt ...`)
  - Legacy Mel-ResNet+GRU checkpoint (`--model legacy_mel --ckpt ...`)
  - New WavLM-Base+ / SSL checkpoint (`--model wavlm --ckpt ...`)
  - New LFCC/LogSpec CNN checkpoint (`--model lfcc_cnn --ckpt ...`)
  - Any exported ONNX model (`--model onnx --ckpt path/to/model.onnx`)

Usage:
  uv run python eval_models.py --model legacy_w2v2 --ckpt checkpoints/w2v2/w2v2_model-epoch=03-val_eer=0.0035.ckpt --window_sec 1.0
  uv run python eval_models.py --model legacy_mel  --ckpt checkpoints/mel_resnet/mel_model-epoch=49-val_eer=0.0816.ckpt --window_sec 1.0
"""

import argparse
import csv
import os
import time
from collections import defaultdict

import numpy as np
import soundfile as sf
import torch
import torchaudio
from sklearn.metrics import roc_auc_score, roc_curve
from torch.utils.data import DataLoader, Dataset

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data")
SPLITS_DIR = os.path.join(DATA_DIR, "splits")


def compute_metrics(y_true: np.ndarray, y_score: np.ndarray) -> dict:
    fpr, tpr, thresholds = roc_curve(y_true, y_score)
    fnr = 1.0 - tpr
    idx = int(np.nanargmin(np.abs(fnr - fpr)))
    eer = float((fpr[idx] + fnr[idx]) / 2.0)
    eer_thresh = float(thresholds[idx])
    auc = float(roc_auc_score(y_true, y_score))
    preds_05 = (y_score >= 0.5).astype(int)
    acc_05 = float((preds_05 == y_true).mean())
    preds_eer = (y_score >= eer_thresh).astype(int)
    acc_eer = float((preds_eer == y_true).mean())
    fp_rate_05 = float(((preds_05 == 1) & (y_true == 0)).sum() / max(1, (y_true == 0).sum()))
    fn_rate_05 = float(((preds_05 == 0) & (y_true == 1)).sum() / max(1, (y_true == 1).sum()))
    return {
        "eer": eer,
        "auc": auc,
        "acc@0.5": acc_05,
        "acc@eer": acc_eer,
        "fpr@0.5": fp_rate_05,
        "fnr@0.5": fn_rate_05,
        "eer_thresh": eer_thresh,
    }


class EvalSplitDataset(Dataset):
    def __init__(self, csv_path: str, window_sec: float = 3.0, target_sr: int = 16000, max_samples: int = 0):
        self.target_sr = target_sr
        self.num_samples = int(round(window_sec * target_sr))
        self.resamplers: dict[int, torchaudio.transforms.Resample] = {}
        rows = []
        with open(csv_path, "r", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                rows.append((os.path.join(DATA_DIR, r["path"]), int(r["label"]), r["generator"]))
        if max_samples > 0 and len(rows) > max_samples:
            # Deterministic stratified cap preserving REAL:FAKE ratio
            rng = np.random.default_rng(42)
            reals = [r for r in rows if r[1] == 0]
            fakes = [r for r in rows if r[1] == 1]
            n_real = min(len(reals), max_samples // 2)
            n_fake = min(len(fakes), max_samples - n_real)
            r_idx = rng.choice(len(reals), size=n_real, replace=False)
            f_idx = rng.choice(len(fakes), size=n_fake, replace=False)
            rows = [reals[i] for i in r_idx] + [fakes[i] for i in f_idx]
        self.rows = rows

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, idx: int):
        fpath, label, gen = self.rows[idx]
        audio, sr = sf.read(fpath, dtype="float32")
        if audio.ndim == 2:
            audio = audio.mean(axis=1)
        wav = torch.from_numpy(audio)
        if sr != self.target_sr:
            if sr not in self.resamplers:
                self.resamplers[sr] = torchaudio.transforms.Resample(sr, self.target_sr)
            wav = self.resamplers[sr](wav.unsqueeze(0)).squeeze(0)
        n = wav.shape[0]
        if n > self.num_samples:
            start = (n - self.num_samples) // 2
            wav = wav[start : start + self.num_samples]
        elif n < self.num_samples:
            # Repeat-pad short clips rather than zero-padding dead silence
            if n > 0:
                reps = (self.num_samples + n - 1) // n
                wav = wav.repeat(reps)[: self.num_samples]
            else:
                wav = torch.zeros(self.num_samples, dtype=torch.float32)
        return wav, label, gen


def load_predictor(model_type: str, ckpt_path: str, device: str):
    if model_type == "legacy_w2v2":
        from train_w2v2 import Wav2Vec2LightningModule
        m = Wav2Vec2LightningModule.load_from_checkpoint(ckpt_path, map_location="cpu")
        m.eval().to(device)
        return lambda x: torch.sigmoid(m(x.to(device)).squeeze(-1)).float().cpu().numpy()

    if model_type == "legacy_mel":
        from train_mel import MelCNNLightningModule
        m = MelCNNLightningModule.load_from_checkpoint(ckpt_path, map_location="cpu")
        m.eval().to(device)
        return lambda x: torch.sigmoid(m(x.to(device)).squeeze(-1)).float().cpu().numpy()

    if model_type == "wavlm":
        from train_wavlm import WavLMLightningModule
        m = WavLMLightningModule.load_from_checkpoint(ckpt_path, map_location="cpu", pretrained=False)
        m.eval().to(device)
        return lambda x: torch.sigmoid(m(x.to(device)).squeeze(-1)).float().cpu().numpy()

    if model_type == "lfcc_cnn":
        from train_lfcc import LFCCLightningModule
        m = LFCCLightningModule.load_from_checkpoint(ckpt_path, map_location="cpu")
        m.eval().to(device)
        return lambda x: torch.sigmoid(m(x.to(device)).squeeze(-1)).float().cpu().numpy()

    if model_type == "onnx":
        import onnxruntime as ort
        sess = ort.InferenceSession(ckpt_path, providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name
        def _run(x: torch.Tensor) -> np.ndarray:
            logits = sess.run(None, {in_name: x.numpy().astype(np.float32)})[0].reshape(-1)
            return 1.0 / (1.0 + np.exp(-logits))
        return _run

    raise ValueError(f"Unknown model_type: {model_type}")


@torch.inference_mode()
def evaluate_split(name: str, csv_path: str, predict_fn, window_sec: float, batch_size: int, num_workers: int, max_samples: int):
    if not os.path.exists(csv_path):
        print(f"  [SKIP] {name}: missing {csv_path}")
        return None
    ds = EvalSplitDataset(csv_path, window_sec=window_sec, max_samples=max_samples)
    loader = DataLoader(ds, batch_size=batch_size, shuffle=False, num_workers=num_workers, pin_memory=True)

    all_scores, all_labels, all_gens = [], [], []
    t0 = time.perf_counter()
    for wavs, labels, gens in loader:
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=torch.cuda.is_available()):
            scores = predict_fn(wavs)
        all_scores.append(scores)
        all_labels.append(labels.numpy())
        all_gens.extend(gens)
    dt = time.perf_counter() - t0

    y_score = np.concatenate(all_scores)
    y_true = np.concatenate(all_labels)
    m = compute_metrics(y_true, y_score)
    print(
        f"  {name:24s} | n={len(y_true):6d} ({dt:5.1f}s) | "
        f"EER={m['eer']*100:6.2f}% | AUC={m['auc']*100:6.2f}% | "
        f"Acc@0.5={m['acc@0.5']*100:5.2f}% (FPR={m['fpr@0.5']*100:5.2f}%, FNR={m['fnr@0.5']*100:5.2f}%)"
    )

    # Worst-5 unseen generators by false negative rate @0.5
    by_gen = defaultdict(list)
    for sc, lb, g in zip(y_score, y_true, all_gens):
        if lb == 1:
            by_gen[g].append(sc)
    if len(by_gen) > 1:
        gen_fnr = [(g, float((np.array(scs) < 0.5).mean()), len(scs)) for g, scs in by_gen.items()]
        gen_fnr.sort(key=lambda x: x[1], reverse=True)
        worst = ", ".join(f"{g}:{fnr*100:.1f}%({n})" for g, fnr, n in gen_fnr[:5])
        print(f"    -> najtrudniejsze generatory (FNR@0.5): {worst}")
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, choices=["legacy_w2v2", "legacy_mel", "wavlm", "lfcc_cnn", "onnx"])
    ap.add_argument("--ckpt", required=True)
    ap.add_argument("--model2", default=None, choices=["legacy_w2v2", "legacy_mel", "wavlm", "lfcc_cnn", "onnx"])
    ap.add_argument("--ckpt2", default=None)
    ap.add_argument("--weight", type=float, default=0.75, help="Weight of model 1 in ensemble (model 2 gets 1-weight)")
    ap.add_argument("--window_sec", type=float, default=3.0)
    ap.add_argument("--batch_size", type=int, default=32)
    ap.add_argument("--num_workers", type=int, default=4)
    ap.add_argument("--max_asv_eval", type=int, default=14000, help="0 = full 71k eval set; default 14k stratified for fast checks")
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = ap.parse_args()

    p1 = load_predictor(args.model, args.ckpt, args.device)
    if args.model2 and args.ckpt2:
        p2 = load_predictor(args.model2, args.ckpt2, args.device)
        w = args.weight
        predict_fn = lambda x: w * p1(x) + (1.0 - w) * p2(x)
        title = f"ENSEMBLE ({w:.2f}*{args.model} + {1-w:.2f}*{args.model2})"
    else:
        predict_fn = p1
        title = f"{args.model} | ckpt={os.path.basename(args.ckpt)}"

    print(f"\n=== EWALUACJA: {title} | okno={args.window_sec}s | device={args.device} ===")

    benchmarks = [
        ("ASVspoof19_eval (A07-19)", os.path.join(SPLITS_DIR, "asvspoof_eval.csv"), args.max_asv_eval),
        ("In-the-Wild (val 12spk)", os.path.join(SPLITS_DIR, "itw_val.csv"), 0),
        ("MLAAD-tiny (14 unseen)", os.path.join(SPLITS_DIR, "mlaad_en_val.csv"), 0),
        ("CodecFake (val spk)", os.path.join(SPLITS_DIR, "codecfake_val.csv"), 0),
    ]
    results = {}
    for name, path, cap in benchmarks:
        res = evaluate_split(name, path, predict_fn, args.window_sec, args.batch_size, args.num_workers, cap)
        if res:
            results[name] = res

    if results:
        mean_eer = np.mean([r["eer"] for r in results.values()]) * 100
        print(f"\n  >>> ŚREDNI EER (macro po benchmarkach): {mean_eer:.2f}%\n")


if __name__ == "__main__":
    main()
