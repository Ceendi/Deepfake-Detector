package com.deepfake.orchestrator.service;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.function.Function;
import java.util.regex.Pattern;

import org.jspecify.annotations.Nullable;

import lombok.extern.slf4j.Slf4j;

/**
 * Maps the AMQP result payload onto the per-source details JSON persisted on the analysis
 * (docs/contracts/amqp-messages.md). Top-level keys are camelCase (REST convention);
 * {@code metadata} is detector-defined and passed through as-is, except for the segment cap.
 * Optional fusion evidence fields are validated per docs/contracts/fusion-contract.md; an invalid
 * one is dropped with a WARN and never rejects the result, because {@code prob_fake} stays valid.
 * Stateless — instantiated directly by {@link AnalysisService}, no wiring needed.
 */
@Slf4j
class ResultDetailsExtractor {

    // Single safe filename under this analysis and source (docs/contracts/object-storage.md).
    private static final String ARTIFACT_NAME = "[A-Za-z0-9_.-]+\\.png";

    // 1h of audio ≈ 7200 half-second segments (~0.5 MB JSONB); uniform stride keeps the timeline shape.
    static final int MAX_SEGMENTS = 500;

    static final int MAX_RELIABILITY_KEYS = 16;
    private static final Set<String> RELIABILITY_NUMBER_KEYS = Set.of(
            "face_size_px", "laplacian_blur", "est_bitrate_crf", "speech_ratio", "snr_db",
            "eff_bandwidth_hz", "face_track_count", "clip_duration_s", "stall_ood_dist");
    private static final Set<String> RELIABILITY_BOOLEAN_KEYS = Set.of("face_found");
    private static final Set<String> MODALITY_VERDICTS = Set.of("FAKE", "REAL", "UNCERTAIN");

    /** Returns the details to persist, or null when the result carries nothing beyond prob_fake. */
    @Nullable Map<String, Object> extract(Map<String, Object> result, UUID analysisId, String source) {
        Map<String, Object> details = new LinkedHashMap<>();
        Object modelVersion = result.get("model_version");
        if (modelVersion != null) {
            details.put("modelVersion", modelVersion.toString());
        }
        Object confidence = result.get("confidence");
        if (confidence != null) {
            details.put("confidence", new BigDecimal(confidence.toString()));
        }
        Object verdict = result.get("verdict");
        if (verdict != null) {
            details.put("verdict", verdict.toString());
        }
        List<String> keys = gradcamKeys(result, analysisId, source);
        if (!keys.isEmpty()) {
            details.put("gradcamKeys", keys);
        }
        Map<String, Object> metadata = cappedMetadata(result.get("metadata"));
        if (metadata != null && !metadata.isEmpty()) {
            details.put("metadata", metadata);
        }
        putFusionEvidence(result, details, analysisId, source);
        return details.isEmpty() ? null : details;
    }

    // Absent or JSON null means "not sent"; consumers must tolerate absence (docs/contracts/fusion-contract.md).
    private void putFusionEvidence(Map<String, Object> result, Map<String, Object> details,
            UUID analysisId, String source) {
        putValidated(result, "raw_logit", "rawLogit", details, analysisId, source,
                ResultDetailsExtractor::finiteNumber);
        putValidated(result, "reliability", "reliability", details, analysisId, source,
                value -> reliability(value, analysisId, source));
        putValidated(result, "benign_processing", "benignProcessing", details, analysisId, source,
                ResultDetailsExtractor::benignProcessing);
        putValidated(result, "av_sync", "avSync", details, analysisId, source,
                ResultDetailsExtractor::avSync);
        putValidated(result, "modality_verdict", "modalityVerdict", details, analysisId, source,
                value -> value instanceof String verdict && MODALITY_VERDICTS.contains(verdict) ? verdict : null);
    }

    private void putValidated(Map<String, Object> result, String field, String detailsKey,
            Map<String, Object> details, UUID analysisId, String source,
            Function<Object, @Nullable Object> validator) {
        Object value = result.get(field);
        if (value == null) {
            return;
        }
        Object accepted = validator.apply(value);
        if (accepted == null) {
            log.warn("Dropped invalid optional result field {} for {} ({})", field, analysisId, source);
        } else {
            details.put(detailsKey, accepted);
        }
    }

    // Whitelisted keys and types only; the key cap bounds work on a hostile payload.
    private @Nullable Map<String, Object> reliability(Object value, UUID analysisId, String source) {
        if (!(value instanceof Map<?, ?> raw) || raw.size() > MAX_RELIABILITY_KEYS) {
            return null;
        }
        Map<String, Object> accepted = new LinkedHashMap<>();
        int dropped = 0;
        for (Map.Entry<?, ?> entry : raw.entrySet()) {
            Object checked = null;
            if (entry.getKey() instanceof String key) {
                if (RELIABILITY_BOOLEAN_KEYS.contains(key)) {
                    checked = entry.getValue() instanceof Boolean flag ? flag : null;
                } else if (RELIABILITY_NUMBER_KEYS.contains(key)) {
                    checked = finiteNumber(entry.getValue());
                }
                if (checked != null) {
                    accepted.put(key, checked);
                }
            }
            if (checked == null) {
                dropped++;
            }
        }
        if (accepted.isEmpty()) {
            return null;
        }
        if (dropped > 0) {
            log.warn("Dropped {} invalid reliability key(s) for {} ({})", dropped, analysisId, source);
        }
        return accepted;
    }

