package com.deepfake.orchestrator.fusion;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.within;

import java.io.InputStream;
import java.math.BigDecimal;
import java.util.EnumMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.stream.Stream;

import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.EnumSource;
import org.junit.jupiter.params.provider.MethodSource;

import com.deepfake.orchestrator.entity.Analysis;
import com.deepfake.orchestrator.entity.AnalysisType;
import com.deepfake.orchestrator.entity.AudioApplicability;

import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.json.JsonMapper;

/** Pure-math contract of docs/contracts/fusion-contract.md; no Spring, no I/O. */
class FusionServiceTest {

    private static final JsonMapper JSON = JsonMapper.builder().build();
    private static final BigDecimal HALF = new BigDecimal("0.5");

    private final FusionService linear = new FusionService(FusionProperties.defaults());
    private final FusionService fourState =
            new FusionService(FusionProperties.defaults().withStrategy(FusionStrategy.FOUR_STATE));

    @Test
    void rvFaRegression_video005_audio096_isFake() {
        FusionResult four = fourState.fuse(av("0.05", "0.96"));
        assertThat(four.verdict()).isEqualTo(Verdict.FAKE);
        assertDecimal(four.details().get("pFake"), "0.962");
        assertDecimal(four.confidence(), "0.924");
        Map<?, ?> states = (Map<?, ?>) four.details().get("states");
        assertDecimal(states.get("pRvRa"), "0.038");
        assertDecimal(states.get("pFvRa"), "0.002");
        assertDecimal(states.get("pRvFa"), "0.912");
        assertDecimal(states.get("pFvFa"), "0.048");

        // The legacy weighted average misses a confidently fake audio track: documented, not fixed in shadow mode.
        FusionResult legacy = linear.fuse(av("0.05", "0.96"));
        assertThat(legacy.verdict()).isEqualTo(Verdict.REAL);
        assertDecimal(legacy.details().get("linearProb"), "0.414");
        assertDecimal(legacy.details().get("pFake"), "0.962");
        assertThat(legacy.details()).containsEntry("appliedStrategy", "LINEAR_V1");
    }

    @Test
    void fvRa_video096_audio005_isFake() {
        assertThat(fourState.fuse(av("0.96", "0.05")).verdict()).isEqualTo(Verdict.FAKE);
        assertThat(linear.fuse(av("0.96", "0.05")).verdict()).isEqualTo(Verdict.FAKE);
    }

    @Test
    void rvRa_bothLow_isReal() {
        FusionResult result = fourState.fuse(av("0.10", "0.10"));
        assertThat(result.verdict()).isEqualTo(Verdict.REAL);
        assertDecimal(result.details().get("pFake"), "0.19");
    }

    @Test
    void dualWeakRegion_isDocumented() {
        FusionResult atHalf = fourState.fuse(av("0.30", "0.30"));
        assertDecimal(atHalf.details().get("pFake"), "0.51");
        assertThat(atHalf.verdict()).isEqualTo(Verdict.FAKE);

        FusionService stricter = new FusionService(props(FusionStrategy.FOUR_STATE, "0.6", 0.0,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                FusionProperties.Corroboration.disabled(), FusionProperties.Modality.defaults()));
        FusionResult atSixty = stricter.fuse(av("0.30", "0.30"));
        assertThat(atSixty.verdict()).isEqualTo(Verdict.REAL);
        assertDecimal(atSixty.details().get("decisionThreshold"), "0.6");
    }

    @Test
    void statesSumToOne() {
        Random random = new Random(42);
        FusionProperties.Delta delta = new FusionProperties.Delta(0.3, -0.7, 1.1, -0.2);
        for (int i = 0; i < 10_000; i++) {
            double v = random.nextGaussian() * 20;
            double a = random.nextGaussian() * 20;
            double[] p = FusionService.jointStates(v, a, random.nextGaussian() * 3, delta, random.nextDouble());
            assertThat(p[0] + p[1] + p[2] + p[3]).isCloseTo(1.0, within(1e-12));
            for (double state : p) {
                assertThat(state).isBetween(0.0, 1.0);
            }
        }
    }

