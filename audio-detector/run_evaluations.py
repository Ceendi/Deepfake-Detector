import argparse
import csv
import importlib
import json
import os
import random
import sys

import numpy as np
import onnxruntime as ort
import soundfile as sf
import torch
import torchaudio
from sklearn.metrics import (
    accuracy_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
    roc_curve,
)
from tqdm import tqdm

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

SAMPLE_RATE = 16000
WINDOW_SEC = 3.0
ENSEMBLE_W_WAVLM = 0.85
ENSEMBLE_W_LCNN = 0.15
ENSEMBLE_CALIBRATION_BIAS = 3.00
LCNN_CALIBRATION_BIAS = 1.04

WAVLM_CKPT = os.path.join(
    "training", "checkpoints", "wavlm_base_plus", "wavlm-v2-epoch=04-val_macro_eer=0.0222.ckpt"
)
LCNN_CKPT = os.path.join(
    "training", "checkpoints", "lcnn_logspec", "lcnn-epoch=14-val_macro_eer=0.0380.ckpt"
)
WAVLM_INT8_ONNX = os.path.join(
    "training", "checkpoints", "wavlm_base_plus", "wavlm_base_plus_int8.onnx"
)
LCNN_ONNX = os.path.join("training", "checkpoints", "lcnn_logspec", "lcnn_logspec.onnx")

_RESAMPLERS: dict[int, torchaudio.transforms.Resample] = {}


def sigmoid(x: float) -> float:
    return float(1.0 / (1.0 + np.exp(-np.clip(x, -40.0, 40.0))))


def compute_eer(y_true, y_score):
    if len(set(y_true)) < 2:
        return np.nan, np.nan
    fpr, tpr, thresholds = roc_curve(y_true, y_score)
    fnr = 1 - tpr
    idx = np.nanargmin(np.absolute(fnr - fpr))
    eer_threshold = thresholds[idx]
    eer = (fpr[idx] + fnr[idx]) / 2.0
    return float(eer), float(eer_threshold)


def load_audio(file_path, target_sr=SAMPLE_RATE, window_sec=WINDOW_SEC):
    audio_data, sr = sf.read(file_path, dtype="float32")
    if audio_data.ndim == 1:
        waveform = torch.from_numpy(audio_data).unsqueeze(0)
    else:
        waveform = torch.from_numpy(audio_data.mean(axis=1)).unsqueeze(0)

    if sr != target_sr:
        if sr not in _RESAMPLERS:
            _RESAMPLERS[sr] = torchaudio.transforms.Resample(orig_freq=sr, new_freq=target_sr)
        waveform = _RESAMPLERS[sr](waveform)

    signal = waveform.squeeze(0)
    num_samples_needed = round(window_sec * target_sr)
    current_samples = signal.shape[0]

    if current_samples > num_samples_needed:
        start_idx = (current_samples - num_samples_needed) // 2
        signal = signal[start_idx : start_idx + num_samples_needed]
    elif current_samples < num_samples_needed:
        if current_samples > 0:
            reps = (num_samples_needed + current_samples - 1) // current_samples
            signal = signal.repeat(reps)[:num_samples_needed]
        else:
            signal = torch.zeros(num_samples_needed, dtype=torch.float32)

    return signal.unsqueeze(0)


def eval_predictor(predict_prob_fn, samples, window_sec=WINDOW_SEC):
    all_preds = []
    all_targets = []
    for file_path, target in tqdm(samples, desc="Evaluating files", leave=False):
        try:
            x = load_audio(file_path, window_sec=window_sec)
            prob = predict_prob_fn(x)
            all_preds.append(prob)
            all_targets.append(target)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"[WARN] Skipping {file_path}: {exc}")
            continue

    all_preds = np.array(all_preds, dtype=np.float64)
    all_targets = np.array(all_targets, dtype=np.int64)
    binary_preds = (all_preds >= 0.5).astype(int)

    acc = float(accuracy_score(all_targets, binary_preds)) if len(all_targets) > 0 else np.nan
    prec = float(precision_score(all_targets, binary_preds, zero_division=0)) if len(all_targets) > 0 else np.nan
    rec = float(recall_score(all_targets, binary_preds, zero_division=0)) if len(all_targets) > 0 else np.nan
    f1 = float(f1_score(all_targets, binary_preds, zero_division=0)) if len(all_targets) > 0 else np.nan
    try:
        roc = float(roc_auc_score(all_targets, all_preds))
    except ValueError:
        roc = np.nan
    eer, eer_thr = compute_eer(all_targets, all_preds)

    return {
        "accuracy": acc,
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "roc_auc": roc,
        "eer": eer,
        "eer_threshold": eer_thr,
        "num_samples": len(all_targets),
    }


