package com.deepfake.orchestrator.fusion;

import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;

/** Binds and validates {@code fusion.*} at startup; imported by AnalysisService so slices get it too. */
@Configuration(proxyBeanMethods = false)
@EnableConfigurationProperties(FusionProperties.class)
@Import(FusionService.class)
public class FusionConfig {
}
