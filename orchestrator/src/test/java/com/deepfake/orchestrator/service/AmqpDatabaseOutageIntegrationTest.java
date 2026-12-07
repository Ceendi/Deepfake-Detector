package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.*;
import static org.awaitility.Awaitility.await;
import static org.mockito.Mockito.*;
import static org.mockito.ArgumentMatchers.*;
import java.time.Duration;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.amqp.core.*;
import org.springframework.boot.health.contributor.Status;
import org.springframework.transaction.UnexpectedRollbackException;
import org.springframework.transaction.support.TransactionTemplate;
import com.deepfake.orchestrator.config.RabbitConfig;
import com.deepfake.orchestrator.entity.*;

/** A stopped database must pause result and DLQ listeners instead of dead-lettering (own class: ~1 min). */
class AmqpDatabaseOutageIntegrationTest extends AmqpCommitFaultIntegrationSupport {
    @Test void stoppedPostgresKeepsResultsAndDeadLettersUntilDatabaseReturns() {
        UUID resultId = seed(AnalysisType.VIDEO), deadId = seed(AnalysisType.AUDIO);
        postgres.getDockerClient().stopContainerCmd(postgres.getContainerId()).withTimeout(1).exec();
        try {
            complete(resultId, "video");
            rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_AUDIO_DLQ, Map.of("analysis_id", deadId.toString()));
            await().atMost(Duration.ofSeconds(15)).untilAsserted(() ->
                    assertThat(recovery.health().getStatus()).isEqualTo(Status.DOWN));
            // Exceeds the old finite retry window, including connection acquisition timeouts.
            await().during(Duration.ofSeconds(42)).atMost(Duration.ofSeconds(48)).untilAsserted(() -> {
                assertThat(admin.getQueueInfo(RabbitConfig.Q_RESULTS_DLQ).getMessageCount()).isZero();
                assertThat(admin.getQueueInfo(RabbitConfig.Q_QUARANTINE).getMessageCount()).isZero();
            });
        } finally {
            postgres.getDockerClient().startContainerCmd(postgres.getContainerId()).exec();
            await().ignoreExceptions().atMost(Duration.ofSeconds(30)).until(() -> jdbc.queryForObject("SELECT 1", Integer.class) == 1);
        }
        await().atMost(Duration.ofSeconds(45)).untilAsserted(() -> {
            assertThat(status(resultId)).isEqualTo("COMPLETED");
            assertThat(status(deadId)).isEqualTo("FAILED");
            assertThat(recovery.health().getStatus()).isEqualTo(Status.UP);
        });
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 100)).isNull();
        verify(streams, timeout(2000).times(1)).sendResult(eq(resultId), any());
        verify(streams, timeout(2000).times(1)).sendResult(eq(deadId), any());
    }
}
