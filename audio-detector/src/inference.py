import math
import os
import subprocess
import sys
import time

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
import soundfile as sf
import torch
from prometheus_client import Gauge, Histogram

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

from training.train_lfcc import LFCCLightningModule  # noqa: E402

WAVLM_ONNX_PATH = os.getenv(
    "WAVLM_ONNX_PATH",
    os.path.join(
        PROJECT_ROOT, "training", "checkpoints", "wavlm_base_plus", "wavlm_base_plus_int8.onnx"
    ),
)
LCNN_ONNX_PATH = os.getenv(
    "LCNN_ONNX_PATH",
    os.path.join(PROJECT_ROOT, "training", "checkpoints", "lcnn_logspec", "lcnn_logspec.onnx"),
)
LCNN_CKPT_PATH = os.getenv(
    "LCNN_CKPT_PATH",
    os.path.join(
        PROJECT_ROOT,
        "training",
        "checkpoints",
        "lcnn_logspec",
        "lcnn-epoch=14-val_macro_eer=0.0380.ckpt",
    ),
)

SAMPLE_RATE = 16000
WINDOW_SEC = 3.0
HOP_SEC = 1.0
WINDOW_SAMPLES = int(WINDOW_SEC * SAMPLE_RATE)  # 48_000 samples (3.0 s)
HOP_SAMPLES = int(HOP_SEC * SAMPLE_RATE)  # 16_000 samples (1.0 s)
VAD_RMS_THRESHOLD = float(os.getenv("AUDIO_VAD_RMS_THRESHOLD", "0.005"))

# Logit-space ensemble & validation-calibrated decision biases (see training/ARCHITECTURE_AND_GUIDE.md).
# Subtracting the calibrated bias centers the optimal EER boundary cleanly at prob = 0.50.
ENSEMBLE_W_WAVLM = float(os.getenv("ENSEMBLE_W_WAVLM", "0.85"))
ENSEMBLE_W_LCNN = float(os.getenv("ENSEMBLE_W_LCNN", "0.15"))
ENSEMBLE_CALIBRATION_BIAS = float(os.getenv("ENSEMBLE_CALIBRATION_BIAS", "3.00"))
LCNN_CALIBRATION_BIAS = float(os.getenv("LCNN_CALIBRATION_BIAS", "1.04"))
DECISION_THRESHOLD = float(os.getenv("AUDIO_DECISION_THRESHOLD", "0.50"))

INFERENCE_TIME = Histogram(
    "audio_inference_duration_seconds",
    "Time taken to run inference on an audio file",
    buckets=[0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 20.0, 30.0],
)
MODEL_LOAD_TIME = Gauge(
    "audio_model_load_duration_seconds",
    "Time taken to load the audio models into memory",
)


def _sigmoid(x: float) -> float:
    x_clamped = max(-40.0, min(40.0, float(x)))
    return 1.0 / (1.0 + math.exp(-x_clamped))


def _pad_or_crop_3s(chunk: np.ndarray, target_len: int = WINDOW_SAMPLES) -> np.ndarray:
    """Repeat-pad clips shorter than 3.0 s (matches training/eval; avoids zero-silence bias)."""
    chunk = np.asarray(chunk, dtype=np.float32).reshape(-1)
    n = chunk.shape[0]
    if n == 0:
        return np.zeros(target_len, dtype=np.float32)
    if n < target_len:
        reps = (target_len + n - 1) // n
        chunk = np.tile(chunk, reps)[:target_len]
    return np.ascontiguousarray(chunk[:target_len], dtype=np.float32)


def _aggregate_window_scores(
    evaluated_windows: list[tuple[int, float, float]], threshold: float
) -> float:
    """Aggregate unique evaluated 3 s window scores without double-counting clamped edges.

    Uses the mean across unique windows for low false-positive variance on genuine speech,
    while elevating sustained fake clusters (>= 3 consecutive unique windows above threshold,
    i.e. >= 5 s of continuous spoofed speech) so partial deepfakes in longer clips are caught.
    """
    if not evaluated_windows:
        return threshold

    probs = [prob for _, prob, _ in evaluated_windows]
    mean_prob = float(np.mean(probs))

    # Detect sustained contiguous fake clusters across consecutive 1 s-stepped unique windows.
    best_cluster_mean = 0.0
    cluster_probs: list[float] = []
    prev_start: int | None = None
    for win_start, prob, _ in evaluated_windows:
        if prob > threshold:
            if prev_start is not None and (win_start - prev_start) <= HOP_SAMPLES:
                cluster_probs.append(prob)
            else:
                cluster_probs = [prob]
            prev_start = win_start
            if len(cluster_probs) >= 3:
                best_cluster_mean = max(best_cluster_mean, float(np.mean(cluster_probs)))
        else:
            cluster_probs = []
            prev_start = None

    return max(mean_prob, best_cluster_mean)


