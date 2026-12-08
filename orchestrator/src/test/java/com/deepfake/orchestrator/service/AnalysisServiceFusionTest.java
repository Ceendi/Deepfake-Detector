package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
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
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

import com.deepfake.orchestrator.cache.AnalysisCache;
import com.deepfake.orchestrator.entity.Analysis;
import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;
import com.deepfake.orchestrator.entity.AudioApplicability;
import com.deepfake.orchestrator.fusion.FusionBasis;
import com.deepfake.orchestrator.fusion.FusionProperties;
import com.deepfake.orchestrator.fusion.FusionService;
import com.deepfake.orchestrator.fusion.FusionStrategy;
import com.deepfake.orchestrator.fusion.Verdict;
import com.deepfake.orchestrator.metrics.AnalysisMetrics;
import com.deepfake.orchestrator.redis.OptionalRedisOperations;
import com.deepfake.orchestrator.repository.AnalysisRepository;
import com.deepfake.orchestrator.repository.AnalysisTaskOutboxRepository;
import com.deepfake.orchestrator.sse.AnalysisStreamRegistry;

/**
 * Four-state fusion decides FULL verdicts by default; {@code FUSION_STRATEGY=linear-v1} rolls back to the
 * legacy weighted average. Both scores are persisted in fusionDetails within the terminal CAS
 * (docs/contracts/fusion-contract.md).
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
    void rvFaIsFakeUnderFourStateDefault() {
        stubRvFaCompletion();

        service.handleResult(rvFaAudioResult());

        verify(repository).complete(eq(id), eq(AnalysisStatus.COMPLETED), eq("FAKE"),
                eq(new BigDecimal("0.9240")), fusionCaptor.capture(), any(), any());
        Map<String, Object> details = fusionCaptor.getValue();
        assertThat(details).containsEntry("appliedStrategy", "FOUR_STATE").containsEntry("basis", "AV");
        assertThat((BigDecimal) details.get("pFake")).isEqualByComparingTo("0.962");
        assertThat((BigDecimal) details.get("linearProb")).isEqualByComparingTo("0.414");
    }

    // Rollback is configuration only: FUSION_STRATEGY=linear-v1 restores 0.6 video + 0.4 audio.
    @Test
    void linearV1RollbackKeepsLegacyVerdictAndRecordsFourStateScore() {
        ReflectionTestUtils.setField(service, "fusion",
                new FusionService(FusionProperties.defaults().withStrategy(FusionStrategy.LINEAR_V1)));
        stubRvFaCompletion();

        service.handleResult(rvFaAudioResult());

        verify(repository).complete(eq(id), eq(AnalysisStatus.COMPLETED), eq("REAL"),
                eq(new BigDecimal("0.17200")), fusionCaptor.capture(), any(), any());
        Map<String, Object> details = fusionCaptor.getValue();
        assertThat(details).containsEntry("appliedStrategy", "LINEAR_V1").containsEntry("basis", "AV");
        assertThat((BigDecimal) details.get("pFake")).isEqualByComparingTo("0.962");
        assertThat((BigDecimal) details.get("linearProb")).isEqualByComparingTo("0.414");
    }

    // analysis_verdicts_total records the fused verdict and basis, and only after the transaction commits.
    @Test
    void verdictMetricCountsCommittedVerdictAfterCommit() {
        Analysis committed = rvFa().status(AnalysisStatus.COMPLETED).verdict("FAKE")
                .fusionDetails(Map.of("basis", "AV")).build();
        stubRvFaCompletion(committed);

        TransactionSynchronizationManager.initSynchronization();
        try {
            service.handleResult(rvFaAudioResult());
            verify(metrics, never()).verdict(any(), any());
            TransactionSynchronizationManager.getSynchronizations().forEach(TransactionSynchronization::afterCommit);
        } finally {
            TransactionSynchronizationManager.clearSynchronization();
        }

        verify(metrics).verdict(Verdict.FAKE, FusionBasis.AV);
    }

    @Test
    void verdictMetricIsSkippedWhenCompletionCasLoses() {
        when(repository.writeAudioProb(eq(id), any(), any(), any(), any())).thenReturn(1);
        when(repository.findById(id)).thenReturn(Optional.of(rvFa().build()));
        when(repository.complete(eq(id), eq(AnalysisStatus.COMPLETED), any(), any(), any(), any(), any()))
                .thenReturn(0);

        service.handleResult(rvFaAudioResult());

        verify(metrics, never()).verdict(any(), any());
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
        verify(metrics).verdict(Verdict.FAKE, FusionBasis.VIDEO_ONLY);
        assertThat(fusionCaptor.getValue()).containsEntry("basis", "VIDEO_ONLY");
        assertThat(((Map<?, ?>) fusionCaptor.getValue().get("conformal")).get("bucket"))
                .isEqualTo("VIDEO_ONLY_NORMAL");
    }

    private Analysis.AnalysisBuilder rvFa() {
        return Analysis.builder().id(id).userId("alice").type(AnalysisType.FULL)
                .status(AnalysisStatus.PROCESSING).videoProb(new BigDecimal("0.0500"))
                .audioProb(new BigDecimal("0.9600")).createdAt(java.time.Instant.now());
    }

    private void stubRvFaCompletion() {
        stubRvFaCompletion(rvFa().build());
    }

    // First read feeds fusion; the second is onTerminal's re-read of the committed row.
    private void stubRvFaCompletion(Analysis committed) {
        when(repository.writeAudioProb(eq(id), any(), any(), any(), any())).thenReturn(1);
        when(repository.findById(id)).thenReturn(Optional.of(rvFa().build()), Optional.of(committed));
        when(repository.complete(eq(id), eq(AnalysisStatus.COMPLETED), any(), any(), any(), any(), any()))
                .thenReturn(1);
    }

    private Map<String, Object> rvFaAudioResult() {
        return Map.of("analysis_id", id.toString(), "source", "audio", "status", "COMPLETED",
                "result", Map.of("prob_fake", "0.96"));
    }
}
