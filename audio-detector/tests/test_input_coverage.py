"""Sample-aware production analyze/consumer tests without model checkpoints."""
import json
import math
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pika
import pytest

from src.score_contract import NoSpeechError, normalize_audio_score

WIRE_FAILURE = json.loads((Path(__file__).resolve().parents[2] /
    "orchestrator/src/test/resources/contracts/audio-no-speech-result.json").read_text())


@pytest.fixture
def analyzer(inference_module):
    module = inference_module
    instance = module.AudioInference.__new__(module.AudioInference)
    instance._wavlm_input_name = "input_values"
    instance._lcnn_input_name = "input_values"
    instance.lcnn_module = None
    inputs = []
    # Choose logits such that calibrated prob = 0.70 (FAKE) in both fast and accurate modes.
    target_prob = 0.70
    calibrated_logit = math.log(target_prob / (1.0 - target_prob))
    lcnn_logit = calibrated_logit + module.LCNN_CALIBRATION_BIAS
    wavlm_logit = (
        calibrated_logit + module.ENSEMBLE_CALIBRATION_BIAS - module.ENSEMBLE_W_LCNN * lcnn_logit
    ) / module.ENSEMBLE_W_WAVLM

    def lcnn(_outputs, feed):
        inputs.append(("lcnn", feed["input_values"].copy()))
        return [np.array([[lcnn_logit]], dtype=np.float32)]

    def wavlm(_outputs, feed):
        inputs.append(("wavlm", feed["input_values"].copy()))
        return [np.array([[wavlm_logit]], dtype=np.float32)]

    instance.lcnn_session = MagicMock()
    instance.lcnn_session.run.side_effect = lcnn
    instance.wavlm_session = MagicMock()
    instance.wavlm_session.run.side_effect = wavlm
    instance.generate_gradcam = MagicMock()
    instance._check_duration = MagicMock()
    instance._extract_audio = MagicMock(
        side_effect=lambda path, sr, out: Path(out).write_bytes(b"wav")
    )

    def load(samples):
        instance._load_wav = MagicMock(return_value=np.asarray(samples, dtype=np.float32))
        return instance, inputs

    return load


@pytest.mark.parametrize("mode", ["fast", "accurate"])
@pytest.mark.parametrize("length,expected_segments,expected_windows", [
    (4000, 1, 1),
    (16000, 1, 1),
    (23840, 2, 1),
    (48000, 3, 1),
    (64000, 4, 2),
    (96000, 6, 4),
    (104000, 7, 5),
])
def test_actual_model_inputs_cover_all_samples_and_keep_regular_windows(
    analyzer, tmp_path, mode, length, expected_segments, expected_windows
):
    samples = (0.02 + np.arange(length) * 1e-7).astype(np.float32)
    instance, inputs = analyzer(samples)
    path = tmp_path / "input"
    result = instance.analyze(str(path), mode=mode)
    lcnn_inputs = [arr for name, arr in inputs if name == "lcnn"]
    wavlm_inputs = [arr for name, arr in inputs if name == "wavlm"]
    assert len(lcnn_inputs) == expected_windows
    if mode == "fast":
        assert wavlm_inputs == []
    else:
        assert len(wavlm_inputs) == expected_windows

    covered = np.zeros(length, dtype=bool)
    for model_input in lcnn_inputs:
        assert model_input.shape == (1, 48000)
        if length <= 48000:
            np.testing.assert_array_equal(model_input[0, :length], samples)
            covered[:] = True
        else:
            # Find the matching contiguous window inside samples.
            start = int(np.argmin(np.abs(samples - model_input[0, 0])))
            np.testing.assert_array_equal(model_input[0], samples[start : start + 48000])
            covered[start : start + 48000] = True
    assert covered.all()

    segments = result["metadata"]["segment_predictions"]
    assert len(segments) == expected_segments
    assert result["metadata"]["segments_processed"] == expected_segments
    assert result["metadata"]["unique_windows_evaluated"] == expected_windows
    assert result["metadata"]["duration_seconds"] == round(length / 16000.0, 2)
    assert result["metadata"]["raw_prob_fake"] == pytest.approx(0.70, abs=1e-4)
    assert result["prob_fake"] == normalize_audio_score(
        result["metadata"]["raw_prob_fake"], result["metadata"]["threshold_used"]
    )
    assert result["verdict"] == "FAKE"
    assert result["confidence"] == round(2 * abs(result["prob_fake"] - 0.5), 4)
    assert result["metadata"]["score_contract"] == "audio-threshold-v1"
    assert not Path(f"{path}_16k.wav").exists()


