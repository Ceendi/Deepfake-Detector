"""Evaluate WavLM-Base+, LCNN, their Ensemble (prob & logit blend), threshold calibration, and ONNX INT8 fidelity.

Runs each model ONCE on GPU across all 4 benchmarks (ASVspoof19_eval A07-A19, In-the-Wild unseen 12spk,
MLAAD-tiny 14 unseen 2024-2025 TTS, CodecFake unseen 7spk), then sweeps ensemble weights and calibrates
a single universal decision threshold / logit bias, and verifies ONNX INT8 CPU parity on real audio.
"""

import os
import time

import numpy as np
import onnxruntime as ort
import torch
from eval_models import SPLITS_DIR, EvalSplitDataset
from scipy.interpolate import interp1d
from scipy.optimize import brentq
from sklearn.metrics import roc_auc_score, roc_curve
from torch.utils.data import DataLoader
from train_lfcc import LFCCLightningModule
from train_wavlm import WavLMLightningModule

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WAVLM_CKPT = os.path.join(SCRIPT_DIR, "checkpoints", "wavlm_base_plus", "wavlm-v2-epoch=04-val_macro_eer=0.0222.ckpt")
LCNN_CKPT = os.path.join(SCRIPT_DIR, "checkpoints", "lcnn_logspec", "lcnn-epoch=14-val_macro_eer=0.0380.ckpt")
WAVLM_INT8 = os.path.join(SCRIPT_DIR, "checkpoints", "wavlm_base_plus", "wavlm_base_plus_int8.onnx")
LCNN_ONNX = os.path.join(SCRIPT_DIR, "checkpoints", "lcnn_logspec", "lcnn_logspec.onnx")


def sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40.0, 40.0)))


def compute_eer_and_thresh(y_true: np.ndarray, y_score: np.ndarray) -> tuple[float, float]:
    fpr, tpr, thresholds = roc_curve(y_true, y_score, pos_label=1)
    eer = brentq(lambda x: 1.0 - x - interp1d(fpr, tpr)(x), 0.0, 1.0)
    idx = int(np.argmin(np.abs(fpr - (1.0 - tpr))))
    return float(eer), float(thresholds[idx])


def metrics_at_threshold(y_true: np.ndarray, y_score: np.ndarray, thr: float) -> dict:
    eer, eer_thr = compute_eer_and_thresh(y_true, y_score)
    auc = float(roc_auc_score(y_true, y_score))
    preds = (y_score >= thr).astype(int)
    acc = float((preds == y_true).mean())
    real_mask = y_true == 0
    fake_mask = y_true == 1
    fpr = float((preds[real_mask] == 1).mean()) if real_mask.any() else 0.0
    fnr = float((preds[fake_mask] == 0).mean()) if fake_mask.any() else 0.0
    return {"eer": eer, "eer_thr": eer_thr, "auc": auc, "acc": acc, "fpr": fpr, "fnr": fnr}


