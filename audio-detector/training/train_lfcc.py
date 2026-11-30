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
import os
import sys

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

# Running this file as a script from training/ needs the project root for the shared model.
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.models.lcnn import (  # noqa: F401
    ConvSTFTPower,
    LCNNBlock,
    LCNNDetector,
    MFM2d,
)

try:
    from common import (
        DirectDiskCheckpointIO,
        build_cosine_warmup_scheduler,
        log_multidomain_val_metrics,
        set_below_normal_priority,
    )
    from datasets_v2 import DeepfakeDataModuleV2
except ImportError:
    from training.common import (
        DirectDiskCheckpointIO,
        build_cosine_warmup_scheduler,
        log_multidomain_val_metrics,
        set_below_normal_priority,
    )
    from training.datasets_v2 import DeepfakeDataModuleV2

torch.set_float32_matmul_precision("high")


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
        log_multidomain_val_metrics(self, self.val_outputs, log_global=False)

    def configure_optimizers(self):
        optimizer = torch.optim.AdamW(
            self.parameters(), lr=self.hparams.lr, weight_decay=self.hparams.weight_decay
        )
        scheduler = build_cosine_warmup_scheduler(
            optimizer,
            self.trainer,
            self.hparams.schedule_epochs,
            warmup_fraction=0.05,
            min_lr_scale=0.01,
        )
        return {"optimizer": optimizer, "lr_scheduler": {"scheduler": scheduler, "interval": "step"}}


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
        callbacks=[
            ckpt_cb,
            last_cb,
            es_cb,
            LearningRateMonitor(logging_interval="step"),
            TQDMProgressBar(refresh_rate=20),
        ],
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
