package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.math.BigDecimal;
import java.time.Duration;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
import org.mockito.Captor;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.Spy;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.data.redis.core.StringRedisTemplate;

import com.deepfake.orchestrator.cache.AnalysisCache;
import com.deepfake.orchestrator.entity.Analysis;
import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;
import com.deepfake.orchestrator.entity.AudioApplicability;
import com.deepfake.orchestrator.fusion.FusionProperties;
import com.deepfake.orchestrator.fusion.FusionService;
import com.deepfake.orchestrator.metrics.AnalysisMetrics;
import com.deepfake.orchestrator.redis.OptionalRedisOperations;
import com.deepfake.orchestrator.repository.AnalysisRepository;
import com.deepfake.orchestrator.repository.AnalysisTaskOutboxRepository;
import com.deepfake.orchestrator.sse.AnalysisStreamRegistry;

/**
 * Shadow mode: the terminal CAS keeps the legacy linear verdict while persisting both scores in
 * fusionDetails within the same statement (docs/contracts/fusion-contract.md).
 */
@ExtendWith(MockitoExtension.class)
class AnalysisServiceFusionTest {

    @Mock AnalysisRepository repository;
    @Mock AnalysisTaskOutboxRepository outbox;
    @Mock StringRedisTemplate redis;
    @Mock AnalysisCache cache;
    @Mock AnalysisStreamRegistry streams;
    @Mock BackpressureGuard backpressure;
    @Mock IdempotencyGuard idempotency;
    @Mock AnalysisMetrics metrics;
    @Mock ArtifactCleanupStore artifactCleanup;
    @Spy OptionalRedisOperations optionalRedis = new OptionalRedisOperations(Duration.ofSeconds(2));
    @Spy FusionService fusion = new FusionService(FusionProperties.defaults());
    @InjectMocks AnalysisService service;

    @Captor ArgumentCaptor<Map<String, Object>> fusionCaptor;

    private final UUID id = UUID.randomUUID();

    @Test
    void rvFaKeepsLinearVerdictAndRecordsFourStateScore() {
        Analysis a = Analysis.builder().id(id).userId("alice").type(AnalysisType.FULL)
                .status(AnalysisStatus.PROCESSING).videoProb(new BigDecimal("0.0500"))
                .audioProb(new BigDecimal("0.9600")).createdAt(java.time.Instant.now()).build();
        when(repository.writeAudioProb(eq(id), any(), any(), any(), any())).thenReturn(1);
        when(repository.findById(id)).thenReturn(Optional.of(a));
        when(repository.complete(eq(id), eq(AnalysisStatus.COMPLETED), any(), any(), any(), any(), any()))
                .thenReturn(1);

        service.handleResult(Map.of("analysis_id", id.toString(), "source", "audio", "status", "COMPLETED",
                "result", Map.of("prob_fake", "0.96")));

        verify(repository).complete(eq(id), eq(AnalysisStatus.COMPLETED), eq("REAL"),
                eq(new BigDecimal("0.17200")), fusionCaptor.capture(), any(), any());
        Map<String, Object> details = fusionCaptor.getValue();
        assertThat(details).containsEntry("appliedStrategy", "LINEAR_V1").containsEntry("basis", "AV");
        assertThat((BigDecimal) details.get("pFake")).isEqualByComparingTo("0.962");
        assertThat((BigDecimal) details.get("linearProb")).isEqualByComparingTo("0.414");
    }

    @Test
    void fullWithoutAudioIsMarginalizedToVideoOnly() {
        Analysis a = Analysis.builder().id(id).userId("alice").type(AnalysisType.FULL)
                .status(AnalysisStatus.PROCESSING).videoProb(new BigDecimal("0.8000"))
                .audioDetails(AudioApplicability.notApplicable("NO_SPEECH", "none"))
                .createdAt(java.time.Instant.now()).build();
        when(repository.writeVideoProb(eq(id), any(), any(), any(), any())).thenReturn(1);
        when(repository.findById(id)).thenReturn(Optional.of(a));
        when(repository.complete(eq(id), eq(AnalysisStatus.COMPLETED), any(), any(), any(), any(), any()))
                .thenReturn(1);

        service.handleResult(Map.of("analysis_id", id.toString(), "source", "video", "status", "COMPLETED",
                "result", Map.of("prob_fake", "0.8")));

        verify(repository).complete(eq(id), eq(AnalysisStatus.COMPLETED), eq("FAKE"),
                eq(new BigDecimal("0.6000")), fusionCaptor.capture(), any(), any());
        assertThat(fusionCaptor.getValue()).containsEntry("basis", "VIDEO_ONLY");
        assertThat(((Map<?, ?>) fusionCaptor.getValue().get("conformal")).get("bucket"))
                .isEqualTo("VIDEO_ONLY_NORMAL");
    }
}