class AudioInference:
    def __init__(self):
        start_load = time.time()

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.wavlm_session = ort.InferenceSession(
            WAVLM_ONNX_PATH, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._wavlm_input_name = self.wavlm_session.get_inputs()[0].name

        self.lcnn_session = ort.InferenceSession(
            LCNN_ONNX_PATH, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._lcnn_input_name = self.lcnn_session.get_inputs()[0].name

        # Lightweight 2.86 MB PyTorch LCNN checkpoint used exclusively for Grad-CAM heatmaps.
        self.lcnn_module = None
        if os.path.exists(LCNN_CKPT_PATH):
            self.lcnn_module = LFCCLightningModule.load_from_checkpoint(
                LCNN_CKPT_PATH, map_location=torch.device("cpu")
            )
            self.lcnn_module.eval()

        MODEL_LOAD_TIME.set(time.time() - start_load)

    def _extract_audio(self, input_path, sr, out_path):
        # Surface ffmpeg failures here: with stderr discarded a bad input only blew up later
        # as a cryptic sf.read error on the missing/empty wav.
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", input_path, "-ar", str(sr), "-ac", "1", out_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            tail = proc.stderr.decode(errors="replace").strip()[-500:]
            raise RuntimeError(f"ffmpeg extraction failed (rc={proc.returncode}): {tail}")

    def _load_wav(self, path) -> np.ndarray:
        # torchaudio 2.11 routes load() through torchcodec (not bundled); soundfile is already a
        # dependency and backend-independent. ffmpeg wrote mono wavs, so take channel 0.
        data, _ = sf.read(path, dtype="float32", always_2d=True)
        return np.ascontiguousarray(data[:, 0], dtype=np.float32)

    def _predict_window(self, chunk_3s: np.ndarray, mode: str) -> tuple[float, float]:
        """Run calibrated 3.0 s window prediction; returns (prob_fake, raw_logit)."""
        x = _pad_or_crop_3s(chunk_3s)[None, :]  # (1, 48000) float32
        logit_lcnn = float(
            self.lcnn_session.run(None, {self._lcnn_input_name: x})[0].reshape(-1)[0]
        )

        if mode == "fast":
            prob = _sigmoid(logit_lcnn - LCNN_CALIBRATION_BIAS)
            return prob, logit_lcnn

        logit_wavlm = float(
            self.wavlm_session.run(None, {self._wavlm_input_name: x})[0].reshape(-1)[0]
        )
        logit_ens = ENSEMBLE_W_WAVLM * logit_wavlm + ENSEMBLE_W_LCNN * logit_lcnn
        prob = _sigmoid(logit_ens - ENSEMBLE_CALIBRATION_BIAS)
        return prob, logit_ens

    def generate_gradcam(self, audio_chunk_16k, out_png_path):
        if self.lcnn_module is None:
            return None

        if isinstance(audio_chunk_16k, np.ndarray):
            chunk_t = torch.from_numpy(_pad_or_crop_3s(audio_chunk_16k))
        else:
            chunk_t = torch.from_numpy(
                _pad_or_crop_3s(audio_chunk_16k.detach().cpu().numpy())
            )

        self.lcnn_module.eval()
        self.lcnn_module.zero_grad(set_to_none=True)
        activations = []
        gradients = []

        def fwd_hook(module, inp, output):
            activations.append(output)

        def bwd_hook(module, grad_in, grad_out):
            gradients.append(grad_out[0])

        target_layer = self.lcnn_module.model.features[-1]
        h1 = target_layer.register_forward_hook(fwd_hook)
        h2 = target_layer.register_full_backward_hook(bwd_hook)

        try:
            audio_in = chunk_t.unsqueeze(0).requires_grad_(True)
            logits = self.lcnn_module(audio_in)
            logits.sum().backward()
        finally:
            h1.remove()
            h2.remove()

        with torch.no_grad():
            x = chunk_t.unsqueeze(0)
            x_norm = (x - x.mean(dim=-1, keepdim=True)) / (x.std(dim=-1, keepdim=True) + 1e-7)
            log_spec = torch.log(self.lcnn_module.model.spec(x_norm) + 1e-6).squeeze(0).cpu()

        self.lcnn_module.zero_grad(set_to_none=True)

        if not activations or not gradients:
            plt.imsave(out_png_path, log_spec.numpy(), cmap="viridis", origin="lower")
            return out_png_path

        acts = activations[0].squeeze(0).detach()  # (128, F', T')
        grads = gradients[0].squeeze(0).detach()  # (128, F', T')

        weights = torch.mean(grads, dim=(1, 2))
        cam = torch.relu(torch.sum(weights[:, None, None] * acts, dim=0)).cpu().numpy()
        cam = cam - np.min(cam)
        cam = cam / (np.max(cam) + 1e-8)

        cam_tensor = torch.from_numpy(cam).unsqueeze(0).unsqueeze(0).float()
        cam_resized = torch.nn.functional.interpolate(
            cam_tensor,
            size=(log_spec.shape[0], log_spec.shape[1]),
            mode="bilinear",
            align_corners=False,
        )
        cam = cam_resized.squeeze().numpy()

        plt.figure(figsize=(10, 4))
        plt.imshow(log_spec.numpy(), aspect="auto", origin="lower", cmap="viridis")
        plt.imshow(cam, aspect="auto", origin="lower", cmap="jet", alpha=0.5)
        plt.axis("off")
        plt.tight_layout()
        plt.savefig(out_png_path, bbox_inches="tight", pad_inches=0)
        plt.close()

        return out_png_path

    def _generate_insights(self, segment_predictions, overall_prob, threshold):
        insights = []
        if not segment_predictions:
            return ["Brak danych do analizy odcinkowej."]

        if overall_prob > max(0.85, threshold + 0.35):
            insights.append(
                "Całe nagranie wykazuje spójne, bardzo wysokie parametry syntezy AI - "
                "model wskazuje na mocną ingerencję lub całkowite wygenerowanie głosu."
            )
        elif overall_prob < min(0.15, threshold - 0.35):
            insights.append(
                "Sygnał audio jest w pełni naturalny, nie wykryto żadnych śladów modulacji AI."
            )

        fake_segments = [s for s in segment_predictions if s["prob_fake"] > threshold]

        if fake_segments and overall_prob <= max(0.85, threshold + 0.35):
            clusters = []
            current_cluster = [fake_segments[0]]
            for s in fake_segments[1:]:
                last_s = current_cluster[-1]
                if s["start_time"] - last_s["start_time"] <= HOP_SEC + 0.1:
                    current_cluster.append(s)
                else:
                    clusters.append(current_cluster)
                    current_cluster = [s]
            clusters.append(current_cluster)

            biggest_cluster = max(clusters, key=len)
            start_time = biggest_cluster[0]["start_time"]
            end_time = biggest_cluster[-1]["end_time"]

            if len(biggest_cluster) >= 3:
                insights.append(
                    f"Najwyższe stężenie cech deepfake występuje w fragmencie nagrania "
                    f"od {start_time:.1f}s do {end_time:.1f}s."
                )
            elif len(fake_segments) <= 3 and overall_prob < threshold:
                peak = max(fake_segments, key=lambda x: x["prob_fake"])
                insights.append(
                    f"Nagranie brzmi w większości naturalnie, jednak zidentyfikowano krótkie, "
                    f"podejrzane artefakty w okolicy {peak['start_time']:.1f}s - {peak['end_time']:.1f}s."
                )

        if not insights:
            insights.append(
                "Analiza wykazuje niejednoznaczne cechy - zalecana dodatkowa weryfikacja."
            )

        return insights

    @INFERENCE_TIME.time()
    def analyze(self, file_path, mode="accurate", progress_callback=None):
        start_analysis = time.time()

        threshold = DECISION_THRESHOLD
        calibration_bias = (
            LCNN_CALIBRATION_BIAS if mode == "fast" else ENSEMBLE_CALIBRATION_BIAS
        )

        # Stage values are the contract set (amqp-messages.md): LOADING / PREPROCESSING /
        # INFERENCE / POSTPROCESSING — clients switch on them, no detector-specific names.
        if progress_callback:
            progress_callback(5, "PREPROCESSING")

        # Derive temp paths from file_path (carries the analysis id) — fixed /tmp names would
        # collide between concurrent tasks (prefetch > 1 or a second worker in one container).
        path_16k = f"{file_path}_16k.wav"
        self._extract_audio(file_path, SAMPLE_RATE, path_16k)

        if progress_callback:
            progress_callback(10, "PREPROCESSING")

        wav_16k = self._load_wav(path_16k)
        if os.path.exists(path_16k):
            os.remove(path_16k)

        n = len(wav_16k)
        duration_sec = n / float(SAMPLE_RATE)

        # 1.0 s timeline positions (keeps frontend progress bar & timeline resolution identical),
        # each evaluated with a centered 3.0 s context window so model accuracy is preserved.
        if n <= HOP_SAMPLES:
            num_segments = 1
        else:
            rem = n % HOP_SAMPLES
            num_segments = (n // HOP_SAMPLES) + (1 if rem >= int(0.1 * SAMPLE_RATE) else 0)

        segment_predictions = []
        window_cache: dict[int, tuple[float, float]] = {}
        evaluated_windows: list[tuple[int, float, float]] = []
        highest_fake_prob = -1.0
        worst_chunk_16k = None

        for sec in range(num_segments):
            slot_start = sec * HOP_SAMPLES
            slot_end = min(n, slot_start + HOP_SAMPLES)
            slot_wav = wav_16k[slot_start:slot_end]

            pct = min(94, 15 + int(((sec + 1) / num_segments) * 79))

            # --- VAD (Voice Activity Detection on the 1 s slot) ---
            rms_energy = (
                float(np.sqrt(np.mean(slot_wav * slot_wav))) if len(slot_wav) > 0 else 0.0
            )
            if rms_energy < VAD_RMS_THRESHOLD:
                if progress_callback:
                    progress_callback(
                        pct,
                        "INFERENCE",
                        {"current_segment": sec + 1, "total_segments": num_segments},
                    )
                continue
            # ------------------------------------------------------

            if n <= WINDOW_SAMPLES:
                win_start = 0
                chunk_3s = _pad_or_crop_3s(wav_16k)
            else:
                center = sec * HOP_SAMPLES + HOP_SAMPLES // 2
                win_start = max(0, min(n - WINDOW_SAMPLES, center - WINDOW_SAMPLES // 2))
                chunk_3s = wav_16k[win_start : win_start + WINDOW_SAMPLES]

            if win_start in window_cache:
                final_prob, _ = window_cache[win_start]
            else:
                final_prob, raw_logit = self._predict_window(chunk_3s, mode)
                window_cache[win_start] = (final_prob, raw_logit)
                evaluated_windows.append((win_start, final_prob, raw_logit))

            start_time = round(sec * HOP_SEC, 2)
            end_time = round(min((sec + 1) * HOP_SEC, duration_sec), 2)
            if end_time <= start_time:
                end_time = round(start_time + HOP_SEC, 2)

            segment_predictions.append(
                {
                    "start_time": start_time,
                    "end_time": end_time,
                    "prob_fake": round(final_prob, 4),
                }
            )

            if final_prob > highest_fake_prob:
                highest_fake_prob = final_prob
                worst_chunk_16k = chunk_3s

            if progress_callback:
                progress_callback(
                    pct,
                    "INFERENCE",
                    {"current_segment": sec + 1, "total_segments": num_segments},
                )

        # Fallback for very quiet but non-silent recordings where every 1 s slot fell below VAD:
        # both WavLM and LCNN standardize input amplitude internally, so we can still classify.
        if not segment_predictions and n > 0 and float(np.max(np.abs(wav_16k))) > 1e-5:
            if n <= WINDOW_SAMPLES:
                win_start = 0
                chunk_3s = _pad_or_crop_3s(wav_16k)
            else:
                win_start = (n - WINDOW_SAMPLES) // 2
                chunk_3s = wav_16k[win_start : win_start + WINDOW_SAMPLES]
            final_prob, raw_logit = self._predict_window(chunk_3s, mode)
            evaluated_windows.append((win_start, final_prob, raw_logit))
            segment_predictions.append(
                {
                    "start_time": 0.0,
                    "end_time": round(max(duration_sec, 0.1), 2),
                    "prob_fake": round(final_prob, 4),
                }
            )
            worst_chunk_16k = chunk_3s

        gradcam_path = f"{file_path}_gradcam.png"
        if worst_chunk_16k is not None:
            if progress_callback:
                progress_callback(95, "POSTPROCESSING")
            generated = self.generate_gradcam(worst_chunk_16k, gradcam_path)
            if generated is None:
                gradcam_path = ""

        if progress_callback:
            progress_callback(100, "POSTPROCESSING")

        overall_prob = _aggregate_window_scores(evaluated_windows, threshold)
        insights = self._generate_insights(segment_predictions, overall_prob, threshold)
        end_analysis = time.time()

        result = {
            "prob_fake": round(overall_prob, 4),
            "verdict": "FAKE" if overall_prob > threshold else "REAL",
            "confidence": round(
                abs(overall_prob - threshold) / max(threshold, 1.0 - threshold), 4
            ),
            "model_version": f"v2.0.0-{mode}",
            "metadata": {
                "duration_seconds": round(duration_sec, 2),
                "analysis_time_seconds": round(end_analysis - start_analysis, 2),
                "segments_processed": num_segments,
                "unique_windows_evaluated": len(evaluated_windows),
                "window_seconds": WINDOW_SEC,
                "hop_seconds": HOP_SEC,
                "segment_predictions": segment_predictions,
                "insights": insights,
                "threshold_used": threshold,
                "calibration_bias": calibration_bias,
                "mode_used": mode,
            },
        }
        if gradcam_path:
            result["local_gradcam_path"] = gradcam_path
        return result
