"""Validate audio settings independently of optional model dependencies."""

from detector_runtime.config import number


def load_config():
    return {
        "AUDIO_DECISION_THRESHOLD": number(
            "AUDIO_DECISION_THRESHOLD", 0.50, maximum=1, exclusive=True
        ),
        "AUDIO_VAD_RMS_THRESHOLD": number("AUDIO_VAD_RMS_THRESHOLD", 0.005, minimum=0),
        "ENSEMBLE_W_WAVLM": number("ENSEMBLE_W_WAVLM", 0.85, minimum=0, maximum=1),
        "ENSEMBLE_W_LCNN": number("ENSEMBLE_W_LCNN", 0.15, minimum=0, maximum=1),
        "ENSEMBLE_CALIBRATION_BIAS": number(
            "ENSEMBLE_CALIBRATION_BIAS", 3.00, minimum=-100, maximum=100
        ),
        "LCNN_CALIBRATION_BIAS": number(
            "LCNN_CALIBRATION_BIAS", 1.04, minimum=-100, maximum=100
        ),
        "MEDIA_MAX_DURATION_SECONDS": number("MEDIA_MAX_DURATION_SECONDS", 1800, exclusive=True),
        "ONNX_INTRA_THREADS": number("ONNX_INTRA_THREADS", 0, integer=True),
    }
