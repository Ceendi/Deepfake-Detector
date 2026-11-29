"""Train lightweight LCNN (Light CNN with Max-Feature-Map) on Linear Log-Spectrogram.

Textbook ASVspoof anti-spoofing baseline (Lavrentyeva et al., Interspeech 2019):
  - Input feature: Linear-frequency Log-Power Spectrogram (STFT, n_fft=512, hop=160 -> 257 freq bins).
    Unlike Mel spectrograms (which compress 4-8 kHz into a few bins), linear STFT preserves
    high-frequency vocoder & neural-codec artifacts where most spoofing cues reside.
  - Architecture: Light CNN with Max-Feature-Map (MFM) activations + Attentive Statistics Pooling.
    Compact (~0.6M params), very fast on CPU (~5-10 ms/clip), and complementary to WavLM-Base+
    for ensemble inference.
"""

import argparse
import ctypes
import math
import os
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

try:
    from datasets_v2 import DeepfakeDataModuleV2
except ImportError:
    from training.datasets_v2 import DeepfakeDataModuleV2

torch.set_float32_matmul_precision("high")


def set_below_normal_priority() -> None:
    if os.name == "nt":
        try:
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, 0x00004000)
        except (AttributeError, OSError):
            return


def compute_eer(y_true: np.ndarray, y_score: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(y_true, y_score)
    fnr = 1.0 - tpr
    idx = int(np.nanargmin(np.abs(fnr - fpr)))
    return float((fpr[idx] + fnr[idx]) / 2.0)


class MFM2d(nn.Module):
    """Max-Feature-Map 2D activation (splits channels in half and takes elementwise max)."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        a, b = torch.chunk(x, 2, dim=1)
        return torch.maximum(a, b)


class LCNNBlock(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, kernel_size: int = 3, stride: int = 1, padding: int = 1):
        super().__init__()
        self.conv = nn.Conv2d(in_ch, out_ch * 2, kernel_size=kernel_size, stride=stride, padding=padding, bias=False)
        self.bn = nn.BatchNorm2d(out_ch * 2)
        self.mfm = MFM2d()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.mfm(self.bn(self.conv(x)))


class ConvSTFTPower(nn.Module):
    """Exact Hann-windowed STFT power spectrogram via real-valued Conv1d (100% ONNX-safe)."""

    def __init__(self, n_fft: int = 512, hop_length: int = 160):
        super().__init__()
        self.n_fft = n_fft
        self.hop_length = hop_length
        n_freqs = n_fft // 2 + 1
        window = torch.hann_window(n_fft, periodic=True)
        t = torch.arange(n_fft, dtype=torch.float32)
        k = torch.arange(n_freqs, dtype=torch.float32).unsqueeze(1)
        angles = 2.0 * math.pi * k * t / n_fft
        cos_basis = (torch.cos(angles) * window.unsqueeze(0)).unsqueeze(1)  # (n_freqs, 1, n_fft)
        sin_basis = (-torch.sin(angles) * window.unsqueeze(0)).unsqueeze(1)
        self.register_buffer("cos_basis", cos_basis)
        self.register_buffer("sin_basis", sin_basis)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (B, T) -> (B, n_freqs, T_frames)
        x = F.pad(x.unsqueeze(1), (self.n_fft // 2, self.n_fft // 2))
        re = F.conv1d(x, self.cos_basis, stride=self.hop_length)
        im = F.conv1d(x, self.sin_basis, stride=self.hop_length)
        return re * re + im * im


class LCNNDetector(nn.Module):
    """Linear Log-Spectrogram + Light CNN with MFM + Attentive Stats Pooling."""

    def __init__(self, n_fft: int = 512, hop_length: int = 160, dropout: float = 0.35):
        super().__init__()
        self.spec = ConvSTFTPower(n_fft=n_fft, hop_length=hop_length)

        self.features = nn.Sequential(
            LCNNBlock(1, 32, kernel_size=5, padding=2),
            nn.MaxPool2d(kernel_size=2, stride=2),
            LCNNBlock(32, 32, kernel_size=1, padding=0),
            LCNNBlock(32, 48, kernel_size=3, padding=1),
            nn.MaxPool2d(kernel_size=2, stride=2),
            LCNNBlock(48, 48, kernel_size=1, padding=0),
            LCNNBlock(48, 64, kernel_size=3, padding=1),
            nn.MaxPool2d(kernel_size=2, stride=2),
            LCNNBlock(64, 64, kernel_size=1, padding=0),
            LCNNBlock(64, 96, kernel_size=3, padding=1),
            nn.MaxPool2d(kernel_size=2, stride=2),
            LCNNBlock(96, 96, kernel_size=1, padding=0),
            LCNNBlock(96, 128, kernel_size=3, padding=1),
        )
        # Pool frequency axis -> sequence along time (for 3s @16kHz: T_spec=301 -> T_feat=18!)
        self.attn = nn.Sequential(
            nn.Linear(128, 64),
            nn.Tanh(),
            nn.Linear(64, 1),
        )
        self.head = nn.Sequential(
            nn.LayerNorm(256),
            nn.Dropout(dropout),
            nn.Linear(256, 64),
            nn.GELU(),
            nn.Dropout(dropout * 0.5),
            nn.Linear(64, 1),
        )

    def forward(self, input_values: torch.Tensor) -> torch.Tensor:
        if input_values.dim() == 1:
            input_values = input_values.unsqueeze(0)
        mean = input_values.mean(dim=-1, keepdim=True)
        std = input_values.std(dim=-1, keepdim=True)
        x = (input_values - mean) / (std + 1e-7)

        spec = self.spec(x)  # (B, 257, T)
        log_spec = torch.log(spec + 1e-6)
        # Per-utterance spectrogram standardization
        s_mean = log_spec.mean(dim=(1, 2), keepdim=True)
        s_std = log_spec.std(dim=(1, 2), keepdim=True)
        log_spec = (log_spec - s_mean) / (s_std + 1e-6)

        feat = self.features(log_spec.unsqueeze(1))  # (B, 128, F', T')
        feat = feat.mean(dim=2).transpose(1, 2)  # (B, T', 128)

        w = F.softmax(self.attn(feat), dim=1)  # (B, T', 1)
        m = torch.sum(w * feat, dim=1)
        v = torch.sum(w * (feat - m.unsqueeze(1)) ** 2, dim=1).clamp(min=1e-6)
        pooled = torch.cat([m, torch.sqrt(v)], dim=-1)  # (B, 256)
        return self.head(pooled)


class LFCCLightningModule(pl.LightningModule):
    def __init__(
        self,
        lr: float = 1e-3,
        weight_decay: float = 1e-2,
        label_smoothing: float = 0.05,
        schedule_epochs: int = 15,
    ):
        super().__init__()
        self.save_hyperparameters()
        self.model = LCNNDetector()
        self.val_outputs = []

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.model(x)

    def training_step(self, batch, batch_idx):
        x, y, _ = batch
        # Mild waveform mixup (20% of batches) for spectral regularization
        if torch.rand(1).item() < 0.2:
            lam = float(np.random.beta(0.4, 0.4))
            perm = torch.randperm(x.size(0), device=x.device)
            x = lam * x + (1.0 - lam) * x[perm]
            y = lam * y + (1.0 - lam) * y[perm]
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

        by_src = defaultdict(lambda: ([], []))
        for p, t, s in zip(all_preds, all_targets, all_sources):
            by_src[s][0].append(p)
            by_src[s][1].append(t)

        domain_eers, parts = [], []
        for s in sorted(by_src.keys()):
            ps, ts = np.array(by_src[s][0]), np.array(by_src[s][1])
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
        optimizer = torch.optim.AdamW(self.parameters(), lr=self.hparams.lr, weight_decay=self.hparams.weight_decay)
        steps_per_epoch = max(1, int(self.trainer.estimated_stepping_batches // max(1, self.trainer.max_epochs)))
        total_steps = max(1, steps_per_epoch * int(self.hparams.schedule_epochs))
        warmup_steps = max(1, int(total_steps * 0.05))

        def lr_lambda(step: int) -> float:
            if step < warmup_steps:
                return float(step + 1) / float(warmup_steps)
            progress = min(1.0, float(step - warmup_steps) / float(max(1, total_steps - warmup_steps)))
            return max(0.01, 0.5 * (1.0 + math.cos(math.pi * progress)))

        scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)
        return {"optimizer": optimizer, "lr_scheduler": {"scheduler": scheduler, "interval": "step"}}


from lightning.pytorch.plugins.io import TorchCheckpointIO


class DirectDiskCheckpointIO(TorchCheckpointIO):
    def save_checkpoint(self, checkpoint, path, storage_options=None):
        tmp_path = str(path) + ".tmp"
        torch.save(checkpoint, tmp_path)
        os.replace(tmp_path, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--schedule_epochs", type=int, default=15, help="Total epochs for cosine LR decay curve")
    ap.add_argument("--batch_size", type=int, default=32)
    ap.add_argument("--num_workers", type=int, default=3)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--vram_frac", type=float, default=0.80)
    ap.add_argument("--resume", action="store_true", help="Resume full training state from last.ckpt")
    args = ap.parse_args()

    if not torch.cuda.is_available():
        raise SystemExit("ERROR: CUDA GPU not detected!")

    set_below_normal_priority()
    torch.cuda.set_per_process_memory_fraction(args.vram_frac, device=0)

    script_dir = os.path.dirname(os.path.abspath(__file__))
    ckpt_dir = os.path.join(script_dir, "checkpoints", "lcnn_logspec")
    os.makedirs(ckpt_dir, exist_ok=True)

    dm = DeepfakeDataModuleV2(
        batch_size=args.batch_size,
        val_batch_size=64,
        num_workers=args.num_workers,
        val_window_sec=3.0,
        multi_duration=True,
        use_rawboost=True,
    )
    model = LFCCLightningModule(lr=args.lr, schedule_epochs=args.schedule_epochs)

    ckpt_cb = ModelCheckpoint(
        dirpath=ckpt_dir,
        filename="lcnn-{epoch:02d}-{val_macro_eer:.4f}",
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
    es_cb = EarlyStopping(monitor="val_macro_eer", mode="min", patience=5, min_delta=0.001, verbose=True)

    trainer = pl.Trainer(
        max_epochs=args.epochs,
        gradient_clip_val=1.0,
        accelerator="gpu",
        devices=1,
        precision="bf16-mixed",
        callbacks=[ckpt_cb, last_cb, es_cb, LearningRateMonitor(logging_interval="step"), TQDMProgressBar(refresh_rate=20)],
        plugins=[DirectDiskCheckpointIO()],
        log_every_n_steps=20,
    )
    ckpt_path = None
    if args.resume:
        last_ckpt = os.path.join(ckpt_dir, "last.ckpt")
        if os.path.exists(last_ckpt):
            ckpt_path = last_ckpt
            print(f"Resuming full LCNN state from {ckpt_path}...")

    trainer.fit(model, datamodule=dm, ckpt_path=ckpt_path)
    print(f"\nRun finished! Best checkpoint this run: {ckpt_cb.best_model_path} (val_macro_eer={ckpt_cb.best_model_score})")


if __name__ == "__main__":
    main()