def get_split_samples(csv_path, data_dir, name, limit=2000):
    if not os.path.exists(csv_path):
        print(f"  -> {name}: split CSV not found ({csv_path}), skipping.")
        return []
    real = []
    fake = []
    with open(csv_path, "r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            abs_path = os.path.join(data_dir, row["path"])
            if int(row["label"]) == 0:
                real.append((abs_path, 0))
            else:
                fake.append((abs_path, 1))
    random.shuffle(real)
    random.shuffle(fake)
    if limit > 0:
        real = real[: limit // 2]
        fake = fake[: limit // 2]
    print(f"  -> {name}: {len(real)} REAL, {len(fake)} FAKE samples selected.")
    return real + fake


def build_torch_predictor(class_path: str, ckpt_path: str, device: str, bias: float = 0.0):
    mod_parts = class_path.split(".")
    model_cls = getattr(importlib.import_module(".".join(mod_parts[:-1])), mod_parts[-1])
    load_kwargs = {"map_location": device}
    if class_path.endswith("WavLMLightningModule"):
        load_kwargs["pretrained"] = False
    model = model_cls.load_from_checkpoint(ckpt_path, **load_kwargs).to(device).eval()

    def _predict(x: torch.Tensor) -> float:
        with torch.no_grad():
            logit = float(model(x.to(device)).reshape(-1)[0].item())
        return sigmoid(logit - bias)

    return _predict


def build_onnx_ensemble_predictor():
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess_w = ort.InferenceSession(WAVLM_INT8_ONNX, sess_options=opts, providers=["CPUExecutionProvider"])
    sess_l = ort.InferenceSession(LCNN_ONNX, sess_options=opts, providers=["CPUExecutionProvider"])
    in_w = sess_w.get_inputs()[0].name
    in_l = sess_l.get_inputs()[0].name

    def _predict(x: torch.Tensor) -> float:
        arr = x.numpy().astype(np.float32)
        lw = float(sess_w.run(None, {in_w: arr})[0].reshape(-1)[0])
        ll = float(sess_l.run(None, {in_l: arr})[0].reshape(-1)[0])
        return sigmoid(ENSEMBLE_W_WAVLM * lw + ENSEMBLE_W_LCNN * ll - ENSEMBLE_CALIBRATION_BIAS)

    return _predict


def main():
    ap = argparse.ArgumentParser(description="Evaluate new WavLM-Base+, LCNN, and ONNX Ensemble models")
    ap.add_argument("--limit", type=int, default=2000, help="Max balanced samples per dataset (0 = all)")
    ap.add_argument("--window_sec", type=float, default=WINDOW_SEC, help="Window length in seconds (default: 3.0)")
    ap.add_argument("--device", type=str, default="cuda" if torch.cuda.is_available() else "cpu")
    args = ap.parse_args()

    random.seed(42)
    print(f"Using device: {args.device} | window_sec={args.window_sec}")

    base_data = os.path.join("training", "data")
    splits_dir = os.path.join(base_data, "splits")

    print("\nPreparing leak-free evaluation datasets...")
    datasets = {
        "ASVSpoof2019_eval": get_split_samples(
            os.path.join(splits_dir, "asvspoof_eval.csv"), base_data, "ASVSpoof2019_eval", args.limit
        ),
        "InTheWild_val": get_split_samples(
            os.path.join(splits_dir, "itw_val.csv"), base_data, "InTheWild_val", args.limit
        ),
        "MLAAD_tiny_val": get_split_samples(
            os.path.join(splits_dir, "mlaad_en_val.csv"), base_data, "MLAAD_tiny_val", args.limit
        ),
        "CodecFake_val": get_split_samples(
            os.path.join(splits_dir, "codecfake_val.csv"), base_data, "CodecFake_val", args.limit
        ),
    }

    model_specs = [
        (
            "lcnn_logspec",
            lambda: build_torch_predictor(
                "training.train_lfcc.LFCCLightningModule", LCNN_CKPT, args.device, bias=LCNN_CALIBRATION_BIAS
            ),
        ),
        (
            "wavlm_base_plus",
            lambda: build_torch_predictor(
                "training.train_wavlm.WavLMLightningModule", WAVLM_CKPT, args.device, bias=ENSEMBLE_CALIBRATION_BIAS
            ),
        ),
        ("ensemble_onnx_cpu", build_onnx_ensemble_predictor),
    ]

    results = {}
    for model_name, builder in model_specs:
        print("\n" + "=" * 50)
        print(f"Loading model: {model_name}")
        predict_fn = builder()
        results[model_name] = {}

        for ds_name, samples in datasets.items():
            if not samples:
                continue
            print(f"\nEvaluating {model_name} on {ds_name}...")
            res = eval_predictor(predict_fn, samples, window_sec=args.window_sec)
            results[model_name][ds_name] = res
            print(
                f"  => Accuracy: {res['accuracy']:.4f} | F1: {res['f1']:.4f} | "
                f"EER: {res['eer']:.4f} | ROC-AUC: {res['roc_auc']:.4f}"
            )

    with open("eval_results_summary.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=4)

    print("\n" + "=" * 50)
    print("All evaluations finished! Results saved to eval_results_summary.json")


if __name__ == "__main__":
    main()
