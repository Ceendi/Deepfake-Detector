package com.deepfake.orchestrator.fusion;

/** Mondrian conformal bucket: fusion basis x input reliability (docs/contracts/fusion-contract.md). */
public enum ConformalBucket {
    AV_NORMAL, AV_LOW, VIDEO_ONLY_NORMAL, VIDEO_ONLY_LOW, AUDIO_ONLY_NORMAL, AUDIO_ONLY_LOW;

    public static ConformalBucket of(FusionBasis basis, boolean lowReliability) {
        return valueOf(basis.name() + (lowReliability ? "_LOW" : "_NORMAL"));
    }

    /** Accepts {@code av-normal}, {@code av_normal} and {@code AV_NORMAL} as configuration keys. */
    static ConformalBucket fromKey(String key) {
        try {
            return valueOf(key.trim().toUpperCase(java.util.Locale.ROOT).replace('-', '_'));
        } catch (IllegalArgumentException unknown) {
            throw new IllegalArgumentException("Unknown fusion.conformal.buckets key: " + key, unknown);
        }
    }
}
