"""Inference thread pools follow ONNX_INTRA_THREADS instead of always taking every host core."""
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def runtimes(inference_module, monkeypatch):
    ort, torch = MagicMock(), MagicMock()
    monkeypatch.setattr(inference_module, "ort", ort)
    monkeypatch.setattr(inference_module, "torch", torch)
    monkeypatch.setattr(inference_module, "load_lcnn", MagicMock())
    monkeypatch.setattr(inference_module, "ensure_model_files", MagicMock())
    return ort, torch


def test_pinned_weights_are_ready_before_loading(inference_module, runtimes):
    ort, _ = runtimes
    inference_module.AudioInference()
    inference_module.ensure_model_files.assert_called_once_with(
        inference_module.MODELS_MANIFEST, inference_module.MODEL_DIR)
    loaded_onnx = [call.args[0] for call in ort.InferenceSession.call_args_list]
    assert loaded_onnx == [inference_module.WAVLM_ONNX_PATH, inference_module.LCNN_ONNX_PATH]
    assert inference_module.WAVLM_ONNX_PATH.startswith(inference_module.MODEL_DIR)
    assert inference_module.LCNN_ONNX_PATH.startswith(inference_module.MODEL_DIR)
    assert inference_module.LCNN_CKPT_PATH.startswith(inference_module.MODEL_DIR)
    inference_module.load_lcnn.assert_called_once_with(inference_module.LCNN_CKPT_PATH)


def test_configured_threads_size_both_runtimes(inference_module, runtimes, monkeypatch):
    ort, torch = runtimes
    monkeypatch.setattr(inference_module, "ONNX_INTRA_THREADS", 3)
    inference_module.AudioInference()
    options = ort.SessionOptions.return_value
    assert options.intra_op_num_threads == 3
    assert all(call.kwargs["sess_options"] is options for call in ort.InferenceSession.call_args_list)
    torch.set_num_threads.assert_called_once_with(3)


def test_zero_keeps_library_defaults(inference_module, runtimes, monkeypatch):
    ort, torch = runtimes
    monkeypatch.setattr(inference_module, "ONNX_INTRA_THREADS", 0)
    inference_module.AudioInference()
    assert "intra_op_num_threads" not in vars(ort.SessionOptions.return_value)
    torch.set_num_threads.assert_not_called()
