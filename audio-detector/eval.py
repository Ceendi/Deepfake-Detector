import argparse
import importlib
import os
import sys
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
import seaborn as sns
import torch
from sklearn.metrics import (
    confusion_matrix,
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

DEFAULT_WAVLM_CKPT = os.path.join(
    "training", "checkpoints", "wavlm_base_plus", "wavlm-v2-epoch=04-val_macro_eer=0.0222.ckpt"
)
DEFAULT_DATASET_CSV = os.path.join("training", "data", "splits", "asvspoof_eval.csv")


def compute_eer(y_true, y_score):
    fpr, tpr, thresholds = roc_curve(y_true, y_score)
    fnr = 1 - tpr
    idx = np.nanargmin(np.absolute((fnr - fpr)))
    eer_threshold = thresholds[idx]
    eer = (fpr[idx] + fnr[idx]) / 2.0
    return float(eer), float(eer_threshold)


def _auto_detect_model_class(model_path: str) -> str | None:
    lower = model_path.lower()
    if "wavlm" in lower:
        return "training.train_wavlm.WavLMLightningModule"
    if "lcnn" in lower or "lfcc" in lower:
        return "training.train_lfcc.LFCCLightningModule"
    if "mel" in lower:
        return "training.train_mel.MelCNNLightningModule"
    if "w2v" in lower or "wav2vec" in lower:
        return "training.train_w2v2.Wav2Vec2LightningModule"
    return None


def _build_test_loader(args):
    if args.data_module:
        data_mod_parts = args.data_module.split(".")
        data_module_cls = getattr(
            importlib.import_module(".".join(data_mod_parts[:-1])), data_mod_parts[-1]
        )
        dm = data_module_cls(args.dataset, batch_size=args.batch_size)
        dm.setup(stage="test")
        return dm.test_dataloader()

    if args.dataset.lower().endswith(".csv"):
        from training.eval_models import EvalSplitDataset

        ds = EvalSplitDataset(args.dataset, window_sec=args.window_sec)
        return torch.utils.data.DataLoader(
            ds, batch_size=args.batch_size, shuffle=False, num_workers=0
        )

    if os.path.isdir(args.dataset) and os.path.exists(os.path.join(args.dataset, "itw_val.csv")):
        from training.datasets_v2 import MultiDomainValDataset

        ds = MultiDomainValDataset(splits_dir=args.dataset, window_sec=args.window_sec)
        return torch.utils.data.DataLoader(
            ds, batch_size=args.batch_size, shuffle=False, num_workers=0
        )

    from training.datasets import ASVspoofDataModule

    dm = ASVspoofDataModule(args.dataset, batch_size=args.batch_size)
    dm.setup(stage="test")
    return dm.test_dataloader()


def _load_logit_predictor(model_path: str, model_class: str | None, device: str):
    if model_path.lower().endswith(".onnx"):
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(model_path, sess_options=opts, providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name

        def _predict_onnx(x: torch.Tensor) -> np.ndarray:
            out = sess.run(None, {in_name: x.cpu().numpy().astype(np.float32)})[0]
            return out.reshape(-1)

        return _predict_onnx, "ONNXRuntime"

    resolved_class = model_class or _auto_detect_model_class(model_path)
    if not resolved_class:
        print(
            "ERROR: Could not auto-detect --model_class based on the model filename. "
            "Please provide it explicitly."
        )
        sys.exit(1)

    model_mod_parts = resolved_class.split(".")
    model_cls = getattr(
        importlib.import_module(".".join(model_mod_parts[:-1])), model_mod_parts[-1]
    )
    load_kwargs = {"map_location": device}
    if resolved_class.endswith("WavLMLightningModule"):
        load_kwargs["pretrained"] = False
    model = model_cls.load_from_checkpoint(model_path, **load_kwargs)
    model.to(device)
    model.eval()

    def _predict_torch(x: torch.Tensor) -> np.ndarray:
        with torch.no_grad():
            logits = model(x.to(device)).reshape(-1)
        return logits.float().cpu().numpy()

    return _predict_torch, resolved_class


def main():
    parser = argparse.ArgumentParser(
        description="Shared Evaluation Framework for Audio/Video Deepfake Detection"
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_WAVLM_CKPT,
        help="Path to checkpoint (.ckpt) or ONNX model (.onnx)",
    )
    parser.add_argument(
        "--model2",
        type=str,
        default=None,
        help="Optional second model (.ckpt or .onnx) for logit-space ensemble evaluation",
    )
    parser.add_argument(
        "--weight",
        type=float,
        default=0.85,
        help="Logit blend weight for --model when --model2 is provided (default: 0.85)",
    )
    parser.add_argument(
        "--calibration_bias",
        type=float,
        default=0.0,
        help="Logit bias subtracted before sigmoid (e.g. 3.00 for ensemble, 1.04 for LCNN solo)",
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default=DEFAULT_DATASET_CSV,
        help="Path to split CSV (e.g. training/data/splits/asvspoof_eval.csv), splits dir, or dataset dir",
    )
    parser.add_argument(
        "--window_sec",
        type=float,
        default=3.0,
        help="Audio evaluation window length in seconds (default: 3.0)",
    )
    parser.add_argument(
        "--model_class",
        type=str,
        required=False,
        help="Full module path to LightningModule (e.g. training.train_wavlm.WavLMLightningModule)",
    )
    parser.add_argument(
        "--model2_class",
        type=str,
        required=False,
        help="Full module path to LightningModule for --model2 (e.g. training.train_lfcc.LFCCLightningModule)",
    )
    parser.add_argument(
        "--data_module",
        type=str,
        required=False,
        help="Optional full module path to DataModule (e.g. training.datasets.ASVspoofDataModule)",
    )
    parser.add_argument("--batch_size", type=int, default=16, help="Batch size for evaluation")
    parser.add_argument(
        "--limit_batches",
        type=int,
        default=0,
        help="Ogranicz liczbe batchy (0 = brak limitu, np. 50 = szybki test)",
    )
    parser.add_argument(
        "--device", type=str, default="cuda" if torch.cuda.is_available() else "cpu"
    )
    parser.add_argument(
        "--output_dir", type=str, default="eval_results", help="Directory to save generated plots"
    )
    args = parser.parse_args()
    Path(args.output_dir).mkdir(parents=True, exist_ok=True)

    predict_1, resolved_1 = _load_logit_predictor(args.model, args.model_class, args.device)
    if args.model2:
        predict_2, resolved_2 = _load_logit_predictor(args.model2, args.model2_class, args.device)
    else:
        predict_2, resolved_2 = None, None

    print("=" * 50)
    print(" DEEPFAKE EVALUATION FRAMEWORK ")
    print("=" * 50)
    print(f"Device:           {args.device}")
    print(f"Model 1:          {args.model} ({resolved_1})")
    if args.model2:
        print(f"Model 2:          {args.model2} ({resolved_2}) | weight={args.weight:.2f}/{1 - args.weight:.2f}")
    print(f"Window:           {args.window_sec:.1f}s")
    print(f"Calibration Bias: {args.calibration_bias:.2f}")
    print(f"Dataset:          {args.dataset}")
    print("-" * 50)

    test_loader = _build_test_loader(args)
    if args.limit_batches > 0:
        print("Wymuszanie losowania (shuffle) dla limit_batches...")
        test_loader = torch.utils.data.DataLoader(
            test_loader.dataset,
            batch_size=args.batch_size,
            shuffle=True,
            num_workers=test_loader.num_workers,
        )

    all_preds = []
    all_targets = []
    print("Running inference on test dataset...")
    for i, batch in enumerate(tqdm(test_loader, desc="Evaluating")):
        if args.limit_batches > 0 and i >= args.limit_batches:
            break
        x, y = batch[0], batch[1]
        logits = predict_1(x)
        if predict_2 is not None:
            logits = args.weight * logits + (1.0 - args.weight) * predict_2(x)
        probs = 1.0 / (1.0 + np.exp(-np.clip(logits - args.calibration_bias, -40.0, 40.0)))
        all_preds.extend(probs.tolist())
        all_targets.extend(y.cpu().numpy().astype(int).tolist())

    all_preds = np.array(all_preds, dtype=np.float64)
    all_targets = np.array(all_targets, dtype=np.int64)
    binary_preds = (all_preds >= 0.5).astype(int)
    precision = precision_score(all_targets, binary_preds, zero_division=0)
    recall = recall_score(all_targets, binary_preds, zero_division=0)
    f1 = f1_score(all_targets, binary_preds, zero_division=0)
    roc_auc = roc_auc_score(all_targets, all_preds)
    eer, eer_threshold = compute_eer(all_targets, all_preds)
    accuracy = (binary_preds == all_targets).mean()

    print("\n" + "=" * 50)
    print(" EVALUATION RESULTS ")
    print("=" * 50)
    print(f"Accuracy:  {accuracy:.4f}")
    print(f"Precision: {precision:.4f}")
    print(f"Recall:    {recall:.4f}")
    print(f"F1 Score:  {f1:.4f}")
    print(f"ROC-AUC:   {roc_auc:.4f}")
    print(f"EER:       {eer * 100:.2f}%  (threshold: {eer_threshold:.4f})")
    print("=" * 50)

    fpr, tpr, _ = roc_curve(all_targets, all_preds)
    plt.figure()
    plt.plot(fpr, tpr, color="darkorange", lw=2, label=f"ROC curve (area = {roc_auc:.4f})")
    plt.plot([0, 1], [0, 1], color="navy", lw=2, linestyle="--")
    plt.xlim([0.0, 1.0])
    plt.ylim([0.0, 1.05])
    plt.xlabel("False Positive Rate")
    plt.ylabel("True Positive Rate")
    plt.title("Receiver Operating Characteristic")
    plt.legend(loc="lower right")
    plt.grid(True, alpha=0.3)
    roc_path = Path(args.output_dir) / "roc_curve.png"
    plt.savefig(roc_path, bbox_inches="tight", dpi=300)
    plt.close()

    cm = confusion_matrix(all_targets, binary_preds)
    plt.figure(figsize=(6, 5))
    sns.heatmap(
        cm,
        annot=True,
        fmt="d",
        cmap="Blues",
        xticklabels=["REAL (0)", "FAKE (1)"],
        yticklabels=["REAL (0)", "FAKE (1)"],
    )
    plt.ylabel("True label")
    plt.xlabel("Predicted label")
    plt.title("Confusion Matrix")
    cm_path = Path(args.output_dir) / "confusion_matrix.png"
    plt.savefig(cm_path, bbox_inches="tight", dpi=300)
    plt.close()
    print(f"Plots saved to directory: {args.output_dir}/")


if __name__ == "__main__":
    main()