    @Test
    void decisionUsesUnroundedPFakeAboveThreshold() {
        // Exact noisy-OR for (0.3600, 0.2188) is 0.500032 > 0.5000, even though persisted pFake rounds to 0.5000.
        FusionResult result = fourState.fuse(av("0.3600", "0.2188"));

        assertThat(result.verdict()).isEqualTo(Verdict.FAKE);
        assertDecimal(result.details().get("pFake"), "0.5000");
        assertThat(result.confidence()).isEqualByComparingTo("0.0001");
    }

    @Test
    void stableAtExtremes() {
        FusionProperties.Modality raw = new FusionProperties.Modality(1.0, 0.0, true);
        FusionService service = new FusionService(new FusionProperties(FusionStrategy.FOUR_STATE,
                "test", HALF, 1.0e-4, raw, raw, 1.5, new FusionProperties.Delta(0.1, 0.2, 0.3, 0.4),
                FusionProperties.Marginal.zero(), FusionProperties.Conformal.disabled(),
                FusionProperties.Corroboration.disabled()));
        for (double logit : new double[] {-50, 50}) {
            FusionResult result = service.fuse(new FusionInput(AnalysisType.FULL,
                    new SourceScore(new BigDecimal("0.5"), logit, Map.of()),
                    new SourceScore(new BigDecimal("0.5"), logit, Map.of())));
            assertThat(decimal(result.details().get("pFake"))).isBetween(BigDecimal.ZERO, BigDecimal.ONE);
            assertThat(result.verdict()).isEqualTo(logit > 0 ? Verdict.FAKE : Verdict.REAL);
        }
        // prob 0.0000 / 1.0000 through the logit path are clamped to epsilon, never infinite.
        FusionService gamma = new FusionService(props(FusionStrategy.FOUR_STATE, "0.5", 2.0,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                FusionProperties.Corroboration.disabled(), FusionProperties.Modality.defaults()));
        for (String p : List.of("0.0000", "1.0000")) {
            FusionResult result = gamma.fuse(av(p, p));
            Map<?, ?> inputs = (Map<?, ?>) result.details().get("inputs");
            assertThat(decimal(inputs.get("videoLogit")).abs()).isEqualByComparingTo("9.2102");
            assertThat(decimal(result.details().get("pFake"))).isBetween(BigDecimal.ZERO, BigDecimal.ONE);
        }
        assertThat(FusionService.logit(0.0, 1e-4)).isFinite();
        assertThat(FusionService.logit(1.0, 1e-4)).isFinite();
    }

    @Test
    void exactNoisyOrMatchesLogSumExpUnderDefaults() {
        for (int i = 0; i <= 100; i++) {
            for (int j = 0; j <= 100; j++) {
                double pv = Math.min(Math.max(i / 100.0, 1e-4), 1 - 1e-4);
                double pa = Math.min(Math.max(j / 100.0, 1e-4), 1 - 1e-4);
                double[] p = FusionService.jointStates(FusionService.logit(pv, 1e-4), FusionService.logit(pa, 1e-4),
                        0.0, FusionProperties.Delta.zero(), 0.0);
                assertThat(1 - p[0]).isCloseTo(1 - (1 - pv) * (1 - pa), within(1e-9));
                assertThat(p[1]).isCloseTo(pv * (1 - pa), within(1e-9));
            }
        }
    }

    @Test
    void monotoneInVideoAndAudio() {
        FusionService gamma = new FusionService(props(FusionStrategy.FOUR_STATE, "0.5", -1.3,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                FusionProperties.Corroboration.disabled(), new FusionProperties.Modality(1.7, 0.4, false)));
        for (FusionService service : List.of(fourState, gamma)) {
            BigDecimal[][] grid = new BigDecimal[101][101];
            for (int i = 0; i <= 100; i++) {
                for (int j = 0; j <= 100; j++) {
                    grid[i][j] = decimal(service.fuse(av(BigDecimal.valueOf(i, 2), BigDecimal.valueOf(j, 2)))
                            .details().get("pFake"));
                    if (i > 0) assertThat(grid[i][j]).isGreaterThanOrEqualTo(grid[i - 1][j]);
                    if (j > 0) assertThat(grid[i][j]).isGreaterThanOrEqualTo(grid[i][j - 1]);
                }
            }
        }
        // A reliability gate never reads the scores, so any g in [0, 1] keeps the monotonicity.
        FusionProperties.Delta delta = new FusionProperties.Delta(0.9, -1.4, 2.2, -0.6);
        for (double g : new double[] {0.0, 0.35, 1.0}) {
            for (int i = 1; i <= 100; i++) {
                for (int j = 1; j <= 100; j++) {
                    double v = (i - 50) / 5.0;
                    double a = (j - 50) / 5.0;
                    double here = fake(FusionService.jointStates(v, a, 0.8, delta, g));
                    assertThat(here).isGreaterThanOrEqualTo(fake(FusionService.jointStates(v - 0.2, a, 0.8, delta, g)) - 1e-15);
                    assertThat(here).isGreaterThanOrEqualTo(fake(FusionService.jointStates(v, a - 0.2, 0.8, delta, g)) - 1e-15);
                }
            }
        }
    }

