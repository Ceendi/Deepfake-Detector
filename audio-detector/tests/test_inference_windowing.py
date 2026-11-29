"""Unit tests for the 3.0 s sliding window / 1.0 s hop inference pipeline.

ML runtime deps (torch/onnxruntime/soundfile/matplotlib/training) are stubbed so
these tests run fast without loading checkpoints; numpy-dependent tests are skipped
gracefully in the minimal CI test environment.
"""

import importlib
import sys
from unittest.mock import MagicMock

import pytest

np = pytest.importorskip("numpy")

_STUBBED = [
    "torch",
    "soundfile",
    "onnxruntime",
    "matplotlib",
    "matplotlib.pyplot",
    "training",
    "training.train_lfcc",
]


@pytest.fixture(scope="module")
def inf_mod():
    from prometheus_client import REGISTRY

    saved = {name: sys.modules.get(name) for name in _STUBBED + ["src.inference"]}
    for name in _STUBBED:
        sys.modules[name] = MagicMock()
    for metric_name in ("audio_inference_duration_seconds", "audio_model_load_duration_seconds"):
        collector = REGISTRY._names_to_collectors.get(metric_name)
        if collector is not None:
            REGISTRY.unregister(collector)
    sys.modules.pop("src.inference", None)
    module = importlib.import_module("src.inference")
    yield module
    for name, original in saved.items():
        if original is not None:
            sys.modules[name] = original
        else:
            sys.modules.pop(name, None)


def _make_stubbed_inference(inf_mod, wavlm_logit: float, lcnn_logit: float, seen_shapes: list):
    inst = inf_mod.AudioInference.__new__(inf_mod.AudioInference)
    inst._wavlm_input_name = "input_values"
    inst._lcnn_input_name = "input_values"
    inst.lcnn_module = None

    def fake_wavlm_run(_out, feed):
        seen_shapes.append(("wavlm", feed["input_values"].shape))
        return [np.array([[wavlm_logit]], dtype=np.float32)]

    def fake_lcnn_run(_out, feed):
        seen_shapes.append(("lcnn", feed["input_values"].shape))
        return [np.array([[lcnn_logit]], dtype=np.float32)]

    inst.wavlm_session = MagicMock()
    inst.wavlm_session.run.side_effect = fake_wavlm_run
    inst.lcnn_session = MagicMock()
    inst.lcnn_session.run.side_effect = fake_lcnn_run
    inst._extract_audio = MagicMock()
    return inst


def test_pad_or_crop_3s_repeat_pads_short_clips(inf_mod):
    short = np.array([0.1, 0.2, 0.3, 0.4], dtype=np.float32)
    padded = inf_mod._pad_or_crop_3s(short, target_len=10)
    assert padded.shape == (10,)
    assert np.allclose(padded, [0.1, 0.2, 0.3, 0.4, 0.1, 0.2, 0.3, 0.4, 0.1, 0.2])


