package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.assertThat;

import java.math.BigDecimal;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.stream.Stream;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.slf4j.LoggerFactory;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;

/**
 * Result payload → persisted details JSON: camelCase top level, contract-only gradcam_keys,
 * and the segment cap that keeps a long recording's JSONB bounded.
 */
class ResultDetailsExtractorTest {

    private final ResultDetailsExtractor extractor = new ResultDetailsExtractor();
    private final UUID id = UUID.randomUUID();
    private final Logger logger = (Logger) LoggerFactory.getLogger(ResultDetailsExtractor.class);
    private final ListAppender<ILoggingEvent> logs = new ListAppender<>();

    @BeforeEach
    void captureLogs() {
        logs.start();
        logger.addAppender(logs);
    }

    @AfterEach
    void releaseLogs() {
        logger.detachAppender(logs);
    }

    @Test
    void mapsModelVersionConfidenceVerdictGradcamKeysAndMetadata() {
        Map<String, Object> details = extractor.extract(Map.of(
                "prob_fake", 0.87,
                "verdict", "FAKE",
                "confidence", 0.74,
                "model_version", "v1.2.0-accurate",
                "gradcam_keys", List.of(id + "/audio/gradcam.png"),
                "metadata", Map.of("duration_seconds", 12.5)), id, "audio");

        assertThat(details)
                .containsEntry("modelVersion", "v1.2.0-accurate")
                .containsEntry("confidence", new BigDecimal("0.74"))
                .containsEntry("verdict", "FAKE")
                .containsEntry("gradcamKeys", List.of(id + "/audio/gradcam.png"))
                .containsEntry("metadata", Map.of("duration_seconds", 12.5));
    }

    @Test
    void confidenceIsPersistedAsBigDecimalAndVerdictAsString() {
        Map<String, Object> details = extractor.extract(Map.of(
                "confidence", 0.82,
                "verdict", "REAL"), id, "audio");

        assertThat(details.get("confidence")).isInstanceOf(BigDecimal.class);
        assertThat(details.get("confidence")).isEqualTo(new BigDecimal("0.82"));
        assertThat(details.get("verdict")).isEqualTo("REAL");
    }

    @Test
    void probOnlyResultYieldsNull() {
        assertThat(extractor.extract(Map.of("prob_fake", 0.5), id, "audio")).isNull();
        assertThat(extractor.extract(Map.of("prob_fake", 0.5, "gradcam_keys", List.of(),
                "metadata", Map.of()), id, "audio")).isNull();
    }

    @Test
    void nonContractGradcamFieldsAreIgnored() {
        // gradcam_keys is the only contract field — stray variants must not leak into details.
        Map<String, Object> details = extractor.extract(Map.of(
                "model_version", "v1",
                "gradcam_url", "minio://analysis-artifacts/abc/gradcam.png",
                "gradcam_urls", List.of("abc/frame1.png")), id, "audio");

        assertThat(details).doesNotContainKey("gradcamKeys");
    }

    @Test
    void gradcamKeysOutsideThisAnalysisAndSourceAreDropped() {
        String own = id + "/audio/gradcam_" + "a".repeat(32) + ".png";
        String legacy = id + "/audio/frame1.png";
        Map<String, Object> details = extractor.extract(Map.of("gradcam_keys", List.of(
                own, legacy,
                UUID.randomUUID() + "/audio/gradcam.png",       // another analysis
                id + "/video/gradcam.png",                      // another source
                id + "/audio/nested/gradcam.png",               // nested path
                id + "/audio/../x/gradcam.png",                 // traversal
                id + "/audio/gradcam.jpg",                      // not a PNG
                "analysis-artifacts/" + id + "/audio/gradcam.png", // bucket prefix
                id.toString().toUpperCase() + "/audio/gradcam.png")), id, "audio");

        assertThat(details).containsEntry("gradcamKeys", List.of(own, legacy));
    }

    @Test
    void onlyForeignGradcamKeysLeaveNoKeysField() {
        assertThat(extractor.extract(Map.of("gradcam_keys",
                List.of(UUID.randomUUID() + "/video/gradcam.png")), id, "video")).isNull();
    }

    @Test
    void longSegmentListIsDownsampledToCap() {
        List<Map<String, Object>> segments = new ArrayList<>();
        for (int i = 0; i < 7200; i++) {
            segments.add(Map.of("start_time", i * 0.5, "prob_fake", 0.1));
        }
        Map<String, Object> metadata = new HashMap<>();
        metadata.put("segment_predictions", segments);
        metadata.put("insights", List.of("ok"));

        @SuppressWarnings("unchecked")
        Map<String, Object> out = (Map<String, Object>)
                extractor.extract(Map.of("metadata", metadata), id, "audio").get("metadata");

        assertThat((List<?>) out.get("segment_predictions"))
                .hasSizeLessThanOrEqualTo(ResultDetailsExtractor.MAX_SEGMENTS)
                .first().isEqualTo(segments.getFirst()); // uniform stride keeps the timeline start
        assertThat(out).containsEntry("segment_predictions_downsampled", true)
                .containsEntry("insights", List.of("ok"));
    }