    @ParameterizedTest
    @EnumSource(FusionStrategy.class)
    void singleSourceIdentity_fullGrid(FusionStrategy strategy) {
        FusionService service = new FusionService(FusionProperties.defaults().withStrategy(strategy));
        for (int i = 0; i <= 10_000; i++) {
            BigDecimal p = BigDecimal.valueOf(i, 4);
            String legacyVerdict = p.compareTo(HALF) > 0 ? "FAKE" : "REAL";
            BigDecimal legacyConfidence = p.subtract(HALF).abs().multiply(new BigDecimal("2"));
            for (FusionInput input : List.of(
                    new FusionInput(AnalysisType.VIDEO, SourceScore.of(p, null), null),
                    new FusionInput(AnalysisType.AUDIO, null, SourceScore.of(p, null)),
                    new FusionInput(AnalysisType.FULL, SourceScore.of(p, null), null))) {
                FusionResult result = service.fuse(input);
                assertThat(result.verdict().name()).as("p=%s", p).isEqualTo(legacyVerdict);
                assertThat(result.confidence()).as("p=%s", p).isEqualTo(legacyConfidence);
                assertThat(result.details().get("pFake")).isEqualTo(p);
            }
        }
        assertThat(service.fuse(new FusionInput(AnalysisType.AUDIO, null, SourceScore.of(new BigDecimal("0.5000"), null)))
                .verdict()).isEqualTo(Verdict.REAL);
        assertThat(service.fuse(new FusionInput(AnalysisType.AUDIO, null, SourceScore.of(new BigDecimal("0.5001"), null)))
                .verdict()).isEqualTo(Verdict.FAKE);
    }

    @Test
    void linearShadowKeepsLegacyVerdictAndConfidenceForTwoSources() {
        Random random = new Random(7);
        for (int n = 0; n < 2_000; n++) {
            BigDecimal pv = BigDecimal.valueOf(random.nextInt(10_001), 4);
            BigDecimal pa = BigDecimal.valueOf(random.nextInt(10_001), 4);
            BigDecimal legacy = pv.multiply(new BigDecimal("0.6")).add(pa.multiply(new BigDecimal("0.4")));
            FusionResult result = linear.fuse(av(pv, pa));
            assertThat(result.verdict().name()).isEqualTo(legacy.compareTo(HALF) > 0 ? "FAKE" : "REAL");
            assertThat(result.confidence()).isEqualTo(legacy.subtract(HALF).abs().multiply(new BigDecimal("2")));
            assertThat(result.details()).containsEntry("linearProb", legacy);
            assertThat(result.details()).containsKey("pFake");
        }
    }

    @Test
    void rawLogitIgnoredUntilEnabled() {
        FusionInput input = new FusionInput(AnalysisType.VIDEO,
                SourceScore.of(new BigDecimal("0.1000"), Map.of("rawLogit", 5.0)), null);

        FusionResult ignored = fourState.fuse(input);
        Map<?, ?> inputs = (Map<?, ?>) ignored.details().get("inputs");
        assertThat(inputs.get("logitSource")).isEqualTo("PROB_FAKE");
        assertDecimal(inputs.get("videoLogit"), "-2.1972");
        assertThat(ignored.verdict()).isEqualTo(Verdict.REAL);

        FusionService enabled = new FusionService(props(FusionStrategy.FOUR_STATE, "0.5", 0.0,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                FusionProperties.Corroboration.disabled(), new FusionProperties.Modality(1.0, 0.0, true)));
        FusionResult used = enabled.fuse(input);
        Map<?, ?> rawInputs = (Map<?, ?>) used.details().get("inputs");
        assertThat(rawInputs.get("logitSource")).isEqualTo("RAW_LOGIT");
        assertDecimal(rawInputs.get("videoLogit"), "5.0");
        assertThat(used.verdict()).isEqualTo(Verdict.FAKE);
    }

