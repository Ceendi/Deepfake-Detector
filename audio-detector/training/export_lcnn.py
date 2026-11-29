"""Export the BEST LCNN (Linear Log-Spectrogram) checkpoint to ONNX + CPU benchmark."""

import argparse
import glob
import os
import re
import time

import numpy as np
import onnxruntime as ort
import torch

from train_lfcc import LFCCLightningModule

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CKPT_DIR = os.path.join(SCRIPT_DIR, "checkpoints", "lcnn_logspec")


def find_best_checkpoint(ckpt_dir: str) -> str:
    candidates = glob.glob(os.path.join(ckpt_dir, "lcnn-epoch=*-val_macro_eer=*.ckpt"))
    if not candidates:
        raise SystemExit(f"No checkpoints found in {ckpt_dir}")

    def parse_eer(path: str) -> float:
        m = re.search(r"val_macro_eer=([0-9]+\.[0-9]+)", os.path.basename(path))
        return float(m.group(1)) if m else 999.0

    return min(candidates, key=parse_eer)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", default=None)
    ap.add_argument("--out_dir", default=CKPT_DIR)
    args = ap.parse_args()

    ckpt = args.ckpt or find_best_checkpoint(CKPT_DIR)
    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "lcnn_logspec.onnx")

    print(f"Loading best LCNN checkpoint: {ckpt}")
    lit = LFCCLightningModule.load_from_checkpoint(ckpt, map_location="cpu")
    lit.eval()
    dummy = torch.randn(1, 48000, dtype=torch.float32)

    torch.onnx.export(
        lit.model,
        dummy,
        out_path,
        export_params=True,
        opset_version=17,
        do_constant_folding=True,
        input_names=["input_values"],
        output_names=["logits"],
        dynamic_axes={
            "input_values": {0: "batch_size", 1: "sequence_length"},
            "logits": {0: "batch_size"},
        },
        dynamo=False,
    )
    print(f"Exported: {out_path} ({os.path.getsize(out_path) / (1024*1024):.2f} MB)")

    sess = ort.InferenceSession(out_path, providers=["CPUExecutionProvider"])
    for sec in (1.0, 3.0):
        arr = np.random.randn(1, int(sec * 16000)).astype(np.float32) * 0.2
        sess.run(None, {"input_values": arr})
        t0 = time.perf_counter()
        for _ in range(20):
            sess.run(None, {"input_values": arr})
        print(f"  CPU latency ({sec:.0f}s): {(time.perf_counter() - t0) / 20 * 1000:.1f} ms")


if __name__ == "__main__":
    main()
