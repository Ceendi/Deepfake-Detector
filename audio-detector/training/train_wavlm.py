"""Train WavLM-Base+ deepfake detector with Weighted Layer Sum + Attentive Statistics Pooling.

Standard, well-established speech anti-spoofing architecture:
  - Backbone: `microsoft/wavlm-base-plus` (~94M params, ~3x faster on CPU than XLS-R-300M)
  - Layer fusion: Learnable Weighted Layer Sum over all 13 transformer hidden states
  - Temporal pooling: Attentive Statistics Pooling (Okabe et al., Interspeech 2018)
  - Validation objective: Macro EER across 4 distinct domains
    (speaker-disjoint ITW, 14 unseen modern MLAAD TTS, speaker-disjoint CodecFake, ASVspoof dev)

Designed for RTX 4060 Ti 8 GB VRAM with desktop-friendly GPU/CPU safeguards:
  - `bf16-mixed` + `batch_size=8` + `accumulate_grad_batches=4` (effective batch = 32)
  - VRAM cap (`--vram_frac 0.82`) leaving headroom for Windows/browser
  - BelowNormal CPU process priority on Windows
  - Optional per-batch micro-pause (`--throttle_ms`) to cap GPU utilization & thermals
"""

import argparse
import ctypes
import math
import os
import time
from collections import defaultdict

import lightning.pytorch as pl
import numpy as np
import torch
import torch.nn.functional as F
from lightning.pytorch.callbacks import (
    EarlyStopping,
    LearningRateMonitor,
    ModelCheckpoint,
    TQDMProgressBar,
)
from sklearn.metrics import roc_curve
from torch import nn
from transformers import WavLMConfig, WavLMModel

try:
    from datasets_v2 import DeepfakeDataModuleV2
except ImportError:
    from training.datasets_v2 import DeepfakeDataModuleV2

torch.set_float32_matmul_precision("high")


def set_below_normal_priority() -> None:
    """Lower Windows process priority so desktop/browser stays responsive during training."""
    if os.name == "nt":
        try:
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except (AttributeError, OSError):
            return


