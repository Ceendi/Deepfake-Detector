"""Linear log-spectrogram Light CNN (LCNN) classifier shared by training and inference (no Lightning)."""

import math

import torch
import torch.nn.functional as F
from torch import nn


class MFM2d(nn.Module):
    """Max-Feature-Map 2D activation (splits channels in half and takes elementwise max)."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        a, b = torch.chunk(x, 2, dim=1)
        return torch.maximum(a, b)


class LCNNBlock(nn.Module):
    def __init__(
        self, in_ch: int, out_ch: int, kernel_size: int = 3, stride: int = 1, padding: int = 1
    ):
        super().__init__()
        self.conv = nn.Conv2d(
            in_ch, out_ch * 2, kernel_size=kernel_size, stride=stride, padding=padding, bias=False
        )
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
        cos_basis = (torch.cos(angles) * window.unsqueeze(0)).unsqueeze(1)
        sin_basis = (-torch.sin(angles) * window.unsqueeze(0)).unsqueeze(1)
        self.register_buffer("cos_basis", cos_basis)
        self.register_buffer("sin_basis", sin_basis)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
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

        spec = self.spec(x)
        log_spec = torch.log(spec + 1e-6)
        s_mean = log_spec.mean(dim=(1, 2), keepdim=True)
        s_std = log_spec.std(dim=(1, 2), keepdim=True)
        log_spec = (log_spec - s_mean) / (s_std + 1e-6)

        feat = self.features(log_spec.unsqueeze(1))
        feat = feat.mean(dim=2).transpose(1, 2)

        w = F.softmax(self.attn(feat), dim=1)
        m = torch.sum(w * feat, dim=1)
        v = torch.sum(w * (feat - m.unsqueeze(1)) ** 2, dim=1).clamp(min=1e-6)
        pooled = torch.cat([m, torch.sqrt(v)], dim=-1)
        return self.head(pooled)


class LCNNModel(nn.Module):
    """Wrapper matching LFCCLightningModule's checkpoint state_dict prefix ('model.*')."""

    def __init__(self, n_fft: int = 512, hop_length: int = 160, dropout: float = 0.35):
        super().__init__()
        self.model = LCNNDetector(n_fft=n_fft, hop_length=hop_length, dropout=dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.model(x)


def load_lcnn(checkpoint_path):
    """Load LCNN weights from a Lightning .ckpt without importing Lightning."""
    checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
    model = LCNNModel()
    model.load_state_dict(checkpoint["state_dict"], strict=True)
    return model.eval()
