package com.deepfake.orchestrator.fusion;

import org.jspecify.annotations.Nullable;

import com.deepfake.orchestrator.entity.Analysis;
import com.deepfake.orchestrator.entity.AnalysisType;

/**
 * Fusion input built from the persisted per-source outcomes. A modality without an accepted score
 * (VIDEO, AUDIO, or FULL with NOT_APPLICABLE audio) is absent and gets marginalized.
 */
public record FusionInput(AnalysisType type, @Nullable SourceScore video, @Nullable SourceScore audio) {

    public FusionInput {
        if (video == null && audio == null) {
            throw new IllegalArgumentException("Fusion needs at least one accepted source score");
        }
    }

    public static FusionInput of(Analysis a) {
        SourceScore video = a.getVideoProb() == null ? null : SourceScore.of(a.getVideoProb(), a.getVideoDetails());
        SourceScore audio = a.getAudioProb() == null ? null : SourceScore.of(a.getAudioProb(), a.getAudioDetails());
        return new FusionInput(a.getType(), video, audio);
    }

    public FusionBasis basis() {
        if (video != null && audio != null) {
            return FusionBasis.AV;
        }
        return video != null ? FusionBasis.VIDEO_ONLY : FusionBasis.AUDIO_ONLY;
    }

    /** LOW bucket: no usable face or detected benign processing on any present source. */
    public boolean lowReliability() {
        return (video != null && (video.faceNotFound() || video.benignProcessingDetected()))
                || (audio != null && (audio.faceNotFound() || audio.benignProcessingDetected()));
    }

    public @Nullable Boolean faceFound() {
        return video != null ? video.faceFound() : null;
    }

    public @Nullable Double avSyncScore() {
        Double v = video == null ? null : video.avSyncScore();
        Double a = audio == null ? null : audio.avSyncScore();
        if (v == null) return a;
        if (a == null) return v;
        return Math.max(v, a);
    }
}