def compute_eer(y_true: np.ndarray, y_score: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(y_true, y_score)
    fnr = 1.0 - tpr
    idx = int(np.nanargmin(np.abs(fnr - fpr)))
    return float((fpr[idx] + fnr[idx]) / 2.0)


class AttentiveStatsPooling(nn.Module):
    """Attentive Statistics Pooling (weighted mean + std across time frames)."""

    def __init__(self, dim: int, bottleneck: int = 128):
        super().__init__()
        self.attn = nn.Sequential(
            nn.Linear(dim, bottleneck),
            nn.Tanh(),
            nn.Linear(bottleneck, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (B, T, D)
        weights = F.softmax(self.attn(x), dim=1)  # (B, T, 1)
        mean = torch.sum(weights * x, dim=1)  # (B, D)
        var = torch.sum(weights * (x - mean.unsqueeze(1)) ** 2, dim=1).clamp(min=1e-6)
        std = torch.sqrt(var)
        return torch.cat([mean, std], dim=-1)  # (B, 2D)


class WavLMDetector(nn.Module):
    """ONNX-friendly WavLM-Base+ detector accepting raw 16 kHz float32 audio (B, T)."""

    def __init__(self, model_name: str = "microsoft/wavlm-base-plus", pretrained: bool = True, dropout: float = 0.3):
        super().__init__()
        if pretrained:
            # Use eager attention for clean ONNX export compatibility across opsets
            self.backbone = WavLMModel.from_pretrained(model_name, attn_implementation="eager")
        else:
            cfg = WavLMConfig.from_pretrained(model_name)
            cfg._attn_implementation = "eager"
            self.backbone = WavLMModel(cfg)

        self.backbone.feature_extractor._freeze_parameters()
        hidden_size = self.backbone.config.hidden_size
        num_layers = self.backbone.config.num_hidden_layers + 1  # conv features + N transformer layers

        self.layer_weights = nn.Parameter(torch.zeros(num_layers))
        self.pooling = AttentiveStatsPooling(hidden_size, bottleneck=128)
        self.head = nn.Sequential(
            nn.LayerNorm(hidden_size * 2),
            nn.Dropout(dropout),
            nn.Linear(hidden_size * 2, 256),
            nn.GELU(),
            nn.Dropout(dropout * 0.7),
            nn.Linear(256, 1),
        )

    def forward(self, input_values: torch.Tensor) -> torch.Tensor:
        if input_values.dim() == 1:
            input_values = input_values.unsqueeze(0)
        mean = input_values.mean(dim=-1, keepdim=True)
        std = input_values.std(dim=-1, keepdim=True)
        x = (input_values - mean) / (std + 1e-7)

        outputs = self.backbone(x, output_hidden_states=True)
        hidden_states = torch.stack(outputs.hidden_states, dim=0)  # (L, B, T, D)
        norm_w = F.softmax(self.layer_weights, dim=0).view(-1, 1, 1, 1)
        fused = torch.sum(hidden_states * norm_w, dim=0)  # (B, T, D)

        pooled = self.pooling(fused)  # (B, 2D)
        logits = self.head(pooled)  # (B, 1)
        return logits


class WavLMLightningModule(pl.LightningModule):
    def __init__(
        self,
        model_name: str = "microsoft/wavlm-base-plus",
        lr_backbone: float = 2e-5,
        lr_head: float = 1e-3,
        weight_decay: float = 1e-2,
        label_smoothing: float = 0.05,
        warmup_fraction: float = 0.08,
        dropout: float = 0.3,
        pretrained: bool = True,
        schedule_epochs: int = 6,
    ):
        super().__init__()
        self.save_hyperparameters()
        self.model = WavLMDetector(model_name=model_name, pretrained=pretrained, dropout=dropout)
        self.val_outputs: list[tuple[torch.Tensor, torch.Tensor, list[str]]] = []

    def forward(self, input_values: torch.Tensor) -> torch.Tensor:
        return self.model(input_values)

    def training_step(self, batch, batch_idx):
        x, y, _sources = batch
        logits = self(x).squeeze(-1)
        eps = self.hparams.label_smoothing
        y_smooth = y * (1.0 - eps) + 0.5 * eps
        loss = F.binary_cross_entropy_with_logits(logits, y_smooth)
        self.log("train_loss", loss, on_step=True, on_epoch=True, prog_bar=True, batch_size=x.size(0))
        return loss

    def validation_step(self, batch, batch_idx):
        x, y, sources = batch
        logits = self(x).squeeze(-1)
        loss = F.binary_cross_entropy_with_logits(logits, y)
        preds = torch.sigmoid(logits)
        self.val_outputs.append((preds.detach().cpu(), y.detach().cpu(), list(sources)))
        self.log("val_loss", loss, on_epoch=True, prog_bar=True, batch_size=x.size(0))
        return loss

    def on_validation_epoch_end(self):
        if not self.val_outputs:
            return
        all_preds = torch.cat([o[0] for o in self.val_outputs]).float().numpy()
        all_targets = torch.cat([o[1] for o in self.val_outputs]).float().numpy()
        all_sources = [s for o in self.val_outputs for s in o[2]]
        self.val_outputs.clear()

        if len(np.unique(all_targets)) > 1:
            global_eer = compute_eer(all_targets, all_preds)
            acc = float(((all_preds >= 0.5) == all_targets).mean())
            self.log("val_eer_global", global_eer, prog_bar=False)
            self.log("val_acc", acc, prog_bar=True)

        # Per-domain EER + Macro EER (primary model selection metric!)
        by_src = defaultdict(lambda: ([], []))
        for p, t, s in zip(all_preds, all_targets, all_sources):
            by_src[s][0].append(p)
            by_src[s][1].append(t)

        domain_eers = []
        parts = []
        for s in sorted(by_src.keys()):
            ps = np.array(by_src[s][0])
            ts = np.array(by_src[s][1])
            if len(np.unique(ts)) > 1:
                e = compute_eer(ts, ps)
                domain_eers.append(e)
                self.log(f"val_eer_{s}", e, prog_bar=False)
                parts.append(f"{s}={e*100:.2f}%")

        if domain_eers:
            macro_eer = float(np.mean(domain_eers))
            self.log("val_macro_eer", macro_eer, prog_bar=True)
            if not self.trainer.sanity_checking:
                print(
                    f"\n[Epoch {self.current_epoch + 1}] val_macro_eer={macro_eer*100:.2f}% | "
                    + " | ".join(parts),
                    flush=True,
                )

    def configure_optimizers(self):
        backbone_params, head_params = [], []
        for name, param in self.model.named_parameters():
            if not param.requires_grad:
                continue
            if name.startswith("backbone."):
                backbone_params.append(param)
            else:
                head_params.append(param)

        optimizer = torch.optim.AdamW(
            [
                {"params": backbone_params, "lr": self.hparams.lr_backbone},
                {"params": head_params, "lr": self.hparams.lr_head},
            ],
            weight_decay=self.hparams.weight_decay,
        )

        steps_per_epoch = max(1, int(self.trainer.estimated_stepping_batches // max(1, self.trainer.max_epochs)))
        total_steps = max(1, steps_per_epoch * int(self.hparams.schedule_epochs))
        warmup_steps = max(1, int(total_steps * self.hparams.warmup_fraction))

        def lr_lambda(step: int) -> float:
            if step < warmup_steps:
                return float(step + 1) / float(warmup_steps)
            progress = min(1.0, float(step - warmup_steps) / float(max(1, total_steps - warmup_steps)))
            return max(0.02, 0.5 * (1.0 + math.cos(math.pi * progress)))

        scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)
        return {
            "optimizer": optimizer,
            "lr_scheduler": {"scheduler": scheduler, "interval": "step", "frequency": 1},
        }


from lightning.pytorch.plugins.io import TorchCheckpointIO


class DirectDiskCheckpointIO(TorchCheckpointIO):
    """Stream checkpoints directly to a temp file on disk instead of Lightning's in-memory BytesIO."""

    def save_checkpoint(self, checkpoint, path, storage_options=None):
        tmp_path = str(path) + ".tmp"
        torch.save(checkpoint, tmp_path)
        os.replace(tmp_path, path)


class GPUThrottleCallback(pl.Callback):
    """Optional micro-pause between batches to cap average GPU utilization & keep PC responsive."""

    def __init__(self, throttle_ms: float = 0.0):
        self.sleep_sec = max(0.0, throttle_ms / 1000.0)

    def on_train_batch_end(self, trainer, pl_module, outputs, batch, batch_idx):
        if self.sleep_sec > 0.0:
            time.sleep(self.sleep_sec)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=int, default=6)
    ap.add_argument("--schedule_epochs", type=int, default=6, help="Total epochs for cosine LR decay curve")
    ap.add_argument("--batch_size", type=int, default=16)
    ap.add_argument("--accum", type=int, default=2, help="Gradient accumulation steps (16*2 = eff batch 32)")
    ap.add_argument("--num_workers", type=int, default=3)
    ap.add_argument("--lr_backbone", type=float, default=2e-5)
    ap.add_argument("--lr_head", type=float, default=1e-3)
    ap.add_argument("--vram_frac", type=float, default=0.80, help="Fraction of GPU VRAM allowed (leaves room for desktop)")
    ap.add_argument("--throttle_ms", type=float, default=25.0, help="Sleep ms per batch to keep GPU ~75% util, cool & PC snappy")
    ap.add_argument("--init_weights", default=None, help="Initialize model weights from a weights-only .ckpt")
    ap.add_argument("--resume", action="store_true", help="Resume full training state from last.ckpt")
    args = ap.parse_args()

    if not torch.cuda.is_available():
        raise SystemExit("ERROR: CUDA GPU not detected!")

    set_below_normal_priority()
    if 0.1 < args.vram_frac < 1.0:
        torch.cuda.set_per_process_memory_fraction(args.vram_frac, device=0)

    script_dir = os.path.dirname(os.path.abspath(__file__))
    ckpt_dir = os.path.join(script_dir, "checkpoints", "wavlm_base_plus")
    os.makedirs(ckpt_dir, exist_ok=True)

    dm = DeepfakeDataModuleV2(
        batch_size=args.batch_size,
        val_batch_size=24,
        num_workers=args.num_workers,
        val_window_sec=3.0,
        multi_duration=True,
        use_rawboost=True,
    )

    model = WavLMLightningModule(
        model_name="microsoft/wavlm-base-plus",
        lr_backbone=args.lr_backbone,
        lr_head=args.lr_head,
        schedule_epochs=args.schedule_epochs,
        warmup_fraction=0.02 if args.init_weights else 0.08,
    )
    if args.init_weights and not args.resume:
        print(f"Initializing weights from {args.init_weights} ...")
        sd = torch.load(args.init_weights, map_location="cpu", weights_only=False)["state_dict"]
        model.load_state_dict(sd, strict=True)

    best_cb = ModelCheckpoint(
        dirpath=ckpt_dir,
        filename="wavlm-v2-{epoch:02d}-{val_macro_eer:.4f}",
        monitor="val_macro_eer",
        mode="min",
        save_top_k=3,
        save_last=False,
        save_weights_only=True,
    )
    last_cb = ModelCheckpoint(
        dirpath=ckpt_dir,
        save_top_k=0,
        save_last=True,
        save_weights_only=False,
    )
    es_cb = EarlyStopping(
        monitor="val_macro_eer",
        mode="min",
        patience=3,
        min_delta=0.001,
        verbose=True,
    )
    callbacks = [
        best_cb,
        last_cb,
        es_cb,
        LearningRateMonitor(logging_interval="step"),
        TQDMProgressBar(refresh_rate=40),
    ]
    if args.throttle_ms > 0:
        callbacks.append(GPUThrottleCallback(args.throttle_ms))

    trainer = pl.Trainer(
        max_epochs=args.epochs,
        accumulate_grad_batches=args.accum,
        gradient_clip_val=1.0,
        accelerator="gpu",
        devices=1,
        precision="bf16-mixed",
        callbacks=callbacks,
        plugins=[DirectDiskCheckpointIO()],
        log_every_n_steps=40,
    )

    ckpt_path = None
    if args.resume:
        last_ckpt = os.path.join(ckpt_dir, "last.ckpt")
        if os.path.exists(last_ckpt):
            ckpt_path = last_ckpt
            print(f"Resuming full state from {ckpt_path}...")

    trainer.fit(model, datamodule=dm, ckpt_path=ckpt_path)
    print(f"\nRun finished! Best checkpoint this run: {best_cb.best_model_path} (val_macro_eer={best_cb.best_model_score})")


if __name__ == "__main__":
    main()
