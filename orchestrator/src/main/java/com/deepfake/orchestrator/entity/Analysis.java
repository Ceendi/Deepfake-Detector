package com.deepfake.orchestrator.entity;

import jakarta.persistence.*;
import lombok.*;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.Map;
import java.util.UUID;

@Entity
@Table(name = "analysis")
@Getter @Setter @Builder
@NoArgsConstructor @AllArgsConstructor
public class Analysis {

    @Id
    @GeneratedValue(strategy = GenerationType.UUID)
    private UUID id;

    @Column(name = "user_id", nullable = false)
    private String userId;

    @Column(name = "file_id", nullable = false)
    private String fileId;

    @Column(name = "file_key", nullable = false)
    private String fileKey;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false)
    private AnalysisType type;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false)
    private AnalysisStatus status;

    @Column
    private String verdict;

    @Column(precision = 5, scale = 4)
    private BigDecimal confidence;

    @Column(name = "video_prob", precision = 5, scale = 4)
    private BigDecimal videoProb;

    @Column(name = "audio_prob", precision = 5, scale = 4)
    private BigDecimal audioProb;

    // Per-source result details (model_version, gradcam_keys, metadata). Disjoint columns so the
    // concurrent video/audio writes stay race-free — same rule as videoProb/audioProb.
    @JdbcTypeCode(SqlTypes.JSON)
    @Column(name = "video_details")
    private Map<String, Object> videoDetails;

    @JdbcTypeCode(SqlTypes.JSON)
    @Column(name = "audio_details")
    private Map<String, Object> audioDetails;

    // Fused outcome written by the terminal CAS; null for non-COMPLETED and historical rows.
    @JdbcTypeCode(SqlTypes.JSON)
    @Column(name = "fusion_details")
    private Map<String, Object> fusionDetails;

    @Column(name = "video_started_at")
    private Instant videoStartedAt;

    @Column(name = "video_progress_at")
    private Instant videoProgressAt;

    @Column(name = "audio_started_at")
    private Instant audioStartedAt;

    @Column(name = "audio_progress_at")
    private Instant audioProgressAt;

    @Column(name = "error_message")
    private String errorMessage;

    @Column(name = "created_at", nullable = false, updatable = false)
    private Instant createdAt;

    @Column(name = "updated_at", nullable = false)
    private Instant updatedAt;

    @PrePersist
    void prePersist() {
        createdAt = Instant.now();
        updatedAt = Instant.now();
        status = AnalysisStatus.PENDING;
    }

    @PreUpdate
    void preUpdate() {
        updatedAt = Instant.now();
    }
}
