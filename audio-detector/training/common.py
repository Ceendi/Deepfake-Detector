"""Shared training utilities for v2 audio anti-spoofing Lightning modules."""

import ctypes
import math
import os
from collections import defaultdict

import numpy as np
import torch
from lightning.pytorch.plugins.io import TorchCheckpointIO
from sklearn.metrics import roc_curve

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def set_below_normal_priority() -> None:
    """Lower Windows process priority so desktop/browser stays responsive during training."""
    if os.name == "nt":
        try:
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except (AttributeError, OSError):
            return


def compute_eer(y_true: np.ndarray, y_score: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(y_true, y_score)
    fnr = 1.0 - tpr
    idx = int(np.nanargmin(np.abs(fnr - fpr)))
    return float((fpr[idx] + fnr[idx]) / 2.0)


def log_multidomain_val_metrics(module, val_outputs: list, *, log_global: bool = False) -> None:
    """Aggregate per-domain validation EERs and log val_macro_eer."""
    if not val_outputs:
        return
    all_preds = torch.cat([o[0] for o in val_outputs]).float().numpy()
    all_targets = torch.cat([o[1] for o in val_outputs]).float().numpy()
    all_sources = [s for o in val_outputs for s in o[2]]
    val_outputs.clear()

    if log_global and len(np.unique(all_targets)) > 1:
        global_eer = compute_eer(all_targets, all_preds)
        acc = float(((all_preds >= 0.5) == all_targets).mean())
        module.log("val_eer_global", global_eer, prog_bar=False)
        module.log("val_acc", acc, prog_bar=True)

    by_src: dict[str, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for p, t, s in zip(all_preds, all_targets, all_sources):
        by_src[s][0].append(p)
        by_src[s][1].append(t)

    domain_eers, parts = [], []
    for s in sorted(by_src.keys()):
        ps, ts = np.array(by_src[s][0]), np.array(by_src[s][1])
        if len(np.unique(ts)) > 1:
            e = compute_eer(ts, ps)
            domain_eers.append(e)
            module.log(f"val_eer_{s}", e, prog_bar=False)
            parts.append(f"{s}={e * 100:.2f}%")

    if domain_eers:
        macro_eer = float(np.mean(domain_eers))
        module.log("val_macro_eer", macro_eer, prog_bar=True)
        if not module.trainer.sanity_checking:
            print(
                f"\n[Epoch {module.current_epoch + 1}] val_macro_eer={macro_eer * 100:.2f}% | "
                + " | ".join(parts),
                flush=True,
            )


def build_cosine_warmup_scheduler(
    optimizer: torch.optim.Optimizer,
    trainer,
    schedule_epochs: int,
    *,
    warmup_fraction: float = 0.05,
    min_lr_scale: float = 0.01,
) -> torch.optim.lr_scheduler.LambdaLR:
    steps_per_epoch = max(1, int(trainer.estimated_stepping_batches // max(1, trainer.max_epochs)))
    total_steps = max(1, steps_per_epoch * int(schedule_epochs))
    warmup_steps = max(1, int(total_steps * warmup_fraction))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        progress = min(1.0, float(step - warmup_steps) / float(max(1, total_steps - warmup_steps)))
        return max(min_lr_scale, 0.5 * (1.0 + math.cos(math.pi * progress)))

    return torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)


class DirectDiskCheckpointIO(TorchCheckpointIO):
    """Bypass fsspec's in-RAM BytesIO buffer when saving large checkpoints on Windows."""

    def save_checkpoint(self, checkpoint, path, storage_options=None):
        tmp_path = str(path) + ".tmp"
        torch.save(checkpoint, tmp_path)
        os.replace(tmp_path, path)