@torch.inference_mode()
def collect_logits(model_wavlm, model_lcnn, benchmarks, window_sec: float = 3.0):
    data = {}
    for name, csv_path, max_n in benchmarks:
        ds = EvalSplitDataset(csv_path, window_sec=window_sec, max_samples=max_n)
        loader = DataLoader(ds, batch_size=32, shuffle=False, num_workers=4, pin_memory=True)
        w_logits, l_logits, labels = [], [], []
        t0 = time.perf_counter()
        for wavs, y, _ in loader:
            wavs_gpu = wavs.cuda(non_blocking=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                wl = model_wavlm(wavs_gpu).squeeze(-1)
                ll = model_lcnn(wavs_gpu).squeeze(-1)
            w_logits.append(wl.float().cpu().numpy())
            l_logits.append(ll.float().cpu().numpy())
            labels.append(y.numpy())
        dt = time.perf_counter() - t0
        data[name] = {
            "wavlm": np.concatenate(w_logits),
            "lcnn": np.concatenate(l_logits),
            "y": np.concatenate(labels),
        }
        print(f"  Collected {name:24s} (n={len(data[name]['y']):5d}) in {dt:5.1f}s", flush=True)
    return data


def verify_onnx_cpu(benchmarks, n_per_bench: int = 300, window_sec: float = 3.0):
    print("\n=== REAL-AUDIO ONNX INT8 CPU PARITY CHECK (WavLM INT8 + LCNN ONNX) ===")
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess_w = ort.InferenceSession(WAVLM_INT8, sess_options=opts, providers=["CPUExecutionProvider"])
    sess_l = ort.InferenceSession(LCNN_ONNX, sess_options=opts, providers=["CPUExecutionProvider"])
    w_in = sess_w.get_inputs()[0].name
    l_in = sess_l.get_inputs()[0].name

    eers_w, eers_l, eers_ens = [], [], []
    for name, csv_path, _ in benchmarks:
        ds = EvalSplitDataset(csv_path, window_sec=window_sec, max_samples=n_per_bench)
        wl_list, ll_list, y_list = [], [], []
        t0 = time.perf_counter()
        for i in range(len(ds)):
            wav, y, _ = ds[i]
            arr = wav.unsqueeze(0).numpy().astype(np.float32)
            wl_list.append(float(sess_w.run(None, {w_in: arr})[0].reshape(-1)[0]))
            ll_list.append(float(sess_l.run(None, {l_in: arr})[0].reshape(-1)[0]))
            y_list.append(int(y))
        dt = time.perf_counter() - t0
        y_arr = np.array(y_list)
        wl_arr = np.array(wl_list)
        ll_arr = np.array(ll_list)
        ew, _ = compute_eer_and_thresh(y_arr, sigmoid(wl_arr))
        el, _ = compute_eer_and_thresh(y_arr, sigmoid(ll_arr))
        ee, _ = compute_eer_and_thresh(y_arr, sigmoid(0.70 * wl_arr + 0.30 * ll_arr))
        eers_w.append(ew)
        eers_l.append(el)
        eers_ens.append(ee)
        ms = dt / len(ds) * 1000.0
        print(
            f"  {name:24s} (n={len(ds):3d}, {ms:5.1f} ms/clip CPU) | "
            f"WavLM-INT8 EER={ew*100:5.2f}% | LCNN-ONNX EER={el*100:5.2f}% | Ens(0.70/0.30) EER={ee*100:5.2f}%",
            flush=True,
        )
    print(
        f"  >>> CPU ONNX Macro EER (n={n_per_bench}/bench): "
        f"WavLM-INT8={np.mean(eers_w)*100:.2f}% | LCNN-ONNX={np.mean(eers_l)*100:.2f}% | Ens={np.mean(eers_ens)*100:.2f}%"
    )


def main():
    print("Loading WavLM-Base+ and LCNN on GPU...")
    wavlm = WavLMLightningModule.load_from_checkpoint(WAVLM_CKPT, map_location="cuda", pretrained=False).eval().cuda()
    lcnn = LFCCLightningModule.load_from_checkpoint(LCNN_CKPT, map_location="cuda").eval().cuda()

    benchmarks = [
        ("ASVspoof19_eval (A07-19)", os.path.join(SPLITS_DIR, "asvspoof_eval.csv"), 14000),
        ("In-the-Wild (val 12spk)", os.path.join(SPLITS_DIR, "itw_val.csv"), 0),
        ("MLAAD-tiny (14 unseen)", os.path.join(SPLITS_DIR, "mlaad_en_val.csv"), 0),
        ("CodecFake (val spk)", os.path.join(SPLITS_DIR, "codecfake_val.csv"), 0),
    ]
    data = collect_logits(wavlm, lcnn, benchmarks, window_sec=3.0)

    print("\n=== SOLO MODELS (okno=3.0s) ===")
    for tag, key in [("WavLM-Base+ (solo)", "wavlm"), ("LCNN-LogSpec (solo)", "lcnn")]:
        print(f"\n[{tag}]")
        eers = []
        for name, _, _ in benchmarks:
            d = data[name]
            m = metrics_at_threshold(d["y"], sigmoid(d[key]), 0.5)
            eers.append(m["eer"])
            print(
                f"  {name:24s} | EER={m['eer']*100:5.2f}% (thr={m['eer_thr']:.3f}) | "
                f"AUC={m['auc']*100:6.2f}% | Acc@0.5={m['acc']*100:5.2f}% (FPR={m['fpr']*100:5.2f}%, FNR={m['fnr']*100:5.2f}%)"
            )
        print(f"  >>> Macro EER: {np.mean(eers)*100:.2f}%")

    print("\n=== ENSEMBLE SWEEP: LOGIT BLEND (w * logit_wavlm + (1-w) * logit_lcnn) ===")
    best_w, best_eer = 1.0, 1.0
    for w in [1.0, 0.85, 0.80, 0.75, 0.70, 0.65, 0.60, 0.50, 0.0]:
        eers = []
        parts = []
        for name, _, _ in benchmarks:
            d = data[name]
            score = sigmoid(w * d["wavlm"] + (1.0 - w) * d["lcnn"])
            eer, _ = compute_eer_and_thresh(d["y"], score)
            eers.append(eer)
            short = name.split()[0]
            parts.append(f"{short}={eer*100:.2f}%")
        macro = float(np.mean(eers))
        if macro < best_eer:
            best_eer, best_w = macro, w
        print(f"  w={w:4.2f} | Macro EER={macro*100:5.2f}% | " + " | ".join(parts))

    print("\n=== ENSEMBLE SWEEP: PROB BLEND (w * p_wavlm + (1-w) * p_lcnn) ===")
    for w in [0.85, 0.80, 0.75, 0.70, 0.65, 0.60]:
        eers = []
        parts = []
        for name, _, _ in benchmarks:
            d = data[name]
            score = w * sigmoid(d["wavlm"]) + (1.0 - w) * sigmoid(d["lcnn"])
            eer, _ = compute_eer_and_thresh(d["y"], score)
            eers.append(eer)
            short = name.split()[0]
            parts.append(f"{short}={eer*100:.2f}%")
        print(f"  w={w:4.2f} | Macro EER={np.mean(eers)*100:5.2f}% | " + " | ".join(parts))

    # Threshold calibration using ONLY the 3 validation domains (NOT ASVspoof19_eval test set!)
    val_names = ["In-the-Wild (val 12spk)", "MLAAD-tiny (14 unseen)", "CodecFake (val spk)"]
    print(f"\n=== THRESHOLD CALIBRATION (best logit-blend w={best_w:.2f}, fit on val splits ONLY) ===")
    val_logits = np.concatenate([best_w * data[n]["wavlm"] + (1.0 - best_w) * data[n]["lcnn"] for n in val_names])
    val_y = np.concatenate([data[n]["y"] for n in val_names])
    _, opt_logit_thr = compute_eer_and_thresh(val_y, val_logits)
    opt_prob_thr = float(sigmoid(np.array([opt_logit_thr]))[0])
    print(f"  Calibrated universal threshold: logit >= {opt_logit_thr:+.3f} (prob >= {opt_prob_thr:.3f})")

    # Also compute calibrated threshold for WavLM solo
    val_w_logits = np.concatenate([data[n]["wavlm"] for n in val_names])
    _, opt_w_logit = compute_eer_and_thresh(val_y, val_w_logits)
    opt_w_prob = float(sigmoid(np.array([opt_w_logit]))[0])
    print(f"  Calibrated WavLM-solo threshold: logit >= {opt_w_logit:+.3f} (prob >= {opt_w_prob:.3f})")

    print(f"\n  [Ensemble w={best_w:.2f} @ calibrated prob thr={opt_prob_thr:.3f} (bias={-opt_logit_thr:+.3f})]")
    for name, _, _ in benchmarks:
        d = data[name]
        ens_score = sigmoid(best_w * d["wavlm"] + (1.0 - best_w) * d["lcnn"] - opt_logit_thr)
        m = metrics_at_threshold(d["y"], ens_score, 0.5)
        print(
            f"  {name:24s} | EER={m['eer']*100:5.2f}% | AUC={m['auc']*100:6.2f}% | "
            f"Acc@cal={m['acc']*100:5.2f}% (FPR={m['fpr']*100:5.2f}%, FNR={m['fnr']*100:5.2f}%)"
        )

    print(f"\n  [WavLM-Base+ solo @ calibrated prob thr={opt_w_prob:.3f} (bias={-opt_w_logit:+.3f})]")
    for name, _, _ in benchmarks:
        d = data[name]
        w_score = sigmoid(d["wavlm"] - opt_w_logit)
        m = metrics_at_threshold(d["y"], w_score, 0.5)
        print(
            f"  {name:24s} | EER={m['eer']*100:5.2f}% | AUC={m['auc']*100:6.2f}% | "
            f"Acc@cal={m['acc']*100:5.2f}% (FPR={m['fpr']*100:5.2f}%, FNR={m['fnr']*100:5.2f}%)"
        )

    del wavlm, lcnn
    torch.cuda.empty_cache()
    verify_onnx_cpu(benchmarks, n_per_bench=300, window_sec=3.0)


if __name__ == "__main__":
    main()