    @ParameterizedTest
    @EnumSource(FusionStrategy.class)
    void conformalDisabled_neverUncertain(FusionStrategy strategy) {
        FusionService service = new FusionService(FusionProperties.defaults().withStrategy(strategy));
        Random random = new Random(11);
        for (int n = 0; n < 10_000; n++) {
            BigDecimal pv = BigDecimal.valueOf(random.nextInt(10_001), 4);
            BigDecimal pa = BigDecimal.valueOf(random.nextInt(10_001), 4);
            FusionInput input = switch (random.nextInt(3)) {
                case 0 -> av(pv, pa);
                case 1 -> new FusionInput(AnalysisType.VIDEO, SourceScore.of(pv, null), null);
                default -> new FusionInput(AnalysisType.AUDIO, null, SourceScore.of(pa, null));
            };
            FusionResult result = service.fuse(input);
            assertThat(result.verdict()).isNotEqualTo(Verdict.UNCERTAIN);
            assertThat(((Map<?, ?>) result.details().get("conformal")).get("predictionSet")).isNull();
        }
    }

    @Test
    void conformal_bothLabels_isUncertain() {
        FusionResult result = conformal(qhat("0.6", "0.6")).fuse(av("0.30", "0.30")); // pFake 0.51
        assertThat(result.verdict()).isEqualTo(Verdict.UNCERTAIN);
        assertThat(((Map<?, ?>) result.details().get("conformal")).get("predictionSet"))
                .isEqualTo(List.of("REAL", "FAKE"));
    }

    @Test
    void conformal_emptySet_isUncertain() {
        FusionResult result = conformal(qhat("0.4", "0.4")).fuse(av("0.30", "0.30")); // pFake 0.51
        assertThat(result.verdict()).isEqualTo(Verdict.UNCERTAIN);
        assertThat(((Map<?, ?>) result.details().get("conformal")).get("predictionSet")).isEqualTo(List.of());
    }

    @Test
    void conformal_singleton() {
        FusionService service = conformal(qhat("0.5", "0.5"));
        FusionResult fake = service.fuse(av("0.90", "0.10")); // pFake 0.91
        assertThat(fake.verdict()).isEqualTo(Verdict.FAKE);
        assertThat(((Map<?, ?>) fake.details().get("conformal")).get("predictionSet")).isEqualTo(List.of("FAKE"));
        FusionResult real = service.fuse(av("0.05", "0.05")); // pFake 0.0975
        assertThat(real.verdict()).isEqualTo(Verdict.REAL);
        Map<?, ?> conformal = (Map<?, ?>) real.details().get("conformal");
        assertThat(conformal.get("enabled")).isEqualTo(true);
        assertDecimal(conformal.get("qhatReal"), "0.5");
    }

    @Test
    void conformalUsesTheThresholdsOfTheSelectedBucket() {
        Map<ConformalBucket, FusionProperties.QHat> buckets = new EnumMap<>(ConformalBucket.class);
        for (ConformalBucket bucket : ConformalBucket.values()) {
            buckets.put(bucket, qhat("0.5", "0.5"));
        }
        buckets.put(ConformalBucket.VIDEO_ONLY_LOW, qhat("0.9", "0.9"));
        FusionService service = conformal(buckets);
        Map<String, Object> noFace = Map.of("reliability", Map.of("face_found", false));

        FusionResult low = service.fuse(new FusionInput(AnalysisType.VIDEO,
                SourceScore.of(new BigDecimal("0.3"), noFace), null));
        assertThat(low.verdict()).isEqualTo(Verdict.UNCERTAIN);
        FusionResult normal = service.fuse(new FusionInput(AnalysisType.VIDEO,
                SourceScore.of(new BigDecimal("0.3"), null), null));
        assertThat(normal.verdict()).isEqualTo(Verdict.REAL);
    }

