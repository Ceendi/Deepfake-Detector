package com.deepfake.orchestrator.migration;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.List;

import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.testcontainers.postgresql.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * Smoke test for the Flyway migrations: applies the full chain on a throwaway Postgres (matching the
 * compose image) and asserts the schema the rest of the sprint depends on — the covering and
 * partial indexes, plus the timestamptz columns. No Spring context: this exercises the SQL only,
 * so it does not need Redis/RabbitMQ/Eureka and stays decoupled from the app wiring.
 */
@Testcontainers
class FlywayMigrationIntegrationTest {

    @Container
    static final PostgreSQLContainer postgres =
            new PostgreSQLContainer("postgres:18.7-alpine3.24");

    @BeforeAll
    static void migrate() {
        Flyway.configure()
                .dataSource(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword())
                .locations("classpath:db/migration")
                .load()
                .migrate();
    }

    @Test
    void coveringAndPartialIndexesExist() throws Exception {
        List<String> indexes =
                query("SELECT indexname FROM pg_indexes WHERE tablename = 'analysis'");
        assertThat(indexes).contains("idx_analysis_user_created", "idx_analysis_active");
    }

    @Test
    void activeUserCountUsesPartialIndexOnRealisticHistory() throws Exception {
        try (Connection connection = DriverManager.getConnection(
                postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword());
                Statement statement = connection.createStatement()) {
            connection.setAutoCommit(false);
            try {
                statement.execute("""
                        INSERT INTO analysis (id, user_id, file_id, file_key, type, status)
                        SELECT gen_random_uuid(), 'history-' || n, 'file', 'key', 'VIDEO', 'COMPLETED'
                        FROM generate_series(1, 10000) n
                        """);
                statement.execute("""
                        INSERT INTO analysis (id, user_id, file_id, file_key, type, status)
                        SELECT gen_random_uuid(), CASE WHEN n <= 3 THEN 'alice' ELSE 'user-' || n END,
                            'file', 'key', 'VIDEO', CASE WHEN n <= 2 THEN 'PROCESSING' ELSE 'PENDING' END
                        FROM generate_series(1, 20) n
                        """);
                statement.execute("ANALYZE analysis");
                List<String> plan = new ArrayList<>();
                try (ResultSet result = statement.executeQuery("""
                        EXPLAIN (ANALYZE, BUFFERS)
                        SELECT COUNT(*) FROM analysis
                        WHERE user_id = 'alice' AND status IN ('PENDING', 'PROCESSING')
                        """)) {
                    while (result.next()) {
                        plan.add(result.getString(1));
                    }
                }
                assertThat(String.join("\n", plan)).contains("idx_analysis_active_user")
                        .doesNotContain("Seq Scan on analysis");
            } finally {
                connection.rollback();
            }
        }
    }

    @Test
    void perSourceDetailsColumnsAreJsonbAndLegacySingleColumnIsGone() throws Exception {
        List<String> types = query("SELECT data_type FROM information_schema.columns "
                + "WHERE table_schema = 'public' AND table_name = 'analysis' AND column_name IN ('video_details', 'audio_details')");
        assertThat(types).hasSize(2).allMatch("jsonb"::equals);

        List<String> legacy = query("SELECT column_name FROM information_schema.columns "
                + "WHERE table_schema = 'public' AND table_name = 'analysis' AND column_name = 'details'");
        assertThat(legacy).isEmpty();
    }

    @Test
    void timestampColumnsAreTimestamptz() throws Exception {
        List<String> types = query("SELECT data_type FROM information_schema.columns "
                + "WHERE table_schema = 'public' AND table_name = 'analysis' AND column_name IN ('created_at', 'updated_at')");
        assertThat(types).hasSize(2).allMatch("timestamp with time zone"::equals);
    }

    @Test
    void artifactCleanupSurvivesParentDeletionAndHasDurableCursorAndLeases() throws Exception {
        assertThat(query("SELECT constraint_name FROM information_schema.table_constraints WHERE table_schema = 'public' AND table_name = 'artifact_cleanup' AND constraint_type = 'FOREIGN KEY'")).isEmpty();
        assertThat(query("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'artifact_cleanup'"))
                .contains("object_key", "analysis_id", "next_attempt_at", "attempts", "lease_token", "lease_until");
        assertThat(query("SELECT id::text FROM artifact_cleanup_scan")).containsExactly("1");
        assertThat(query("SELECT indexname FROM pg_indexes WHERE tablename = 'analysis'"))
                .contains("idx_analysis_video_gradcam_keys", "idx_analysis_audio_gradcam_keys");
    }

