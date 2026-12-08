package com.deepfake.orchestrator.fusion;

import java.math.BigDecimal;
import java.util.Map;

import org.jspecify.annotations.Nullable;

/**
 * One accepted modality score with the evidence stored in its per-source details
 * (docs/contracts/fusion-contract.md).
 */
public record SourceScore(BigDecimal prob, @Nullable Double rawLogit, Map<String, Object> details) {

    public SourceScore {
        if (prob == null || prob.signum() < 0 || prob.compareTo(BigDecimal.ONE) > 0) {
            throw new IllegalArgumentException("prob must be in [0, 1]");
        }
        if (rawLogit != null && !Double.isFinite(rawLogit)) {
            rawLogit = null;
        }
        details = details == null ? Map.of() : details;
    }

    public static SourceScore of(BigDecimal prob, @Nullable Map<String, Object> details) {
        Map<String, Object> stored = details == null ? Map.of() : details;
        Double rawLogit = stored.get("rawLogit") instanceof Number n ? n.doubleValue() : null;
        return new SourceScore(prob, rawLogit, stored);
    }

    /** True only for an explicit {@code reliability.face_found == false}; absence is not evidence. */
    public boolean faceNotFound() {
        return details.get("reliability") instanceof Map<?, ?> r && Boolean.FALSE.equals(r.get("face_found"));
    }

    public @Nullable Boolean faceFound() {
        return details.get("reliability") instanceof Map<?, ?> r && r.get("face_found") instanceof Boolean b ? b : null;
    }

    public boolean benignProcessingDetected() {
        return details.get("benignProcessing") instanceof Map<?, ?> b && Boolean.TRUE.equals(b.get("detected"));
    }

    public @Nullable Double avSyncScore() {
        if (details.get("avSync") instanceof Map<?, ?> s && s.get("score") instanceof Number n
                && Double.isFinite(n.doubleValue())) {
            return n.doubleValue();
        }
        return null;
    }
}
