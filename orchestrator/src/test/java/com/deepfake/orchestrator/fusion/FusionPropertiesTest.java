package com.deepfake.orchestrator.fusion;

import static org.assertj.core.api.Assertions.assertThat;

import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.test.context.ConfigDataApplicationContextInitializer;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;

/** fusion.* binds to the documented defaults and fails fast on values that would silently change verdicts. */
class FusionPropertiesTest {

    private final ApplicationContextRunner runner = new ApplicationContextRunner()
            .withUserConfiguration(FusionConfig.class);

    @Test
    void defaultsMatchFactory() {
        runner.run(context -> {
            assertThat(context).hasNotFailed();
            assertThat(context.getBean(FusionProperties.class)).isEqualTo(FusionProperties.defaults());
            assertThat(context.getBean(FusionService.class).properties().strategy()).isEqualTo(FusionStrategy.FOUR_STATE);
        });
    }

    @Test
    void applicationYamlBindsToFourStateDefaults() {
        runner.withInitializer(new ConfigDataApplicationContextInitializer()).run(context -> {
            assertThat(context).hasNotFailed();
            assertThat(context.getBean(FusionProperties.class)).isEqualTo(FusionProperties.defaults());
        });
    }

    // Rollback is a single env var: FUSION_STRATEGY=linear-v1 through application.yaml, no code change.
    @Test
    void fusionStrategyEnvVarRollsBackToLinearV1() {
        runner.withInitializer(new ConfigDataApplicationContextInitializer())
                .withSystemProperties("FUSION_STRATEGY=linear-v1").run(context -> {
                    assertThat(context).hasNotFailed();
                    assertThat(context.getBean(FusionProperties.class))
                            .isEqualTo(FusionProperties.defaults().withStrategy(FusionStrategy.LINEAR_V1));
                });
    }

    @Test
    void strategyAndOverridesBindFromRelaxedNames() {
        runner.withPropertyValues("fusion.strategy=four-state", "fusion.decision-threshold=0.6",
                "fusion.video.use-raw-logit=true", "fusion.delta.fv-fa=0.25",
                "fusion.marginal.audio-only-bias=-0.1").run(context -> {
            assertThat(context).hasNotFailed();
            FusionProperties props = context.getBean(FusionProperties.class);
            assertThat(props.strategy()).isEqualTo(FusionStrategy.FOUR_STATE);
            assertThat(props.decisionThreshold()).isEqualByComparingTo("0.6");
            assertThat(props.video().useRawLogit()).isTrue();
            assertThat(props.audio().useRawLogit()).isFalse();
            assertThat(props.delta().fvFa()).isEqualTo(0.25);
            assertThat(props.marginal().audioOnlyBias()).isEqualTo(-0.1);
        });
    }

    @ParameterizedTest
    @ValueSource(strings = {
            "fusion.video.temperature=0",
            "fusion.audio.temperature=-1",
            "fusion.video.temperature=NaN",
            "fusion.audio.bias=Infinity",
            "fusion.decision-threshold=0",
            "fusion.decision-threshold=1",
            "fusion.decision-threshold=1.5",
            "fusion.prob-epsilon=0",
            "fusion.prob-epsilon=1e-20",
            "fusion.prob-epsilon=0.02",
            "fusion.gamma=NaN",
            "fusion.delta.rv-ra=Infinity",
            "fusion.conformal.enabled=true",
            "fusion.conformal.buckets.unknown.qhat-real=0.5",
            "fusion.conformal.buckets.av-normal.qhat-real=1.5",
            "fusion.corroboration.av-sync-uncertain-above=2",
            "fusion.strategy=weighted"})
    void invalidValuesStopStartup(String property) {
        List<String> properties = new ArrayList<>(List.of(property));
        if (property.startsWith("fusion.conformal.buckets.av-normal")) {
            properties.add("fusion.conformal.buckets.av-normal.qhat-fake=0.5");
        }
        runner.withPropertyValues(properties.toArray(String[]::new))
                .run(context -> assertThat(context).hasFailed());
    }

    @Test
    void conformalNeedsAllSixBuckets() {
        List<String> five = bucketProperties();
        five.removeIf(p -> p.contains("audio-only-low"));
        five.add("fusion.conformal.enabled=true");
        runner.withPropertyValues(five.toArray(String[]::new)).run(context -> assertThat(context).hasFailed());

        List<String> six = bucketProperties();
        six.add("fusion.conformal.enabled=true");
        runner.withPropertyValues(six.toArray(String[]::new)).run(context -> {
            assertThat(context).hasNotFailed();
            FusionProperties.Conformal conformal = context.getBean(FusionProperties.class).conformal();
            assertThat(conformal.enabled()).isTrue();
            assertThat(conformal.qhat(ConformalBucket.AV_LOW).qhatFake()).isEqualByComparingTo(new BigDecimal("0.64"));
        });
    }

    @Test
    void bucketsMayBeConfiguredWhileDisabled() {
        runner.withPropertyValues(bucketProperties().toArray(String[]::new)).run(context -> {
            assertThat(context).hasNotFailed();
            assertThat(context.getBean(FusionProperties.class).conformal().enabled()).isFalse();
        });
    }

    private static List<String> bucketProperties() {
        List<String> properties = new ArrayList<>();
        for (String bucket : List.of("av-normal", "av-low", "video-only-normal", "video-only-low",
                "audio-only-normal", "audio-only-low")) {
            properties.add("fusion.conformal.buckets." + bucket + ".qhat-real=0.71");
            properties.add("fusion.conformal.buckets." + bucket + ".qhat-fake=0.64");
        }
        return properties;
    }
}
