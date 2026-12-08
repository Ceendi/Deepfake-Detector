package com.deepfake.orchestrator.dto.response;

import static org.assertj.core.api.Assertions.assertThat;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.Map;
import java.util.UUID;

import org.junit.jupiter.api.Test;

import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;
import com.deepfake.orchestrator.fusion.FusionInput;
import com.deepfake.orchestrator.fusion.FusionProperties;
import com.deepfake.orchestrator.fusion.FusionResult;
import com.deepfake.orchestrator.fusion.FusionService;
import com.deepfake.orchestrator.fusion.SourceScore;

import tools.jackson.databind.json.JsonMapper;

/** fusionDetails survives the Jackson 3 round trip used by the REST layer and the Redis cache. */
class FusionDetailsSerializationTest {

    private final JsonMapper json = JsonMapper.builder().build();

    @Test
    void roundTripKeepsFourDecimalsAndNestedShape() {
        FusionResult fused = new FusionService(FusionProperties.defaults()).fuse(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.0500"), null), SourceScore.of(new BigDecimal("0.9600"), null)));
        AnalysisResponse response = response(fused.details());

        String body = json.writeValueAsString(response);
        AnalysisResponse back = json.readValue(body, AnalysisResponse.class);

        assertThat(body).contains("\"fusionDetails\":{\"version\":\"fusion-4state-v1\"");
        Map<String, Object> details = back.fusionDetails();
        assertThat(details).containsEntry("appliedStrategy", "FOUR_STATE").containsEntry("basis", "AV");
        assertThat(new BigDecimal(details.get("pFake").toString())).isEqualByComparingTo("0.9620");
        assertThat(new BigDecimal(details.get("linearProb").toString())).isEqualByComparingTo("0.41400");
        Map<?, ?> states = (Map<?, ?>) details.get("states");
        assertThat(new BigDecimal(states.get("pRvFa").toString())).isEqualByComparingTo("0.9120");
        assertThat(states.get("pRv")).isNull();
        Map<?, ?> inputs = (Map<?, ?>) details.get("inputs");
        assertThat(new BigDecimal(inputs.get("videoLogit").toString())).isEqualByComparingTo("-2.9444");
        Map<?, ?> conformal = (Map<?, ?>) details.get("conformal");
        assertThat(conformal.containsKey("predictionSet")).isTrue();
        assertThat(conformal.get("predictionSet")).isNull();
        assertThat(json.writeValueAsString(back)).isEqualTo(json.writeValueAsString(json.readValue(body, AnalysisResponse.class)));
    }

    @Test
    void legacyPayloadWithoutFusionDetailsDeserializesToNull() {
        String legacy = json.writeValueAsString(response(null)).replace(",\"fusionDetails\":null", "");
        assertThat(legacy).doesNotContain("fusionDetails");

        AnalysisResponse back = json.readValue(legacy, AnalysisResponse.class);

        assertThat(back.fusionDetails()).isNull();
        assertThat(back.verdict()).isEqualTo("REAL");
    }

    private static AnalysisResponse response(Map<String, Object> fusionDetails) {
        Instant now = Instant.parse("2026-12-08T10:00:00Z");
        return new AnalysisResponse(UUID.fromString("550e8400-e29b-41d4-a716-446655440000"), "alice", "file-1",
                "key-1", AnalysisType.FULL, AnalysisStatus.COMPLETED, "REAL", new BigDecimal("0.1720"),
                new BigDecimal("0.0500"), new BigDecimal("0.9600"), null, fusionDetails, null, now, now);
    }
}
