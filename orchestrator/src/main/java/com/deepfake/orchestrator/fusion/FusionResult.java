package com.deepfake.orchestrator.fusion;

import java.math.BigDecimal;
import java.util.Map;

/** Applied verdict and confidence plus the diagnostic {@code fusionDetails} written by the terminal CAS. */
public record FusionResult(Verdict verdict, BigDecimal confidence, Map<String, Object> details) {
}