    @Test
    void upgradePreservesKnownSingleSourceClocksWithoutGuessingFullPickup() throws Exception {
        var upgrade = Flyway.configure()
                .dataSource(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword())
                .locations("classpath:db/migration").schemas("source_clock_upgrade");
        upgrade.target("6").load().migrate();
        try (var connection = DriverManager.getConnection(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword());
                var statement = connection.createStatement()) {
            statement.execute("""
                    INSERT INTO source_clock_upgrade.analysis (id, user_id, file_id, file_key, type, status, updated_at)
                    SELECT gen_random_uuid(), 'alice', 'file', 'key', type, 'PROCESSING', '2026-01-01T00:00:00Z'
                    FROM (VALUES ('VIDEO'), ('AUDIO'), ('FULL')) types(type)
                    """);
            Flyway.configure().dataSource(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword())
                    .locations("classpath:db/migration").schemas("source_clock_upgrade").load().migrate();
            try (var result = statement.executeQuery("""
                    SELECT type, video_started_at = updated_at AND video_progress_at = updated_at AS video,
                        audio_started_at = updated_at AND audio_progress_at = updated_at AS audio
                    FROM source_clock_upgrade.analysis ORDER BY type
                    """)) {
                assertThat(result.next()).isTrue();
                assertThat(result.getString("type")).isEqualTo("AUDIO");
                assertThat(result.getBoolean("audio")).isTrue();
                assertThat(result.getObject("video")).isNull();
                assertThat(result.next()).isTrue();
                assertThat(result.getString("type")).isEqualTo("FULL");
                assertThat(result.getObject("video")).isNull();
                assertThat(result.getObject("audio")).isNull();
                assertThat(result.next()).isTrue();
                assertThat(result.getString("type")).isEqualTo("VIDEO");
                assertThat(result.getBoolean("video")).isTrue();
                assertThat(result.getObject("audio")).isNull();
            }
        }
    }

    @Test
    void fusionDetailsUpgradeKeepsHistoryAndClosesTheVerdictSet() throws Exception {
        var upgrade = Flyway.configure()
                .dataSource(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword())
                .locations("classpath:db/migration").schemas("fusion_upgrade");
        upgrade.target("8").load().migrate();
        try (var connection = DriverManager.getConnection(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword());
                var statement = connection.createStatement()) {
            statement.execute("""
                    INSERT INTO fusion_upgrade.analysis (id, user_id, file_id, file_key, type, status, verdict, confidence)
                    VALUES (gen_random_uuid(), 'alice', 'file', 'key', 'VIDEO', 'COMPLETED', 'FAKE', 0.7400),
                           (gen_random_uuid(), 'alice', 'file', 'key', 'AUDIO', 'COMPLETED', 'REAL', 0.2000),
                           (gen_random_uuid(), 'alice', 'file', 'key', 'FULL', 'PROCESSING', NULL, NULL)
                    """);
            Flyway.configure().dataSource(postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword())
                    .locations("classpath:db/migration").schemas("fusion_upgrade").load().migrate();

            try (var result = statement.executeQuery("""
                    SELECT count(*) AS rows, count(fusion_details) AS fused FROM fusion_upgrade.analysis
                    """)) {
                assertThat(result.next()).isTrue();
                assertThat(result.getInt("rows")).isEqualTo(3);
                assertThat(result.getInt("fused")).isZero(); // no backfill
            }
            assertThat(query("SELECT data_type FROM information_schema.columns WHERE table_schema = 'fusion_upgrade' "
                    + "AND table_name = 'analysis' AND column_name = 'fusion_details'")).containsExactly("jsonb");
            assertThat(query("SELECT convalidated::text FROM pg_constraint WHERE conname = 'chk_analysis_verdict' "
                    + "AND connamespace = 'fusion_upgrade'::regnamespace")).containsExactly("true");

            statement.execute("""
                    UPDATE fusion_upgrade.analysis SET verdict = 'UNCERTAIN',
                        fusion_details = '{"version": "fusion-4state-v1", "pFake": 0.51}'::jsonb
                    WHERE type = 'FULL'
                    """);
            assertThatThrownBy(() -> statement.execute(
                    "UPDATE fusion_upgrade.analysis SET verdict = 'MAYBE' WHERE type = 'VIDEO'"))
                    .isInstanceOf(java.sql.SQLException.class)
                    .hasMessageContaining("chk_analysis_verdict");
        }
    }

    private static List<String> query(String sql) throws Exception {
        List<String> values = new ArrayList<>();
        try (Connection c = DriverManager.getConnection(
                        postgres.getJdbcUrl(), postgres.getUsername(), postgres.getPassword());
                Statement st = c.createStatement();
                ResultSet rs = st.executeQuery(sql)) {
            while (rs.next()) {
                values.add(rs.getString(1));
            }
        }
        return values;
    }
}