@pytest.mark.parametrize("mode", ["fast", "accurate"])
def test_tail_only_audible_signal_reaches_inference(analyzer, tmp_path, mode):
    samples = np.zeros(23840, dtype=np.float32)
    samples[16000:] = 0.01
    instance, inputs = analyzer(samples)
    result = instance.analyze(str(tmp_path / "tail"), mode=mode)
    lcnn_inputs = [arr for name, arr in inputs if name == "lcnn"]
    assert len(lcnn_inputs) == 1
    assert result["metadata"]["segments_processed"] == 2
    (segment,) = result["metadata"]["segment_predictions"]
    assert (segment["start_time"], segment["end_time"]) == (1.0, 1.49)


@pytest.mark.parametrize("mode", ["fast", "accurate"])
@pytest.mark.parametrize("length,amplitude", [
    (0, 0.0), (4000, 0.0), (16000, 0.0), (23840, 0.0),
    (4000, 0.001), (16000, 0.001), (23840, 0.001),
])
def test_silence_quiet_and_empty_audio_fail_without_model_evidence(
    analyzer, tmp_path, mode, length, amplitude
):
    instance, inputs = analyzer(np.full(length, amplitude, dtype=np.float32))
    progress = MagicMock()
    path = tmp_path / "silent"
    with pytest.raises(NoSpeechError) as error:
        instance.analyze(str(path), mode=mode, progress_callback=progress)
    assert error.value.code == "NO_SPEECH"
    assert inputs == []
    instance.lcnn_session.run.assert_not_called()
    instance.wavlm_session.run.assert_not_called()
    instance.generate_gradcam.assert_not_called()
    assert not any(call.args[0] == 100 for call in progress.call_args_list)
    assert not Path(f"{path}_16k.wav").exists()
    assert not Path(f"{path}_gradcam.png").exists()


@pytest.mark.parametrize("mode", ["fast", "accurate"])
@pytest.mark.parametrize("failed_transport", [None, "publish", "ack"])
def test_actual_analyze_no_speech_publishes_confirmed_failed_before_ack(
    analyzer, monkeypatch, mode, failed_transport
):
    from src import consumer

    instance, inputs = analyzer(np.zeros(23840, dtype=np.float32))
    monkeypatch.setattr(consumer, "audio_inference", instance)
    redis = MagicMock()
    redis.exists.return_value = 0
    monkeypatch.setattr(consumer.runtime, "redis_client", redis)
    s3 = MagicMock()
    s3.download_file.side_effect = lambda bucket, key, path, **kw: Path(path).write_bytes(b"input")
    monkeypatch.setattr(consumer.runtime, "s3_client", s3)
    channel = MagicMock()
    if failed_transport == "ack":
        channel.basic_ack.side_effect = pika.exceptions.StreamLostError("lost before ack")
    published = []

    def confirm(**kwargs):
        if kwargs["routing_key"] != "analysis.results":
            return
        channel.basic_ack.assert_not_called()
        assert kwargs["mandatory"] is True
        assert kwargs["properties"].delivery_mode == 2
        payload = json.loads(kwargs["body"])
        published.append(payload)
        if failed_transport == "publish":
            raise pika.exceptions.NackError([])

    channel.basic_publish.side_effect = confirm
    task = {
        "analysis_id": WIRE_FAILURE["analysis_id"],
        "correlation_id": WIRE_FAILURE["correlation_id"],
        "file_bucket": "test",
        "file_key": "silent.wav",
        "mode": mode,
    }
    args = (channel, MagicMock(delivery_tag=7), MagicMock(headers={}), json.dumps(task).encode())
    if failed_transport == "publish":
        with pytest.raises(pika.exceptions.NackError):
            consumer._handle_message(*args)
        channel.basic_ack.assert_not_called()
    elif failed_transport == "ack":
        with pytest.raises(pika.exceptions.StreamLostError):
            consumer._handle_message(*args)
        channel.basic_ack.assert_called_once_with(delivery_tag=7)
    else:
        consumer._handle_message(*args)
        channel.basic_ack.assert_called_once_with(delivery_tag=7)
    assert published == [WIRE_FAILURE]
    assert inputs == []
    s3.upload_file.assert_not_called()
    input_path = s3.download_file.call_args.args[2]
    assert not Path(input_path).exists()
    assert not Path(input_path).parent.exists()
