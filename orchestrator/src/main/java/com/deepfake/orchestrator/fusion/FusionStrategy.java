package com.deepfake.orchestrator.fusion;

/**
 * Which score decides the verdict. Both are always computed and persisted in {@code fusionDetails};
 * {@code LINEAR_V1} keeps the legacy weighted average as the applied score (shadow mode).
 */
public enum FusionStrategy {
    LINEAR_V1, FOUR_STATE
}