    private static @Nullable Map<String, Object> benignProcessing(Object value) {
        if (!(value instanceof Map<?, ?> raw)) {
            return null;
        }
        Number score = unitScore(raw.get("score"));
        if (score == null || !(raw.get("detected") instanceof Boolean detected)) {
            return null;
        }
        Map<String, Object> accepted = new LinkedHashMap<>();
        accepted.put("score", score);
        accepted.put("detected", detected);
        return accepted;
    }

    private static @Nullable Map<String, Object> avSync(Object value) {
        if (!(value instanceof Map<?, ?> raw)) {
            return null;
        }
        Number score = unitScore(raw.get("score"));
        if (score == null) {
            return null;
        }
        Map<String, Object> accepted = new LinkedHashMap<>();
        accepted.put("score", score);
        Object offset = raw.get("residual_offset_ms");
        if (offset != null) {
            Number checked = finiteNumber(offset);
            if (checked == null) {
                return null;
            }
            accepted.put("residual_offset_ms", checked);
        }
        Object windows = raw.get("windows");
        if (windows != null) {
            Number checked = nonNegativeInteger(windows);
            if (checked == null) {
                return null;
            }
            accepted.put("windows", checked);
        }
        return accepted;
    }

    private static @Nullable Number nonNegativeInteger(@Nullable Object value) {
        Number number = finiteNumber(value);
        if (number == null) {
            return null;
        }
        if (number instanceof BigDecimal bd) {
            return bd.signum() >= 0 && bd.stripTrailingZeros().scale() <= 0 ? bd : null;
        }
        if (number instanceof BigInteger bi) {
            return bi.signum() >= 0 ? bi : null;
        }
        if (number instanceof Integer || number instanceof Long || number instanceof Short || number instanceof Byte) {
            return number.longValue() >= 0 ? number : null;
        }
        double d = number.doubleValue();
        return d >= 0 && d == Math.rint(d) ? number : null;
    }

    private static @Nullable Number unitScore(@Nullable Object value) {
        Number number = finiteNumber(value);
        if (number == null) {
            return null;
        }
        if (number instanceof BigDecimal bd) {
            return bd.compareTo(BigDecimal.ZERO) >= 0 && bd.compareTo(BigDecimal.ONE) <= 0 ? bd : null;
        }
        if (number instanceof BigInteger bi) {
            return bi.signum() >= 0 && bi.compareTo(BigInteger.ONE) <= 0 ? bi : null;
        }
        double d = number.doubleValue();
        return d >= 0 && d <= 1 ? number : null;
    }

    // JSON numbers only (no numeric strings); the original Number is kept so integers stay integers.
    private static @Nullable Number finiteNumber(@Nullable Object value) {
        return value instanceof Number number && Double.isFinite(number.doubleValue()) ? number : null;
    }

    // Contract field only (amqp-messages.md): bare object keys, no URI scheme, no bucket prefix.
    // Persisted keys authorize downloads and are enqueued for deletion with this analysis, so a
    // key outside {analysisId}/{source}/ must never be stored.
    private List<String> gradcamKeys(Map<String, Object> result, UUID analysisId, String source) {
        if (!(result.get("gradcam_keys") instanceof Collection<?> keys)) {
            return List.of();
        }
        Pattern own = Pattern.compile(Pattern.quote(analysisId + "/" + source + "/") + ARTIFACT_NAME);
        List<String> accepted = new ArrayList<>();
        int dropped = 0;
        for (Object key : keys) {
            if (key == null) continue;
            if (own.matcher(key.toString()).matches()) {
                accepted.add(key.toString());
            } else {
                dropped++;
            }
        }
        if (dropped > 0) {
            log.warn("Dropped {} gradcam key(s) outside {}/{}/ from the detector result", dropped, analysisId, source);
        }
        return accepted;
    }

    @SuppressWarnings("unchecked")
    private Map<String, Object> cappedMetadata(Object metadata) {
        if (!(metadata instanceof Map)) {
            return null;
        }
        Map<String, Object> copy = new LinkedHashMap<>((Map<String, Object>) metadata);
        if (copy.get("segment_predictions") instanceof List<?> segments && segments.size() > MAX_SEGMENTS) {
            int stride = (int) Math.ceil(segments.size() / (double) MAX_SEGMENTS);
            List<Object> sampled = new ArrayList<>((segments.size() + stride - 1) / stride);
            for (int i = 0; i < segments.size(); i += stride) {
                sampled.add(segments.get(i));
            }
            copy.put("segment_predictions", sampled);
            copy.put("segment_predictions_downsampled", true);
        }
        return copy;
    }
}