    @Test
    void shortSegmentListIsLeftUntouched() {
        Map<String, Object> metadata = Map.of(
                "segment_predictions", List.of(Map.of("prob_fake", 0.9)));

        @SuppressWarnings("unchecked")
        Map<String, Object> out = (Map<String, Object>)
                extractor.extract(Map.of("metadata", metadata), id, "audio").get("metadata");

        assertThat(out).isEqualTo(metadata).doesNotContainKey("segment_predictions_downsampled");
    }

    // Fusion evidence fields (docs/contracts/fusion-contract.md): optional, validated, never fatal.

    @Test
    void resultWithoutFusionFieldsKeepsLegacyDetailsShape() {
        Map<String, Object> details = extractor.extract(Map.of(
                "prob_fake", 0.87, "verdict", "FAKE", "confidence", 0.74, "model_version", "v1"), id, "video");

        assertThat(details).containsOnlyKeys("modelVersion", "confidence", "verdict");
        assertThat(logs.list).isEmpty();
    }

    @Test
    void validFusionFieldsMapToCamelCase() {
        Map<String, Object> reliability = new LinkedHashMap<>();
        reliability.put("face_found", true);
        reliability.put("face_size_px", 182);
        reliability.put("laplacian_blur", 143.2);
        reliability.put("est_bitrate_crf", 23);
        reliability.put("face_track_count", 1);
        reliability.put("clip_duration_s", 29.9);
        reliability.put("stall_ood_dist", 0.41);
        reliability.put("speech_ratio", 0.8);
        reliability.put("snr_db", -3.5);
        reliability.put("eff_bandwidth_hz", 7600);

        Map<String, Object> details = extractor.extract(Map.of(
                "prob_fake", 0.87,
                "raw_logit", 2.31,
                "reliability", reliability,
                "benign_processing", Map.of("score", 0.12, "detected", false),
                "av_sync", Map.of("score", 0.08, "residual_offset_ms", 40, "windows", 6),
                "modality_verdict", "REAL"), id, "video");

        assertThat(details)
                .containsEntry("rawLogit", 2.31)
                .containsEntry("reliability", reliability)
                .containsEntry("benignProcessing", Map.of("score", 0.12, "detected", false))
                .containsEntry("avSync", Map.of("score", 0.08, "residual_offset_ms", 40, "windows", 6))
                .containsEntry("modalityVerdict", "REAL")
                .doesNotContainKeys("raw_logit", "benign_processing", "av_sync", "modality_verdict");
        assertThat(logs.list).isEmpty();
    }

    @Test
    void scoreBoundsAndOptionalAvSyncSubfieldsAreAccepted() {
        Map<String, Object> details = extractor.extract(Map.of(
                "raw_logit", -50,
                "benign_processing", Map.of("score", 1, "detected", true),
                "av_sync", Map.of("score", 0.0),
                "modality_verdict", "UNCERTAIN"), id, "audio");

        assertThat(details)
                .containsEntry("rawLogit", -50)
                .containsEntry("benignProcessing", Map.of("score", 1, "detected", true))
                .containsEntry("avSync", Map.of("score", 0.0))
                .containsEntry("modalityVerdict", "UNCERTAIN");
    }

    @Test
    void explicitNullFusionFieldsAreTreatedAsAbsent() {
        Map<String, Object> result = new HashMap<>();
        result.put("verdict", "REAL");
        result.put("raw_logit", null);
        result.put("reliability", null);
        result.put("benign_processing", null);
        result.put("av_sync", null);
        result.put("modality_verdict", null);

        assertThat(extractor.extract(result, id, "video")).containsOnlyKeys("verdict");
        assertThat(logs.list).isEmpty();
    }

    @Test
    void fusionFieldsAloneYieldDetails() {
        assertThat(extractor.extract(Map.of("prob_fake", 0.5, "raw_logit", 0.0), id, "audio"))
                .containsOnlyKeys("rawLogit");
    }

