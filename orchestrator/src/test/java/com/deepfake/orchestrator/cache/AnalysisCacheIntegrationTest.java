package com.deepfake.orchestrator.cache;

import static org.assertj.core.api.Assertions.assertThat;

import com.deepfake.orchestrator.redis.OptionalRedisOperations;

import java.time.Duration;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.connection.lettuce.LettuceConnectionFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.testcontainers.containers.GenericContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.utility.DockerImageName;

import com.deepfake.orchestrator.dto.response.AnalysisResponse;
import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;

/**
 * Round-trips an AnalysisResponse through real Redis (Testcontainers): the cached value survives
 * serialization (Instant, BigDecimal, enums) and absent/evicted keys read back as empty.
 */
@Testcontainers
class AnalysisCacheIntegrationTest {

    @Container
    static final GenericContainer<?> redis =
            new GenericContainer<>(DockerImageName.parse("redis:8.12.0-alpine")).withExposedPorts(6379);

    AnalysisCache cache;
    StringRedisTemplate template;
    OptionalRedisOperations optionalRedis;

    @BeforeEach
    void setUp() {
        LettuceConnectionFactory cf =
                new LettuceConnectionFactory(redis.getHost(), redis.getMappedPort(6379));
        cf.afterPropertiesSet();
        template = new StringRedisTemplate(cf);
        template.afterPropertiesSet();
        optionalRedis = new OptionalRedisOperations(Duration.ofSeconds(2));
        cache = new AnalysisCache(template, optionalRedis, true);
    }

    @Test
    void putThenGetRoundTripsAllFields() {
        AnalysisResponse stored = sample(UUID.randomUUID());
        cache.putById(stored, cache.beginFill(stored.id()));

        Optional<AnalysisResponse> loaded = cache.getById(stored.id());

        assertThat(loaded).isPresent();
        AnalysisResponse got = loaded.get();
        assertThat(got.id()).isEqualTo(stored.id());
        assertThat(got.userId()).isEqualTo("user-a");
        assertThat(got.type()).isEqualTo(AnalysisType.VIDEO);
        assertThat(got.status()).isEqualTo(AnalysisStatus.COMPLETED);
        assertThat(got.verdict()).isEqualTo("FAKE");
        assertThat(got.confidence()).isEqualByComparingTo("0.7400");
        assertThat(got.createdAt()).isEqualTo(stored.createdAt());
        assertThat(got.details()).isEqualTo(stored.details()); // nested per-source maps survive JSON
    }

    @Test
    void fusionDetailsRoundTripThroughRedis() {
        UUID id = UUID.randomUUID();
        AnalysisResponse base = sample(id);
        AnalysisResponse stored = new AnalysisResponse(id, base.userId(), base.fileId(), base.fileKey(),
                base.type(), base.status(), "UNCERTAIN", base.confidence(), base.videoProb(), base.audioProb(),
                base.details(), Map.of("version", "fusion-4state-v1", "basis", "VIDEO_ONLY",
                        "pFake", new BigDecimal("0.5100")), null, base.createdAt(), base.updatedAt());
        cache.putById(stored, cache.beginFill(id));

        AnalysisResponse got = cache.getById(id).orElseThrow();

        assertThat(got.verdict()).isEqualTo("UNCERTAIN");
        assertThat(got.fusionDetails()).containsEntry("basis", "VIDEO_ONLY");
        assertThat(new BigDecimal(got.fusionDetails().get("pFake").toString())).isEqualByComparingTo("0.51");
    }

    @Test
    void entryWrittenBeforeFusionDetailsReadsAsNullWithoutError() {
        UUID id = UUID.randomUUID();
        // Shape cached by the previous release: no fusionDetails property at all.
        String legacy = """
                {"id":"%s","userId":"user-a","fileId":"file-1","fileKey":"key-1","type":"VIDEO",
                "status":"COMPLETED","verdict":"FAKE","confidence":0.7400,"videoProb":0.8700,"audioProb":null,
                "details":null,"errorMessage":null,"createdAt":"2026-01-01T00:00:00Z",
                "updatedAt":"2026-01-01T00:00:02Z"}""".formatted(id);
        template.opsForValue().set("cache:analysis:" + id + optionalRedis.cacheNamespace(), legacy);

        AnalysisResponse got = cache.getById(id).orElseThrow();

        assertThat(got.fusionDetails()).isNull();
        assertThat(got.verdict()).isEqualTo("FAKE");
        assertThat(got.confidence()).isEqualByComparingTo("0.74");
    }

    @Test
    void getReturnsEmptyForAbsentKey() {
        assertThat(cache.getById(UUID.randomUUID())).isEmpty();
    }

    @Test
    void evictRemovesEntry() {
        AnalysisResponse stored = sample(UUID.randomUUID());
        cache.putById(stored, cache.beginFill(stored.id()));

        cache.evictById(stored.id());

        assertThat(cache.getById(stored.id())).isEmpty();
    }

    private static AnalysisResponse sample(UUID id) {
        Map<String, Object> details = Map.of("video", Map.of(
                "modelVersion", "v1.0.0",
                "gradcamKeys", List.of(id + "/video/frame1.png")));
        return new AnalysisResponse(id, "user-a", "file-1", "key-1", AnalysisType.VIDEO,
                AnalysisStatus.COMPLETED, "FAKE", new BigDecimal("0.7400"), new BigDecimal("0.8700"),
                null, details, null, null, Instant.parse("2026-01-01T00:00:00Z"),
                Instant.parse("2026-01-01T00:00:02Z"));
    }
}
