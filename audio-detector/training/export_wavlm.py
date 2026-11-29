"""Export the BEST WavLM-Base+ checkpoint to ONNX (FP32) + INT8 dynamic quantized + CPU benchmark.

Automatically selects the checkpoint with the lowest `val_macro_eer` in
`checkpoints/wavlm_base_plus/` (unless `--ckpt` is specified explicitly).
"""

import argparse
import glob
import os
import re
import time

import numpy as np
import onnxruntime as ort
import torch
from onnxruntime.quantization import QuantType, quantize_dynamic

from train_wavlm import WavLMLightningModule

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CKPT_DIR = os.path.join(SCRIPT_DIR, "checkpoints", "wavlm_base_plus")


def find_best_checkpoint(ckpt_dir: str) -> str:
    pattern = os.path.join(ckpt_dir, "wavlm*-val_macro_eer=*.ckpt")
    candidates = glob.glob(pattern)
    if not candidates:
        raise SystemExit(f"No checkpoints matching {pattern}")

    def parse_eer(path: str) -> float:
        m = re.search(r"val_macro_eer=([0-9]+\.[0-9]+)", os.path.basename(path))
        return float(m.group(1)) if m else 999.0

    return min(candidates, key=parse_eer)


def mb(path: str) -> float:
    total = os.path.getsize(path)
    data_file = path + ".data"
    if os.path.exists(data_file):
        total += os.path.getsize(data_file)
    return total / (1024 * 1024)


def export_and_quantize(ckpt_path: str, out_dir: str) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    fp32_path = os.path.join(out_dir, "wavlm_base_plus.onnx")
    int8_path = os.path.join(out_dir, "wavlm_base_plus_int8.onnx")

    print(f"Loading best checkpoint: {ckpt_path}")
    lit_model = WavLMLightningModule.load_from_checkpoint(ckpt_path, map_location="cpu", pretrained=False)
    lit_model.eval()
    export_model = lit_model.model

    dummy_input = torch.randn(1, 48000, dtype=torch.float32)  # 3.0s @ 16kHz
    print(f"Exporting FP32 ONNX -> {fp32_path} ...")
    torch.onnx.export(
        export_model,
        dummy_input,
        fp32_path,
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

    print(f"Quantizing dynamic INT8 (MatMul only, keeping waveform Conv in FP32) -> {int8_path} ...")
    quantize_dynamic(
        fp32_path,
        int8_path,
        weight_type=QuantType.QUInt8,
        op_types_to_quantize=["MatMul"],
    )
    print(f"  FP32 size: {mb(fp32_path):6.1f} MB")
    print(f"  INT8 size: {mb(int8_path):6.1f} MB ({mb(fp32_path) / mb(int8_path):.2f}x smaller)")
    return fp32_path, int8_path


def benchmark_cpu(fp32_path: str, int8_path: str) -> None:
    print("\n=== CPU Inference Fidelity & Latency Benchmark (1s vs 3s windows) ===")
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    s32 = ort.InferenceSession(fp32_path, sess_options=opts, providers=["CPUExecutionProvider"])
    s8 = ort.InferenceSession(int8_path, sess_options=opts, providers=["CPUExecutionProvider"])

    rng = np.random.default_rng(42)
    for sec in (1.0, 3.0):
        n = int(sec * 16000)
        xs = [(rng.standard_normal((1, n)).astype(np.float32) * 0.2) for _ in range(8)]
        # Warmup
        s32.run(None, {"input_values": xs[0]})
        s8.run(None, {"input_values": xs[0]})

        t0 = time.perf_counter()
        o32 = np.array([1.0 / (1.0 + np.exp(-float(s32.run(None, {"input_values": x})[0].reshape(-1)[0]))) for x in xs])
        dt32 = (time.perf_counter() - t0) / len(xs) * 1000.0

        t0 = time.perf_counter()
        o8 = np.array([1.0 / (1.0 + np.exp(-float(s8.run(None, {"input_values": x})[0].reshape(-1)[0]))) for x in xs])
        dt8 = (time.perf_counter() - t0) / len(xs) * 1000.0

        mae = float(np.abs(o32 - o8).mean())
        print(f"  Window {sec:.1f}s | FP32: {dt32:6.1f} ms/clip | INT8: {dt8:6.1f} ms/clip ({dt32/dt8:.2f}x) | prob MAE={mae:.5f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", default=None, help="Explicit checkpoint path (default: best val_macro_eer)")
    ap.add_argument("--out_dir", default=CKPT_DIR)
    args = ap.parse_args()

    ckpt = args.ckpt or find_best_checkpoint(CKPT_DIR)
    fp32, int8 = export_and_quantize(ckpt, args.out_dir)
    benchmark_cpu(fp32, int8)


if __name__ == "__main__":
    main()