def test_sliding_window_6s_emits_1s_progress_and_deduplicates_clamped_windows(inf_mod):
    seen_shapes = []
    # Ensemble logit = 0.85 * 5.0 + 0.15 * 5.0 = 5.0; calibrated = 5.0 - 3.0 = +2.0 -> prob ~0.8808
    inst = _make_stubbed_inference(inf_mod, wavlm_logit=5.0, lcnn_logit=5.0, seen_shapes=seen_shapes)
    t = np.linspace(0, 6.0, 6 * 16000, endpoint=False, dtype=np.float32)
    inst._load_wav = MagicMock(return_value=0.3 * np.sin(2 * np.pi * 440 * t).astype(np.float32))

    progress_events = []

    def cb(pct, stage="INFERENCE", details=None):
        progress_events.append((pct, stage, details))

    res = inst.analyze("dummy.wav", mode="accurate", progress_callback=cb)

    # Frontend receives 6 segments (1 per second) for progress bar & timeline
    assert res["metadata"]["segments_processed"] == 6
    assert len(res["metadata"]["segment_predictions"]) == 6
    assert [(s["start_time"], s["end_time"]) for s in res["metadata"]["segment_predictions"]] == [
        (0.0, 1.0),
        (1.0, 2.0),
        (2.0, 3.0),
        (3.0, 4.0),
        (4.0, 5.0),
        (5.0, 6.0),
    ]

    # Clamped edge seconds (0 & 1 share [0..3s], 4 & 5 share [3..6s]) -> only 4 unique 3 s windows run
    assert res["metadata"]["unique_windows_evaluated"] == 4
    assert len(seen_shapes) == 8  # 4 unique windows * 2 models (wavlm + lcnn)
    assert all(shape == (1, 48000) for _, shape in seen_shapes)

    # Progress events report 1..6 out of 6 during INFERENCE
    inf_events = [e for e in progress_events if e[1] == "INFERENCE"]
    assert len(inf_events) == 6
    assert [e[2] for e in inf_events] == [
        {"current_segment": i, "total_segments": 6} for i in range(1, 7)
    ]
    assert res["verdict"] == "FAKE"
    assert res["prob_fake"] == pytest.approx(inf_mod._sigmoid(2.0), abs=1e-3)


def test_short_clip_under_3s_runs_once_with_repeat_padding(inf_mod):
    seen_shapes = []
    # Ensemble logit = 0.0 -> calibrated = -3.0 -> prob ~0.0474 (REAL)
    inst = _make_stubbed_inference(inf_mod, wavlm_logit=0.0, lcnn_logit=0.0, seen_shapes=seen_shapes)
    t = np.linspace(0, 1.8, int(1.8 * 16000), endpoint=False, dtype=np.float32)
    inst._load_wav = MagicMock(return_value=0.3 * np.sin(2 * np.pi * 440 * t).astype(np.float32))

    res = inst.analyze("short.wav", mode="accurate")

    assert res["metadata"]["segments_processed"] == 2
    assert len(res["metadata"]["segment_predictions"]) == 2
    assert res["metadata"]["unique_windows_evaluated"] == 1
    assert all(shape == (1, 48000) for _, shape in seen_shapes)
    assert res["verdict"] == "REAL"
    assert res["prob_fake"] == pytest.approx(inf_mod._sigmoid(-3.0), abs=1e-3)


def test_fast_mode_uses_only_lcnn_with_lcnn_calibration(inf_mod):
    seen_shapes = []
    # LCNN logit = 3.04 -> calibrated (3.04 - 1.04) = +2.0 -> prob ~0.8808
    inst = _make_stubbed_inference(inf_mod, wavlm_logit=-10.0, lcnn_logit=3.04, seen_shapes=seen_shapes)
    t = np.linspace(0, 3.0, 3 * 16000, endpoint=False, dtype=np.float32)
    inst._load_wav = MagicMock(return_value=0.3 * np.sin(2 * np.pi * 440 * t).astype(np.float32))

    res = inst.analyze("fast.wav", mode="fast")

    assert all(model == "lcnn" for model, _ in seen_shapes)
    assert res["verdict"] == "FAKE"
    assert res["prob_fake"] == pytest.approx(inf_mod._sigmoid(2.0), abs=1e-3)


def test_aggregate_window_scores_handles_single_outlier_and_sustained_splice(inf_mod):
    # Single noisy window on a 10 s real clip must NOT flip verdict to FAKE
    real_with_glitch = [
        (i * 16000, 0.65 if i == 3 else 0.02, 0.0) for i in range(8)
    ]
    assert inf_mod._aggregate_window_scores(real_with_glitch, 0.5) < 0.2

    # 3+ contiguous fake windows (partial deepfake splice inside a longer clip) ARE detected
    spliced_fake = [
        (i * 16000, 0.92 if i in (4, 5, 6) else 0.02, 0.0) for i in range(15)
    ]
    assert inf_mod._aggregate_window_scores(spliced_fake, 0.5) == pytest.approx(0.92, abs=1e-4)
