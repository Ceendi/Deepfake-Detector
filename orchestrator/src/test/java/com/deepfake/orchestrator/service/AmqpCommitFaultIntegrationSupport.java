package com.deepfake.orchestrator.service;

import static org.assertj.core.api.Assertions.*;
import static org.awaitility.Awaitility.await;
import static org.mockito.Mockito.*;
import static org.mockito.ArgumentMatchers.*;
import java.time.Duration;
import java.io.IOException;
import java.net.ServerSocket;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.*;
import org.springframework.amqp.core.*;
import org.springframework.amqp.rabbit.core.RabbitTemplate;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.amqp.autoconfigure.RabbitAutoConfiguration;
import org.springframework.boot.autoconfigure.ImportAutoConfiguration;
import org.springframework.boot.data.jpa.test.autoconfigure.DataJpaTest;
import org.springframework.boot.flyway.autoconfigure.FlywayAutoConfiguration;
import org.springframework.boot.jdbc.test.autoconfigure.AutoConfigureTestDatabase;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.springframework.data.redis.connection.lettuce.LettuceConnectionFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.UnexpectedRollbackException;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;
import org.testcontainers.containers.GenericContainer;
import org.testcontainers.postgresql.PostgreSQLContainer;
import org.testcontainers.containers.wait.strategy.Wait;
import org.testcontainers.lifecycle.Startables;
import com.deepfake.orchestrator.cache.AnalysisCache;
import com.deepfake.orchestrator.config.RabbitConfig;
import com.deepfake.orchestrator.config.AmqpRecoveryControl;
import com.github.dockerjava.api.model.ExposedPort;
import com.github.dockerjava.api.model.PortBinding;
import com.github.dockerjava.api.model.Ports;
import org.springframework.amqp.rabbit.core.RabbitAdmin;
import org.springframework.boot.health.contributor.Status;
import com.deepfake.orchestrator.entity.*;
import com.deepfake.orchestrator.listener.*;
import com.deepfake.orchestrator.metrics.AnalysisMetrics;
import com.deepfake.orchestrator.repository.AnalysisRepository;
import com.deepfake.orchestrator.sse.AnalysisStreamRegistry;

/** Shared stack for PostgreSQL commit faults through real AUTO Rabbit listeners and the production retry factories. */
@DataJpaTest(showSql = false, properties = {
        "spring.rabbitmq.listener.simple.retry.max-retries=2",
        "spring.rabbitmq.listener.simple.retry.initial-interval=50ms",
        "spring.rabbitmq.listener.simple.retry.multiplier=2",
        "spring.rabbitmq.listener.simple.retry.max-interval=200ms"})
@AutoConfigureTestDatabase(replace = AutoConfigureTestDatabase.Replace.NONE)
@ImportAutoConfiguration({FlywayAutoConfiguration.class, RabbitAutoConfiguration.class})
@Import({AnalysisService.class, RabbitConfig.class, AnalysisResultListener.class, DeadLetterListener.class,
        AmqpCommitFaultIntegrationSupport.RedisConfig.class})
@Transactional(propagation = Propagation.NOT_SUPPORTED)
@org.springframework.test.annotation.DirtiesContext(classMode = org.springframework.test.annotation.DirtiesContext.ClassMode.AFTER_CLASS)
abstract class AmqpCommitFaultIntegrationSupport {
    private static final int DATABASE_PORT = availablePort();
    // Docker can reassign ephemeral published ports on restart; the JDBC endpoint must stay stable.
    static final PostgreSQLContainer postgres = new PostgreSQLContainer("postgres:18.7-alpine3.24")
            .withCreateContainerCmdModifier(cmd -> cmd.getHostConfig().withPortBindings(
                    new PortBinding(Ports.Binding.bindPort(DATABASE_PORT), new ExposedPort(5432))));
    static final GenericContainer<?> redisContainer = new GenericContainer<>("redis:8.12.0-alpine").withExposedPorts(6379);
    static final GenericContainer<?> broker = new GenericContainer<>("rabbitmq:4.3.8-management-alpine")
            .withEnv("RABBITMQ_DEFAULT_USER", "test").withEnv("RABBITMQ_DEFAULT_PASS", "test")
            .withExposedPorts(5672).waitingFor(Wait.forLogMessage(".*Server startup complete.*", 1));
    static {
        // Started once per JVM and shared by the subclasses; each test resets tables, faults and queues.
        Startables.deepStart(postgres, redisContainer, broker).join();
    }
    @DynamicPropertySource static void properties(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", postgres::getJdbcUrl);
        registry.add("spring.datasource.username", postgres::getUsername);
        registry.add("spring.datasource.password", postgres::getPassword);
        registry.add("spring.rabbitmq.host", broker::getHost);
        registry.add("spring.rabbitmq.port", () -> broker.getMappedPort(5672));
        registry.add("spring.rabbitmq.username", () -> "test"); registry.add("spring.rabbitmq.password", () -> "test");
    }
    @Autowired AnalysisService service;
    @Autowired AnalysisRepository repository;
    @Autowired RabbitTemplate rabbit;
    @Autowired StringRedisTemplate redis;
    @Autowired JdbcTemplate jdbc;
    @Autowired PlatformTransactionManager transactions;
    @Autowired AmqpRecoveryControl recovery;
    @Autowired RabbitAdmin admin;
    @MockitoBean BackpressureGuard backpressure;
    @MockitoBean IdempotencyGuard idempotency;
    @MockitoBean AnalysisCache cache;
    @MockitoBean AnalysisStreamRegistry streams;
    @MockitoBean AnalysisMetrics metrics;
    @MockitoSpyBean AnalysisResultListener results;
    @MockitoSpyBean DeadLetterListener deadLetters;
    final AtomicInteger progressAttempts = new AtomicInteger(), deadAttempts = new AtomicInteger();

