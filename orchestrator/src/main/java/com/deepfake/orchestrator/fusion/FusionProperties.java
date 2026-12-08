package com.deepfake.orchestrator.fusion;

import java.math.BigDecimal;
import java.util.EnumMap;
import java.util.Map;

import org.jspecify.annotations.Nullable;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.boot.context.properties.bind.DefaultValue;

/**
 * Fusion parameters (docs/contracts/fusion-contract.md). Validated in the compact constructors, so a
 * bad value stops startup instead of silently changing verdicts. The defaults are the uncalibrated
 * configuration: unit temperatures and zero offsets make four-state fusion an exact noisy-OR.
 */
@ConfigurationProperties("fusion")
public record FusionProperties(
        @DefaultValue("four-state") FusionStrategy strategy,
        @DefaultValue("uncalibrated-2026-12") String configVersion,
        @DefaultValue("0.5") BigDecimal decisionThreshold,
        @DefaultValue("1.0e-4") double probEpsilon,
        @DefaultValue Modality video,
        @DefaultValue Modality audio,
        @DefaultValue("0.0") double gamma,
        @DefaultValue Delta delta,
        @DefaultValue Marginal marginal,
        @DefaultValue Conformal conformal,
        @DefaultValue Corroboration corroboration) {

    public FusionProperties {
        require(strategy != null, "fusion.strategy is required");
        require(configVersion != null && !configVersion.isBlank(), "fusion.config-version is required");
        require(decisionThreshold != null && decisionThreshold.signum() > 0
                && decisionThreshold.compareTo(BigDecimal.ONE) < 0, "fusion.decision-threshold must be in (0, 1)");
        require(Double.isFinite(probEpsilon) && probEpsilon >= 1.0e-12 && probEpsilon <= 0.01,
                "fusion.prob-epsilon must be in [1e-12, 0.01]");
        require(video != null && audio != null && delta != null && marginal != null
                && conformal != null && corroboration != null, "fusion sections must not be null");
        require(Double.isFinite(gamma), "fusion.gamma must be finite");
    }

    public static FusionProperties defaults() {
        return new FusionProperties(FusionStrategy.FOUR_STATE, "uncalibrated-2026-12", new BigDecimal("0.5"),
                1.0e-4, Modality.defaults(), Modality.defaults(), 0.0, Delta.zero(), Marginal.zero(),
                Conformal.disabled(), Corroboration.disabled());
    }

    public FusionProperties withStrategy(FusionStrategy value) {
        return new FusionProperties(value, configVersion, decisionThreshold, probEpsilon, video, audio, gamma,
                delta, marginal, conformal, corroboration);
    }

    /** Default parameters make the joint distribution factorize (exact noisy-OR, exact marginals). */
    boolean isUncalibratedIdentity() {
        return video.isIdentity() && audio.isIdentity() && gamma == 0.0 && delta.isZero();
    }

    public record Modality(
            @DefaultValue("1.0") double temperature,
            @DefaultValue("0.0") double bias,
            @DefaultValue("false") boolean useRawLogit) {

        public Modality {
            require(Double.isFinite(temperature) && temperature >= 1.0e-6,
                    "fusion temperature must be finite and >= 1e-6");
            require(Double.isFinite(bias), "fusion bias must be finite");
        }

        public static Modality defaults() {
            return new Modality(1.0, 0.0, false);
        }

        boolean isIdentity() {
            return temperature == 1.0 && bias == 0.0;
        }
    }

    /** Joint-state offsets, scaled by the reliability gate weight. */
    public record Delta(
            @DefaultValue("0.0") double rvRa,
            @DefaultValue("0.0") double fvRa,
            @DefaultValue("0.0") double rvFa,
            @DefaultValue("0.0") double fvFa) {

        public Delta {
            require(Double.isFinite(rvRa) && Double.isFinite(fvRa) && Double.isFinite(rvFa) && Double.isFinite(fvFa),
                    "fusion.delta values must be finite");
        }

        public static Delta zero() {
            return new Delta(0.0, 0.0, 0.0, 0.0);
        }

        boolean isZero() {
            return rvRa == 0.0 && fvRa == 0.0 && rvFa == 0.0 && fvFa == 0.0;
        }
    }

    /** Logit offsets for single-modality decisions. */
    public record Marginal(
            @DefaultValue("0.0") double videoOnlyBias,
            @DefaultValue("0.0") double audioOnlyBias) {

        public Marginal {
            require(Double.isFinite(videoOnlyBias) && Double.isFinite(audioOnlyBias),
                    "fusion.marginal biases must be finite");
        }

        public static Marginal zero() {
            return new Marginal(0.0, 0.0);
        }
    }

    /**
     * Split-conformal thresholds per bucket. Keys are bucket names in any of {@code av-normal},
     * {@code av_normal}, {@code AV_NORMAL}. When enabled, all six buckets are required.
     */
    public record Conformal(
            @DefaultValue("false") boolean enabled,
            @Nullable Map<String, QHat> buckets) {

        public Conformal {
            Map<ConformalBucket, QHat> parsed = new EnumMap<>(ConformalBucket.class);
            if (buckets != null) {
                buckets.forEach((key, qhat) -> {
                    require(qhat != null, "fusion.conformal.buckets." + key + " must not be empty");
                    if (parsed.put(ConformalBucket.fromKey(key), qhat) != null) {
                        throw new IllegalArgumentException("Duplicate fusion.conformal.buckets key: " + key);
                    }
                });
            }
            require(!enabled || parsed.size() == ConformalBucket.values().length,
                    "fusion.conformal.enabled=true requires all six buckets");
            buckets = Map.copyOf(buckets == null ? Map.of() : buckets);
        }

        public static Conformal disabled() {
            return new Conformal(false, Map.of());
        }

        @Nullable QHat qhat(ConformalBucket bucket) {
            for (Map.Entry<String, QHat> entry : buckets.entrySet()) {
                if (ConformalBucket.fromKey(entry.getKey()) == bucket) {
                    return entry.getValue();
                }
            }
            return null;
        }
    }

    public record QHat(BigDecimal qhatReal, BigDecimal qhatFake) {

        public QHat {
            require(inUnit(qhatReal) && inUnit(qhatFake), "fusion conformal qhat values must be in [0, 1]");
        }

        private static boolean inUnit(@Nullable BigDecimal value) {
            return value != null && value.signum() >= 0 && value.compareTo(BigDecimal.ONE) <= 0;
        }
    }

    /** av_sync corroboration guard: audio-visual desync alone never convicts. */
    public record Corroboration(
            @DefaultValue("false") boolean avSyncEnabled,
            @DefaultValue("0.8") double avSyncUncertainAbove) {

        public Corroboration {
            require(Double.isFinite(avSyncUncertainAbove) && avSyncUncertainAbove >= 0 && avSyncUncertainAbove <= 1,
                    "fusion.corroboration.av-sync-uncertain-above must be in [0, 1]");
        }

        public static Corroboration disabled() {
            return new Corroboration(false, 0.8);
        }
    }

    private static void require(boolean condition, String message) {
        if (!condition) {
            throw new IllegalArgumentException(message);
        }
    }
}
