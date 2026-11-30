"""Lightweight regression of the decision scale, inference wiring and AMQP producer."""
import json
import math
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.score_contract import (
    NoSpeechError,
    build_audio_result,
    generate_insights,
    normalize_audio_score,
)

FIXTURES = json.loads((Path(__file__).resolve().parents[2] /
    "orchestrator/src/test/resources/contracts/audio-score-results.json").read_text())


@pytest.mark.parametrize("case", FIXTURES, ids=lambda case: case["label"])
def test_shared_wire_fixture_and_producer(case, monkeypatch):
    from src import consumer
    result = build_audio_result([{
        "start_time": 0.0, "end_time": 1.0, "raw_prob_fake": case["raw_score"]
    }], case["threshold"], case["mode"])
    inference = MagicMock()
    inference.analyze.return_value = result
    monkeypatch.setattr(consumer, "audio_inference", inference)
    monkeypatch.setattr(consumer.runtime, "s3_client", MagicMock())
    redis = MagicMock()
    redis.exists.return_value = 0
    redis.set.return_value = True
    monkeypatch.setattr(consumer.runtime, "redis_client", redis)
    channel = MagicMock()
    task = {"analysis_id": case["payload"]["analysis_id"],
                "correlation_id": case["payload"]["correlation_id"],
                "file_bucket": "test", "file_key": "audio.wav", "mode": case["mode"]}
    consumer._handle_message(channel, MagicMock(delivery_tag=7), MagicMock(headers={}),
                             json.dumps(task).encode())
    published = [json.loads(call.kwargs["body"]) for call in channel.basic_publish.call_args_list
                 if call.kwargs["routing_key"] == "analysis.results"]
    assert published == [case["payload"]]
    channel.basic_ack.assert_called_once_with(delivery_tag=7)
    assert inference.analyze.call_args.kwargs["mode"] == case["mode"]
    probability = result["prob_fake"]
    assert (probability > 0.5) == (case["raw_score"] > case["threshold"])
    assert result["verdict"] == ("FAKE" if probability > 0.5 else "REAL")
    assert result["confidence"] == round(abs(probability - 0.5) * 2, 4)
    assert round(probability, 4) == probability


@pytest.mark.parametrize("threshold", [0.3049, 0.3, 0.1, 0.9, math.nextafter(0.0, 1.0)])
def test_endpoints_monotonicity_and_rounding(threshold):
    scores = sorted([i / 10000 for i in range(10001)] +
                    [math.nextafter(threshold, 0), threshold, math.nextafter(threshold, 1)])
    probabilities = [normalize_audio_score(score, threshold) for score in scores]
    assert probabilities == sorted(probabilities)
    assert probabilities[0] == 0
    assert probabilities[-1] == 1
    assert normalize_audio_score(threshold, threshold) == 0.5
    assert all((p > 0.5) == (s > threshold) for s, p in zip(scores, probabilities))


@pytest.mark.parametrize("raw,threshold", [(float("nan"), .3), (float("inf"), .3),
    (-.1, .3), (1.1, .3), (.4, 0), (.4, 1), (.4, float("nan"))])
def test_invalid_configuration_or_model_score_is_rejected(raw, threshold):
    with pytest.raises(ValueError):
        normalize_audio_score(raw, threshold)


def test_pooling_uses_raw_scores_before_mapping_and_rounding():
    raw = [.1, .2, .3, .4, .5, .6, .7, .8, .9, 1.]
    result = build_audio_result([{"start_time": i*.5, "end_time": i*.5+1, "raw_prob_fake": s}
                                for i, s in enumerate(raw)], .3, "accurate")
    assert result["metadata"]["raw_prob_fake"] == pytest.approx(.9)
    assert result["prob_fake"] == normalize_audio_score(result["metadata"]["raw_prob_fake"], .3)
    assert result["metadata"]["segment_predictions"][3]["prob_fake"] > .5
    assert result["metadata"]["segment_predictions"][3]["raw_prob_fake"] == .4


@pytest.mark.parametrize("threshold", [.3049, .3, math.nextafter(0.0, 1.0)])
def test_empty_speech_is_explicit_failure_without_a_verdict(threshold):
    with pytest.raises(NoSpeechError) as error:
        build_audio_result([], threshold, "fast")
    assert error.value.code == "NO_SPEECH"
    assert "Wgraj nagranie" in str(error.value)


def test_insights_use_the_published_scale_and_strict_boundary():
    at_threshold = [{"start_time": i*.5, "end_time": i*.5+1, "prob_fake": .5} for i in range(3)]
    assert "niejednoznaczne" in generate_insights(at_threshold, .5)[0]
    above = [dict(s, prob_fake=.5001, raw_prob_fake=.300000001) for s in at_threshold]
    assert "od 0.0s do 2.0s" in generate_insights(above, .5001)[0]


@pytest.mark.parametrize("mode", ["fast", "accurate"])
@pytest.mark.parametrize("raw_score", [0.1, 0.4, 0.9])
def test_real_analyze_path_selects_model_and_builds_contract(
    inference_module, tmp_path, mode, raw_score
):
    module = inference_module
    instance = module.AudioInference.__new__(module.AudioInference)
    instance._check_duration = MagicMock()
    instance._extract_audio = MagicMock()
    instance._load_wav = MagicMock(return_value=np.full(16000, 0.1, dtype=np.float32))
    instance.generate_gradcam = MagicMock()
    instance.lcnn_module = None
    instance._wavlm_input_name = "input_values"
    instance._lcnn_input_name = "input_values"

    cal_logit = math.log(raw_score / (1.0 - raw_score))
    lcnn_logit = cal_logit + module.LCNN_CALIBRATION_BIAS
    wavlm_logit = (
        cal_logit + module.ENSEMBLE_CALIBRATION_BIAS - module.ENSEMBLE_W_LCNN * lcnn_logit
    ) / module.ENSEMBLE_W_WAVLM

    instance.lcnn_session = MagicMock()
    instance.lcnn_session.run.return_value = [np.array([[lcnn_logit]], dtype=np.float32)]
    instance.wavlm_session = MagicMock()
    instance.wavlm_session.run.return_value = [np.array([[wavlm_logit]], dtype=np.float32)]

    result = instance.analyze(str(tmp_path / "input"), mode=mode)
    threshold = module.DECISION_THRESHOLD
    assert result["prob_fake"] == normalize_audio_score(raw_score, threshold)
    assert result["metadata"]["threshold_used"] == threshold
    assert result["metadata"]["mode_used"] == mode
    assert result["metadata"]["raw_prob_fake"] == pytest.approx(raw_score, abs=1e-6)
    assert result["metadata"]["segment_predictions"][0]["prob_fake"] == result["prob_fake"]
    if mode == "fast":
        instance.lcnn_session.run.assert_called_once()
        instance.wavlm_session.run.assert_not_called()
    else:
        instance.wavlm_session.run.assert_called_once()
        instance.lcnn_session.run.assert_called_once()
