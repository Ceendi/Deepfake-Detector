package com.deepfake.orchestrator.fusion;

/**
 * Gate weight {@code g in [0, 1]} scaling the joint-state offsets {@code delta}. It may depend only on
 * input reliability, never on the modality scores, so {@code pFake} stays monotone in both of them.
 */
public sealed interface ReliabilityGate permits ReliabilityGate.ZeroGate {

    double weight(FusionInput input);

    /** Uncalibrated deployments: the offsets are off. TODO(fusion): learned gate from reliability. */
    record ZeroGate() implements ReliabilityGate {
        @Override
        public double weight(FusionInput input) {
            return 0.0;
        }
    }
}