    @Test
    void bucketSelection() {
        assertThat(bucket(av("0.2", "0.2"))).isEqualTo("AV_NORMAL");
        assertThat(bucket(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.2"), Map.of("reliability", Map.of("face_found", false))),
                SourceScore.of(new BigDecimal("0.2"), null)))).isEqualTo("AV_LOW");
        assertThat(bucket(new FusionInput(AnalysisType.FULL, SourceScore.of(new BigDecimal("0.2"), null),
                SourceScore.of(new BigDecimal("0.2"), Map.of("benignProcessing",
                        Map.of("score", 0.9, "detected", true)))))).isEqualTo("AV_LOW");
        assertThat(bucket(new FusionInput(AnalysisType.FULL, SourceScore.of(new BigDecimal("0.2"), null), null)))
                .isEqualTo("VIDEO_ONLY_NORMAL");
        assertThat(bucket(new FusionInput(AnalysisType.VIDEO, SourceScore.of(new BigDecimal("0.2"),
                Map.of("reliability", Map.of("face_found", false))), null))).isEqualTo("VIDEO_ONLY_LOW");
        assertThat(bucket(new FusionInput(AnalysisType.AUDIO, null, SourceScore.of(new BigDecimal("0.2"), null))))
                .isEqualTo("AUDIO_ONLY_NORMAL");
        assertThat(bucket(new FusionInput(AnalysisType.VIDEO, SourceScore.of(new BigDecimal("0.2"),
                Map.of("reliability", Map.of("face_found", true))), null))).isEqualTo("VIDEO_ONLY_NORMAL");
    }

    @Test
    void avSyncCannotConvictAlone() {
        FusionService guarded = new FusionService(props(FusionStrategy.FOUR_STATE, "0.5", 0.0,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                new FusionProperties.Corroboration(true, 0.8), FusionProperties.Modality.defaults()));
        Map<String, Object> desync = Map.of("avSync", Map.of("score", 0.97, "windows", 6));

        FusionResult alone = guarded.fuse(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.2"), desync), SourceScore.of(new BigDecimal("0.2"), null)));
        assertThat(alone.verdict()).isEqualTo(Verdict.UNCERTAIN);
        Map<?, ?> corroboration = (Map<?, ?>) alone.details().get("corroboration");
        assertThat(corroboration.get("avSyncApplied")).isEqualTo(true);
        assertThat(corroboration.get("guardTriggered")).isEqualTo(true);

        FusionResult weak = guarded.fuse(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.2"), Map.of("avSync", Map.of("score", 0.5))),
                SourceScore.of(new BigDecimal("0.2"), null)));
        assertThat(weak.verdict()).isEqualTo(Verdict.REAL);
        assertThat(((Map<?, ?>) weak.details().get("corroboration")).get("avSyncApplied")).isEqualTo(false);

        // Off by default: the same evidence leaves the verdict alone.
        assertThat(fourState.fuse(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.2"), desync), SourceScore.of(new BigDecimal("0.2"), null)))
                .verdict()).isEqualTo(Verdict.REAL);
    }

    @Test
    void avSyncNeedsAModalityAboveThresholdToCorroborate() {
        FusionService guarded = new FusionService(props(FusionStrategy.LINEAR_V1, "0.5", 0.0,
                FusionProperties.Delta.zero(), FusionProperties.Conformal.disabled(),
                new FusionProperties.Corroboration(true, 0.8), FusionProperties.Modality.defaults()));
        FusionResult result = guarded.fuse(new FusionInput(AnalysisType.FULL,
                SourceScore.of(new BigDecimal("0.1"), null),
                SourceScore.of(new BigDecimal("0.6"), Map.of("avSync", Map.of("score", 0.9)))));
        assertThat(result.verdict()).isEqualTo(Verdict.FAKE); // linear 0.30 alone would be REAL
        assertThat(((Map<?, ?>) result.details().get("corroboration")).get("guardTriggered")).isEqualTo(false);
    }

    @Test
    void detailsCarryTheDocumentedShape() {
        Map<String, Object> details = linear.fuse(av("0.05", "0.96")).details();
        assertThat(details).containsKeys("version", "configVersion", "appliedStrategy", "basis", "inputs",
                "params", "states", "pFake", "linearProb", "decisionThreshold", "conformal", "corroboration",
                "reliability");
        assertThat(details).containsEntry("version", "fusion-4state-v1")
                .containsEntry("configVersion", "uncalibrated-2026-12")
                .containsEntry("basis", "AV");
        Map<?, ?> conformal = (Map<?, ?>) details.get("conformal");
        assertThat(conformal.get("enabled")).isEqualTo(false);
        assertThat(conformal.get("bucket")).isEqualTo("AV_NORMAL");
        assertThat(conformal.get("qhatReal")).isNull();
        Map<?, ?> params = (Map<?, ?>) details.get("params");
        assertThat(params.get("gate")).isEqualTo(0.0);
        Map<?, ?> inputs = (Map<?, ?>) details.get("inputs");
        assertDecimal(inputs.get("videoLogit"), "-2.9444");
        assertDecimal(inputs.get("audioLogit"), "3.1781");
    }

    @Test
    void inputFromAnalysisMarginalizesNotApplicableAudio() {
        Analysis full = Analysis.builder().type(AnalysisType.FULL).videoProb(new BigDecimal("0.8000"))
                .audioDetails(AudioApplicability.notApplicable("NO_SPEECH", "none")).build();
        FusionInput input = FusionInput.of(full);
        assertThat(input.basis()).isEqualTo(FusionBasis.VIDEO_ONLY);
        assertThat(input.audio()).isNull();

        Analysis both = Analysis.builder().type(AnalysisType.FULL).videoProb(new BigDecimal("0.1"))
                .videoDetails(Map.of("rawLogit", 1.5, "reliability", Map.of("face_found", true)))
                .audioProb(new BigDecimal("0.2")).build();
        FusionInput av = FusionInput.of(both);
        assertThat(av.basis()).isEqualTo(FusionBasis.AV);
        assertThat(av.video().rawLogit()).isEqualTo(1.5);
        assertThat(av.faceFound()).isTrue();
    }

    static Stream<Arguments> fixtureCases() throws Exception {
        Map<String, Object> fixture = fixture();
        @SuppressWarnings("unchecked")
        List<Map<String, Object>> cases = (List<Map<String, Object>>) fixture.get("cases");
        return cases.stream().flatMap(c -> Stream.of(FusionStrategy.values())
                .map(strategy -> Arguments.of(c.get("label"), strategy, c)));
    }

    @ParameterizedTest(name = "{0} {1}")
    @MethodSource("fixtureCases")
    @SuppressWarnings("unchecked")
    void sharedFixture(String label, FusionStrategy strategy, Map<String, Object> c) throws Exception {
        Map<String, Object> fixture = fixture();
        FusionProperties.Conformal conformal = Boolean.TRUE.equals(c.get("conformal"))
                ? new FusionProperties.Conformal(true, qhats((Map<String, Map<String, Object>>) fixture.get("conformalBuckets")))
                : FusionProperties.Conformal.disabled();
        FusionService service = new FusionService(props(strategy, fixture.get("decisionThreshold").toString(), 0.0,
                FusionProperties.Delta.zero(), conformal, FusionProperties.Corroboration.disabled(),
                FusionProperties.Modality.defaults()));

        Analysis analysis = Analysis.builder().type(AnalysisType.valueOf((String) c.get("type")))
                .videoProb(prob(c.get("videoProb"))).audioProb(prob(c.get("audioProb")))
                .videoDetails((Map<String, Object>) c.get("videoDetails"))
                .audioDetails(c.get("audioNotApplicable") instanceof String reason
                        ? AudioApplicability.notApplicable(reason, "fixture") : null)
                .build();
        FusionResult result = service.fuse(FusionInput.of(analysis));

        Map<String, Object> expected = (Map<String, Object>) c.get("expected");
        Map<String, Object> applied = (Map<String, Object>) expected.get(
                strategy == FusionStrategy.LINEAR_V1 ? "linearV1" : "fourState");
        assertThat(result.verdict().name()).isEqualTo(applied.get("verdict"));
        assertDecimal(result.confidence(), applied.get("confidence").toString());
        assertThat(result.details()).containsEntry("basis", expected.get("basis"))
                .containsEntry("appliedStrategy", strategy.name())
                .containsEntry("configVersion", fixture.get("configVersion"))
                .containsEntry("version", fixture.get("contract"));
        assertDecimal(result.details().get("pFake"), expected.get("pFake").toString());
        assertDecimal(result.details().get("linearProb"), expected.get("linearProb").toString());
        Map<?, ?> states = (Map<?, ?>) result.details().get("states");
        ((Map<String, Object>) expected.get("states")).forEach((key, value) ->
                assertDecimal(states.get(key), value.toString()));
        Map<?, ?> conformalDetails = (Map<?, ?>) result.details().get("conformal");
        assertThat(conformalDetails.get("bucket")).isEqualTo(expected.get("bucket"));
        assertThat(conformalDetails.get("predictionSet")).isEqualTo(applied.get("predictionSet"));
        if (expected.containsKey("faceFound")) {
            assertThat(((Map<?, ?>) result.details().get("reliability")).get("faceFound"))
                    .isEqualTo(expected.get("faceFound"));
        }
    }

    private static Map<String, Object> fixture() throws Exception {
        try (InputStream input = FusionServiceTest.class.getResourceAsStream("/contracts/fusion-v1-results.json")) {
            return JSON.readValue(input, new TypeReference<>() {});
        }
    }

    private static Map<String, FusionProperties.QHat> qhats(Map<String, Map<String, Object>> raw) {
        Map<String, FusionProperties.QHat> out = new LinkedHashMap<>();
        raw.forEach((key, value) -> out.put(key, qhat(value.get("qhatReal").toString(), value.get("qhatFake").toString())));
        return out;
    }

    private static @Nullable BigDecimal prob(@Nullable Object value) {
        return value == null ? null : new BigDecimal(value.toString());
    }

    private static double fake(double[] p) {
        return p[1] + p[2] + p[3];
    }

    private String bucket(FusionInput input) {
        return (String) ((Map<?, ?>) linear.fuse(input).details().get("conformal")).get("bucket");
    }

    private static FusionService conformal(FusionProperties.QHat qhat) {
        Map<ConformalBucket, FusionProperties.QHat> buckets = new EnumMap<>(ConformalBucket.class);
        for (ConformalBucket bucket : ConformalBucket.values()) {
            buckets.put(bucket, qhat);
        }
        return conformal(buckets);
    }

    private static FusionService conformal(Map<ConformalBucket, FusionProperties.QHat> buckets) {
        Map<String, FusionProperties.QHat> named = new LinkedHashMap<>();
        buckets.forEach((bucket, qhat) -> named.put(bucket.name().toLowerCase().replace('_', '-'), qhat));
        return new FusionService(props(FusionStrategy.FOUR_STATE, "0.5", 0.0, FusionProperties.Delta.zero(),
                new FusionProperties.Conformal(true, named), FusionProperties.Corroboration.disabled(),
                FusionProperties.Modality.defaults()));
    }

    private static FusionProperties.QHat qhat(String real, String fake) {
        return new FusionProperties.QHat(new BigDecimal(real), new BigDecimal(fake));
    }

    private static FusionProperties props(FusionStrategy strategy, String threshold, double gamma,
            FusionProperties.Delta delta, FusionProperties.Conformal conformal,
            FusionProperties.Corroboration corroboration, FusionProperties.Modality modality) {
        return new FusionProperties(strategy, "uncalibrated-2026-12", new BigDecimal(threshold), 1.0e-4,
                modality, modality, gamma, delta, FusionProperties.Marginal.zero(), conformal, corroboration);
    }

    private static FusionInput av(String video, String audio) {
        return av(new BigDecimal(video), new BigDecimal(audio));
    }

    private static FusionInput av(BigDecimal video, BigDecimal audio) {
        return new FusionInput(AnalysisType.FULL, SourceScore.of(video, null), SourceScore.of(audio, null));
    }

    private static BigDecimal decimal(Object value) {
        return new BigDecimal(value.toString());
    }

    private static void assertDecimal(Object actual, String expected) {
        assertThat(actual).isNotNull();
        assertThat(decimal(actual)).isEqualByComparingTo(expected);
    }
}