    private static int availablePort() {
        try (var socket = new ServerSocket(0)) {
            return socket.getLocalPort();
        } catch (IOException failure) {
            throw new IllegalStateException("Cannot allocate PostgreSQL test port", failure);
        }
    }

    @BeforeEach void resetState() {
        dropFault(); repository.deleteAll(); reset(cache, streams, results, deadLetters);
        progressAttempts.set(0); deadAttempts.set(0);
        doAnswer(invocation -> { progressAttempts.incrementAndGet(); return invocation.callRealMethod(); }).when(results).onProgress(any());
        doAnswer(invocation -> { deadAttempts.incrementAndGet(); return invocation.callRealMethod(); }).when(deadLetters).onDead(any());
        rabbit.execute(channel -> {
            for (String queue : new String[] {RabbitConfig.Q_RESULTS, RabbitConfig.Q_PROGRESS, RabbitConfig.Q_RESULTS_DLQ,
                    RabbitConfig.Q_VIDEO_DLQ, RabbitConfig.Q_AUDIO_DLQ, RabbitConfig.Q_QUARANTINE}) channel.queuePurge(queue);
            return null;
        });
    }
    @AfterEach void removeFault() { dropFault(); }

    UUID seed(AnalysisType type) { return repository.saveAndFlush(Analysis.builder().userId("alice").fileId("f").fileKey("k").type(type).build()).getId(); }
    String status(UUID id) { return jdbc.queryForObject("SELECT status FROM analysis WHERE id=?", String.class, id); }
    Map<String, Object> progress(UUID id) { return Map.of("analysis_id", id.toString(), "source", "video", "progress", 42, "stage", "INFERENCE"); }
    Map<String, Object> result(UUID id, String source) { return Map.of("analysis_id", id.toString(), "source", source, "status", "COMPLETED", "result", Map.of("prob_fake", 0.8)); }
    void complete(UUID id, String source) { rabbit.convertAndSend(RabbitConfig.EXCHANGE, RabbitConfig.Q_RESULTS, result(id, source)); }
    void installFault(String body) {
        jdbc.execute("CREATE SEQUENCE amqp_failure_attempts");
        jdbc.execute("CREATE FUNCTION amqp_commit_fault() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN " + body + " RETURN NEW; END; $$");
        jdbc.execute("CREATE CONSTRAINT TRIGGER amqp_commit_fault AFTER UPDATE ON analysis DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION amqp_commit_fault()");
    }
    void dropFault() {
        jdbc.execute("DROP TRIGGER IF EXISTS amqp_commit_fault ON analysis");
        jdbc.execute("DROP FUNCTION IF EXISTS amqp_commit_fault()");
        jdbc.execute("DROP SEQUENCE IF EXISTS amqp_failure_attempts");
    }
    @TestConfiguration static class RedisConfig {
        @Bean LettuceConnectionFactory redisFactory() { return new LettuceConnectionFactory(redisContainer.getHost(), redisContainer.getMappedPort(6379)); }
        @Bean StringRedisTemplate redisTemplate(LettuceConnectionFactory factory) { return new StringRedisTemplate(factory); }
    }
}