    static Stream<Arguments> invalidFusionFields() {
        Map<String, Object> tooMany = new LinkedHashMap<>();
        tooMany.put("face_found", true);
        for (int i = 0; i < 16; i++) {
            tooMany.put("extra_" + i, i);
        }
        return Stream.of(
                Arguments.of("raw_logit", "abc"),
                Arguments.of("raw_logit", "2.31"),
                Arguments.of("raw_logit", true),
                Arguments.of("raw_logit", Double.NaN),
                Arguments.of("raw_logit", Double.POSITIVE_INFINITY),
                Arguments.of("raw_logit", Double.NEGATIVE_INFINITY),
                Arguments.of("raw_logit", List.of(1.0)),
                Arguments.of("reliability", "face_found"),
                Arguments.of("reliability", List.of(Map.of("face_found", true))),
                Arguments.of("reliability", tooMany),
                Arguments.of("reliability", Map.of("unknown_key", 1.0)),
                Arguments.of("reliability", Map.of("face_found", "yes")),
                Arguments.of("reliability", Map.of("face_size_px", Double.NaN)),
                Arguments.of("reliability", Map.of("snr_db", false)),
                Arguments.of("benign_processing", 0.12),
                Arguments.of("benign_processing", Map.of("score", 1.5, "detected", false)),
                Arguments.of("benign_processing", Map.of("score", new BigDecimal("1.00000000000000001"), "detected", false)),
                Arguments.of("benign_processing", Map.of("score", -0.01, "detected", false)),
                Arguments.of("benign_processing", Map.of("score", Double.NaN, "detected", false)),
                Arguments.of("benign_processing", Map.of("score", "0.1", "detected", false)),
                Arguments.of("benign_processing", Map.of("score", 0.1, "detected", "false")),
                Arguments.of("benign_processing", Map.of("score", 0.1)),
                Arguments.of("benign_processing", Map.of("detected", true)),
                Arguments.of("av_sync", "0.08"),
                Arguments.of("av_sync", Map.of("residual_offset_ms", 40)),
                Arguments.of("av_sync", Map.of("score", 1.01)),
                Arguments.of("av_sync", Map.of("score", new BigDecimal("1.00000000000000001"))),
                Arguments.of("av_sync", Map.of("score", Double.POSITIVE_INFINITY)),
                Arguments.of("av_sync", Map.of("score", 0.1, "residual_offset_ms", Double.NaN)),
                Arguments.of("av_sync", Map.of("score", 0.1, "residual_offset_ms", "40")),
                Arguments.of("av_sync", Map.of("score", 0.1, "windows", -1)),
                Arguments.of("av_sync", Map.of("score", 0.1, "windows", 2.5)),
                Arguments.of("av_sync", Map.of("score", 0.1, "windows", new BigDecimal("2.00000000000000001"))),
                Arguments.of("modality_verdict", "MAYBE"),
                Arguments.of("modality_verdict", "fake"),
                Arguments.of("modality_verdict", 1));
    }

    @ParameterizedTest(name = "{0} = {1}")
    @MethodSource("invalidFusionFields")
    void invalidFusionFieldIsDroppedWithWarnAndRestIsKept(String field, Object value) {
        Map<String, Object> result = new HashMap<>();
        result.put("prob_fake", 0.87);
        result.put("verdict", "FAKE");
        result.put("confidence", 0.74);
        result.put("model_version", "v1");
        result.put(field, value);

        Map<String, Object> details = extractor.extract(result, id, "video");

        assertThat(details).containsOnlyKeys("modelVersion", "confidence", "verdict");
        assertThat(logs.list).singleElement().satisfies(event -> {
            assertThat(event.getLevel()).isEqualTo(Level.WARN);
            assertThat(event.getFormattedMessage()).contains(field).contains(id.toString());
        });
    }

    @Test
    void unknownOrMistypedReliabilityKeysAreDroppedIndividually() {
        Map<String, Object> reliability = new LinkedHashMap<>();
        reliability.put("face_found", true);
        reliability.put("face_size_px", 182);
        reliability.put("unknown_key", 1.0);
        reliability.put("snr_db", "loud");
        reliability.put("clip_duration_s", Double.NEGATIVE_INFINITY);
        reliability.put("speech_ratio", null);

        Map<String, Object> details = extractor.extract(Map.of("reliability", reliability), id, "video");

        assertThat(details).containsEntry("reliability", Map.of("face_found", true, "face_size_px", 182));
        assertThat(logs.list).singleElement().satisfies(event -> {
            assertThat(event.getLevel()).isEqualTo(Level.WARN);
            assertThat(event.getFormattedMessage()).contains("reliability");
        });
    }

    @Test
    void unknownSubkeysOfStructuredFieldsAreNotPersisted() {
        Map<String, Object> details = extractor.extract(Map.of(
                "benign_processing", Map.of("score", 0.2, "detected", false, "note", "x"),
                "av_sync", Map.of("score", 0.3, "lag", 1)), id, "audio");

        assertThat(details)
                .containsEntry("benignProcessing", Map.of("score", 0.2, "detected", false))
                .containsEntry("avSync", Map.of("score", 0.3));
    }
}
