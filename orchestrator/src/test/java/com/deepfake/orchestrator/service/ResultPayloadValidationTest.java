package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;

import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.stream.Stream;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
import org.mockito.ArgumentCaptor;
import org.mockito.InjectMocks;
import org.mockito.Spy;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.amqp.core.Message;
import org.springframework.amqp.core.MessageProperties;
import org.springframework.amqp.support.converter.JacksonJsonMessageConverter;

import com.deepfake.orchestrator.fusion.FusionProperties;
import com.deepfake.orchestrator.fusion.FusionService;
import com.deepfake.orchestrator.repository.AnalysisRepository;

@ExtendWith(MockitoExtension.class)
class ResultPayloadValidationTest {
    @Mock AnalysisRepository repository;
    @Mock IdempotencyGuard idempotency;
    @Spy FusionService fusion = new FusionService(FusionProperties.defaults());
    @InjectMocks AnalysisService service;

    static Stream<Object> invalidIds() { return Stream.of(null, "invalid", 42, "1-1-1-1-1"); }

    @ParameterizedTest
    @MethodSource("invalidIds")
    void rejectsMalformedAnalysisIdBeforeDedupOrDatabase(Object id) {
        var payload = new HashMap<String, Object>();
        payload.put("analysis_id", id);
        payload.put("source", "video");
        payload.put("status", "COMPLETED");
        payload.put("result", Map.of("prob_fake", 0.8));
        assertThatThrownBy(() -> service.handleResult(payload)).isInstanceOf(IllegalArgumentException.class);
        verifyNoInteractions(idempotency, repository);
    }

    static Stream<Map<String, Object>> invalidResults() {
        var base = Map.<String, Object>of("analysis_id", UUID.randomUUID().toString(),
                "source", "video", "status", "COMPLETED");
        return Stream.of(null, "wrong-shape", Map.of(), Map.of("prob_fake", "NaN"),
                Map.of("prob_fake", "wrong"), Map.of("prob_fake", 1.1), Map.of("prob_fake", -0.1))
                .map(result -> { var payload = new HashMap<>(base); payload.put("result", result); return payload; });
    }

    @ParameterizedTest
    @MethodSource("invalidResults")
    void rejectsMalformedCompletedPayloadBeforeDedupOrDatabase(Map<String, Object> payload) {
        assertThatThrownBy(() -> service.handleResult(payload)).isInstanceOf(IllegalArgumentException.class);
        verifyNoInteractions(idempotency, repository);
    }

    private static Map<String, Object> completed(UUID id, Map<String, Object> result) {
        var payload = new HashMap<String, Object>();
        payload.put("analysis_id", id.toString());
        payload.put("correlation_id", "corr");
        payload.put("source", "video");
        payload.put("status", "COMPLETED");
        payload.put("result", result);
        payload.put("error", null);
        return payload;
    }

    @SuppressWarnings("unchecked")
    private Map<String, Object> persistedVideoDetails(UUID id) {
        ArgumentCaptor<Map<String, Object>> details = ArgumentCaptor.forClass(Map.class);
        verify(repository).writeVideoProb(eq(id), eq(new BigDecimal("0.87")), details.capture(), any(), any());
        return details.getValue();
    }

    @Test
    void legacyPayloadWithoutFusionFieldsIsAccepted() {
        UUID id = UUID.randomUUID();
        var payload = completed(id, Map.of("prob_fake", 0.87, "verdict", "FAKE", "confidence", 0.74,
                "model_version", "v1", "gradcam_keys", List.of(), "metadata", Map.of()));

        assertThatCode(() -> service.handleResult(payload)).doesNotThrowAnyException();

        assertThat(persistedVideoDetails(id)).containsOnlyKeys("modelVersion", "confidence", "verdict");
    }

    @Test
    void invalidOptionalFusionFieldsNeverRejectTheResult() {
        UUID id = UUID.randomUUID();
        var result = new HashMap<String, Object>();
        result.put("prob_fake", 0.87);
        result.put("verdict", "FAKE");
        result.put("raw_logit", Double.NaN);
        result.put("reliability", Map.of("unknown_key", 1));
        result.put("benign_processing", Map.of("score", 1.5, "detected", false));
        result.put("av_sync", Map.of("score", Double.POSITIVE_INFINITY));
        result.put("modality_verdict", "MAYBE");
        var payload = completed(id, result);

        // Not InvalidResultException: the optional fields are dropped instead of dead-lettering a valid score.
        assertThatCode(() -> service.handleResult(payload)).doesNotThrowAnyException();

        assertThat(persistedVideoDetails(id)).containsOnlyKeys("verdict");
    }

    @Test
    void validOptionalFusionFieldsArePersistedWithTheSourceDetails() {
        UUID id = UUID.randomUUID();
        var payload = completed(id, Map.of("prob_fake", 0.87, "raw_logit", 2.31,
                "reliability", Map.of("face_found", true), "modality_verdict", "FAKE"));

        assertThatCode(() -> service.handleResult(payload)).doesNotThrowAnyException();

        assertThat(persistedVideoDetails(id))
                .containsEntry("rawLogit", 2.31)
                .containsEntry("reliability", Map.of("face_found", true))
                .containsEntry("modalityVerdict", "FAKE");
    }

    @Test
    @SuppressWarnings("unchecked")
    void overflowingRawLogitThroughAmqpConverterIsDroppedWithoutRejectingResult() {
        UUID id = UUID.randomUUID();
        String json = """
                {"analysis_id":"%s","source":"video","status":"COMPLETED",
                 "result":{"prob_fake":0.87,"verdict":"FAKE","raw_logit":1e400}}
                """.formatted(id);
        MessageProperties props = new MessageProperties();
        props.setContentType(MessageProperties.CONTENT_TYPE_JSON);
        Message message = new Message(json.getBytes(StandardCharsets.UTF_8), props);
        Map<String, Object> payload = (Map<String, Object>) new JacksonJsonMessageConverter().fromMessage(message);

        assertThatCode(() -> service.handleResult(payload)).doesNotThrowAnyException();

        assertThat(persistedVideoDetails(id)).containsOnlyKeys("verdict");
    }
}
