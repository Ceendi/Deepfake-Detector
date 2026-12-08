package com.deepfake.orchestrator.fusion;

/** Which modalities produced model evidence; a missing modality is marginalized, never zero-filled. */
public enum FusionBasis {
    AV, VIDEO_ONLY, AUDIO_ONLY
}
