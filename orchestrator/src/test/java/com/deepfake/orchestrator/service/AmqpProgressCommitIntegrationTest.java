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

/** Deferred PostgreSQL commit faults through real AUTO Rabbit listeners and the production retry factories. */
class AmqpProgressCommitIntegrationTest extends AmqpCommitFaultIntegrationSupport {
    @Test void sessionKilledMidStatementPausesInsteadOfDeadLettering() {
        UUID id = seed(AnalysisType.VIDEO);
        // The first four result writes lose their session as on a PostgreSQL shutdown (57P01), which
        // also makes the rollback fail; finite in-process retries would dead-letter the valid result.
        jdbc.execute("CREATE SEQUENCE amqp_failure_attempts");
        jdbc.execute("CREATE FUNCTION amqp_commit_fault() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                + "IF NEW.video_prob IS NOT NULL AND nextval('amqp_failure_attempts') <= 4 THEN "
                + "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(5); END IF; RETURN NEW; END; $$");
        jdbc.execute("CREATE TRIGGER amqp_commit_fault BEFORE UPDATE ON analysis FOR EACH ROW "
                + "EXECUTE FUNCTION amqp_commit_fault()");
        complete(id, "video");
        await().atMost(Duration.ofSeconds(45)).untilAsserted(() -> assertThat(status(id)).isEqualTo("COMPLETED"));
        assertThat(rabbit.receive(RabbitConfig.Q_RESULTS_DLQ, 100)).isNull();
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 100)).isNull();
    }

    @Test void missingResultBypassesRetryFailsSourceAndParksCopy() {
        UUID id = seed(AnalysisType.VIDEO);
        rabbit.convertAndSend(RabbitConfig.EXCHANGE, RabbitConfig.Q_RESULTS,
                Map.of("analysis_id", id.toString(), "source", "video", "status", "COMPLETED"));
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 5000)).isNotNull();
        assertThat(status(id)).isEqualTo("FAILED");
        verify(results, times(1)).onResult(any());
        assertThat(deadAttempts).hasValue(1);
    }

    @Test void progressCommitFailureDropsOnlyAdvisoryEventAndLaterRealResultCompletes() {
        UUID id = seed(AnalysisType.VIDEO);
        installFault("IF NEW.status = 'PROCESSING' THEN RAISE EXCEPTION 'deferred progress commit fault'; END IF;");
        rabbit.convertAndSend(RabbitConfig.EXCHANGE, RabbitConfig.Q_PROGRESS, progress(id));
        await().atMost(Duration.ofSeconds(5)).untilAsserted(() -> assertThat(progressAttempts).hasValue(3));
        await().during(Duration.ofMillis(300)).atMost(Duration.ofSeconds(2)).untilAsserted(() -> assertThat(progressAttempts).hasValue(3));
        assertThat(status(id)).isEqualTo("PENDING");
        verifyNoInteractions(cache, streams);
        assertThat(redis.opsForValue().get("progress:" + id)).isNull();
        assertThat(rabbit.receive(RabbitConfig.Q_RESULTS_DLQ, 100)).isNull();
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 100)).isNull();
        dropFault(); complete(id, "video");
        await().atMost(Duration.ofSeconds(5)).untilAsserted(() -> assertThat(status(id)).isEqualTo("COMPLETED"));
        verify(streams, timeout(2000)).sendResult(eq(id), any());
        verify(streams, never()).sendProgress(eq(id), any());
    }

    @Test void rollbackOnlyTransactionDoesNotPublishProgress() {
        UUID id = seed(AnalysisType.VIDEO);
        var outer = new TransactionTemplate(transactions);
        assertThatThrownBy(() -> outer.executeWithoutResult(status -> {
            service.handleProgress(progress(id));
            new TransactionTemplate(transactions).executeWithoutResult(inner -> inner.setRollbackOnly());
        })).isInstanceOf(UnexpectedRollbackException.class);
        assertThat(status(id)).isEqualTo("PENDING");
        verifyNoInteractions(cache, streams);
        assertThat(redis.opsForValue().get("progress:" + id)).isNull();
    }

    @Test void successfulProgressPublishesOnlyAfterCommittedProcessingStatus() {
        UUID id = seed(AnalysisType.VIDEO);
        doAnswer(invocation -> { assertThat(status(id)).isEqualTo("PROCESSING"); return null; })
                .when(streams).sendProgress(eq(id), any());
        rabbit.convertAndSend(RabbitConfig.EXCHANGE, RabbitConfig.Q_PROGRESS, progress(id));
        verify(streams, timeout(5000)).sendProgress(eq(id), any());
        assertThat(redis.opsForValue().get("progress:" + id)).isNull();
    }

    @Test void transientTerminalCommitFailureRetriesOriginalUntilItCommits() {
        UUID id = seed(AnalysisType.VIDEO);
        // PostgreSQL sequences are not rolled back, allowing deterministic transient commit faults.
        installFault("IF NEW.status = 'FAILED' AND nextval('amqp_failure_attempts') <= 2 THEN RAISE EXCEPTION 'transient terminal commit fault'; END IF;");
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_VIDEO_DLQ, Map.of("analysis_id", id.toString()));
        await().atMost(Duration.ofSeconds(8)).untilAsserted(() -> assertThat(status(id)).isEqualTo("FAILED"));
        assertThat(deadAttempts).hasValue(3);
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 100)).isNull();
        verify(streams, timeout(2000).times(1)).sendResult(eq(id), any());
    }

    @Test void exhaustedTerminalCommitFailureIsDurablyParkedAndAnalysisRemainsActive() {
        UUID id = seed(AnalysisType.VIDEO);
        installFault("IF NEW.status = 'FAILED' THEN RAISE EXCEPTION 'persistent terminal commit fault'; END IF;");
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_VIDEO_DLQ, Map.of("analysis_id", id.toString()));
        Message parked = rabbit.receive(RabbitConfig.Q_QUARANTINE, 8000);
        assertThat(parked).isNotNull();
        assertThat(parked.getMessageProperties().getReceivedDeliveryMode()).isEqualTo(MessageDeliveryMode.PERSISTENT);
        assertThat(deadAttempts).hasValue(3);
        assertThat(status(id)).isEqualTo("PENDING");
        verifyNoInteractions(streams);
    }

    @Test void legacyProgressInResultsDlqIsQuarantinedAndValidResultStillCompletes() {
        UUID id = seed(AnalysisType.VIDEO);
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_RESULTS_DLQ, progress(id), message -> {
            message.getMessageProperties().setHeader("x-original-routingKey", RabbitConfig.Q_PROGRESS);
            return message;
        });
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 5000)).isNotNull();
        assertThat(status(id)).isEqualTo("PENDING"); verifyNoInteractions(streams);
        complete(id, "video");
        await().atMost(Duration.ofSeconds(5)).untilAsserted(() -> assertThat(status(id)).isEqualTo("COMPLETED"));
    }

    @Test void acceptedFullSourceAndUnexpectedOrCancelledSourcesCannotFailWholeAnalysis() {
        UUID full = seed(AnalysisType.FULL);
        service.handleResult(result(full, "video"));
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_VIDEO_DLQ, Map.of("analysis_id", full.toString()));
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_RESULTS_DLQ, result(full, "video"));
        UUID audio = seed(AnalysisType.AUDIO);
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_VIDEO_DLQ, Map.of("analysis_id", audio.toString()));
        UUID cancelled = seed(AnalysisType.VIDEO);
        jdbc.update("UPDATE analysis SET status='CANCELLED' WHERE id=?", cancelled);
        rabbit.convertAndSend(RabbitConfig.DLX, RabbitConfig.Q_VIDEO_DLQ, Map.of("analysis_id", cancelled.toString()));
        await().atMost(Duration.ofSeconds(5)).untilAsserted(() -> assertThat(deadAttempts).hasValue(4));
        assertThat(status(full)).isEqualTo("PENDING"); assertThat(status(audio)).isEqualTo("PENDING");
        assertThat(status(cancelled)).isEqualTo("CANCELLED");
        assertThat(jdbc.queryForObject("SELECT video_prob FROM analysis WHERE id=?", java.math.BigDecimal.class, full)).isEqualByComparingTo("0.8");
        complete(full, "audio");
        await().atMost(Duration.ofSeconds(5)).untilAsserted(() -> assertThat(status(full)).isEqualTo("COMPLETED"));
        assertThat(rabbit.receive(RabbitConfig.Q_QUARANTINE, 100)).isNull();
    }
}
