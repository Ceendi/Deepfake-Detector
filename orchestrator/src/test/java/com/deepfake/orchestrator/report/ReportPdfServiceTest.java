package com.deepfake.orchestrator.report;

import static org.assertj.core.api.Assertions.assertThat;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.Arrays;
import java.util.UUID;
import java.util.Map;

import org.openpdf.text.pdf.PdfReader;
import org.openpdf.text.pdf.parser.PdfTextExtractor;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import com.deepfake.orchestrator.dto.response.AnalysisResponse;
import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;

/** render() produces a valid (%PDF-prefixed) non-empty document, including when a prob is null. */
class ReportPdfServiceTest {

    private final ReportPdfService service = new ReportPdfService();

    @Test
    void rendersValidPdfForCompletedAnalysis() {
        byte[] pdf = service.render(completed(new BigDecimal("0.87"), new BigDecimal("0.41")));

        assertThat(pdf).isNotEmpty();
        assertThat(new String(pdf, 0, 5)).startsWith("%PDF-");
    }

    @Test
    void rendersWhenASourceProbIsNull() {
        byte[] pdf = service.render(completed(new BigDecimal("0.87"), null)); // VIDEO-only: no audio prob

        assertThat(pdf).isNotEmpty();
        assertThat(new String(pdf, 0, 5)).startsWith("%PDF-");
    }

    @ParameterizedTest
    @ValueSource(strings = {"NO_SPEECH", "NO_AUDIO_TRACK"})
    void renderedReportExplainsVideoOnlyBasisWithoutAudioScore(String reason) throws Exception {
        Instant now = Instant.parse("2026-10-11T10:00:00Z");
        AnalysisResponse analysis = new AnalysisResponse(UUID.randomUUID(), "alice", "f", "k",
                AnalysisType.FULL, AnalysisStatus.COMPLETED, "FAKE", new BigDecimal("0.6"),
                new BigDecimal("0.8"), null, Map.of("audio", Map.of("status", "NOT_APPLICABLE",
                    "reason", reason, "message", "No model evidence")), null, null, now, now);
        try (PdfReader reader = new PdfReader(service.render(analysis))) {
            String text = new PdfTextExtractor(reader).getTextFromPage(1).replaceAll("\\s+", " ");
            assertThat(text).contains("Not applicable (" + reason + ")", "Video only (no audio score)",
                    "confidence uses video only", "Audio probability—");
            assertThat(text).contains("0.8", "0.6");
        }
    }

    @Test
    void ordinaryFullReportHasNoNoSpeechExplanation() throws Exception {
        try (PdfReader reader = new PdfReader(service.render(completed(new BigDecimal("0.87"), new BigDecimal("0.41"))))) {
            assertThat(new PdfTextExtractor(reader).getTextFromPage(1))
                    .doesNotContain("Not applicable", "Video only");
        }
    }

    @Test
    void fusionRowsShowStrategyBasisAndJointStates() throws Exception {
        String text = text(withFusion("REAL", fusion("LINEAR_V1", "AV", Map.of(
                "pRvRa", 0.038, "pFvRa", 0.002, "pRvFa", 0.912, "pFvFa", 0.048), true)));

        assertThat(text).contains(compact("Fusion method LINEAR_V1 / fusion-4state-v1", "Fusion basis Audio + video",
                "Fused fake probability 0.962", "Linear (legacy) score 0.414",
                "Real video / Real audio 0.038", "Fake video / Real audio 0.002",
                "Real video / Fake audio 0.912", "Fake video / Fake audio 0.048"));
        assertThat(text).doesNotContain(compact("Inconclusive", "Not detected"));
    }

    @Test
    void uncertainVerdictAddsManualReviewNotice() throws Exception {
        String text = text(withFusion("UNCERTAIN", fusion("FOUR_STATE", "AV", Map.of(), true)));

        assertThat(text).contains(compact("Verdict UNCERTAIN", "Inconclusive", "manual review recommended",
                "FOUR_STATE / fusion-4state-v1"));
    }

    @Test
    void missingFaceAddsSceneLevelNoticeAndSingleSourceStates() throws Exception {
        Map<String, Object> states = new java.util.HashMap<>();
        states.put("pRvRa", null);
        states.put("pRv", 0.7);
        states.put("pFv", 0.3);
        String text = text(withFusion("REAL", fusion("LINEAR_V1", "VIDEO_ONLY", states, false)));

        assertThat(text).contains(compact("Fusion basis Video only", "Real video 0.7", "Fake video 0.3",
                "Face Not detected; scene-level analysis only"));
        assertThat(text).doesNotContain(compact("Real video / Real audio"));
    }

    @Test
    void unexpectedFusionValuesAreNeverRenderedAsText() throws Exception {
        Map<String, Object> hostile = new java.util.HashMap<>();
        hostile.put("appliedStrategy", "<script>");
        hostile.put("version", "Robert'); DROP TABLE");
        hostile.put("basis", "MARS");
        hostile.put("pFake", "0.9 injected");
        hostile.put("linearProb", null);
        hostile.put("states", "nope");
        String text = text(withFusion("FAKE", hostile));

        assertThat(text).doesNotContain(compact("<script>", "DROP TABLE", "MARS", "injected"));
        assertThat(text).contains(compact("Fused fake probability—", "Linear (legacy) score—"));
    }

    @Test
    void legacyReportWithoutFusionDetailsHasNoFusionRows() throws Exception {
        String text = text(completed(new BigDecimal("0.87"), new BigDecimal("0.41")));

        assertThat(text).doesNotContain(compact("Fusion", "Inconclusive", "scene-level"));
    }

    private String text(AnalysisResponse analysis) throws Exception {
        try (PdfReader reader = new PdfReader(service.render(analysis))) {
            // Cell text is extracted with inconsistent spacing; compare without whitespace.
            return new PdfTextExtractor(reader).getTextFromPage(1).replaceAll("\\s+", "");
        }
    }

    private static String[] compact(String... expected) {
        return Arrays.stream(expected).map(e -> e.replace(" ", "")).toArray(String[]::new);
    }

    private static Map<String, Object> fusion(String strategy, String basis, Map<String, Object> states,
            boolean faceFound) {
        Map<String, Object> reliability = new java.util.HashMap<>();
        reliability.put("faceFound", faceFound);
        Map<String, Object> fusion = new java.util.HashMap<>();
        fusion.put("version", "fusion-4state-v1");
        fusion.put("appliedStrategy", strategy);
        fusion.put("basis", basis);
        fusion.put("pFake", 0.962);
        fusion.put("linearProb", 0.414);
        fusion.put("states", states);
        fusion.put("reliability", reliability);
        return fusion;
    }

    private static AnalysisResponse withFusion(String verdict, Map<String, Object> fusion) {
        Instant now = Instant.parse("2026-12-08T10:00:00Z");
        return new AnalysisResponse(UUID.randomUUID(), "alice", "file-1", "key-1",
                AnalysisType.FULL, AnalysisStatus.COMPLETED, verdict, new BigDecimal("0.1720"),
                new BigDecimal("0.05"), new BigDecimal("0.96"), null, fusion, null, now, now);
    }

    private AnalysisResponse completed(BigDecimal videoProb, BigDecimal audioProb) {
        Instant now = Instant.parse("2026-06-09T10:00:00Z");
        return new AnalysisResponse(UUID.randomUUID(), "alice", "file-1", "key-1",
                AnalysisType.FULL, AnalysisStatus.COMPLETED, "FAKE", new BigDecimal("0.74"),
                videoProb, audioProb, null, null, null, now, now);
    }
}
