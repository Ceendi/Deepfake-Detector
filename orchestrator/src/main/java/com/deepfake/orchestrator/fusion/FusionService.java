package com.deepfake.orchestrator.fusion;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import org.jspecify.annotations.Nullable;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

/**
 * Four-state audio-visual fusion (docs/contracts/fusion-contract.md, docs/adr/0002-four-state-fusion.md).
 * A pure function of its input and configuration: no I/O, deterministic, safe to call inside the
 * terminal CAS transaction. Both the legacy linear score and the four-state {@code pFake} are always
 * computed; {@link FusionProperties#strategy()} only picks which one decides the verdict.
 */
@Service
public class FusionService {

    public static final String VERSION = "fusion-4state-v1";

    // Legacy aggregation kept bit-for-bit for LINEAR_V1 (and as the shadow score under FOUR_STATE).
    private static final BigDecimal W_VIDEO = new BigDecimal("0.6");
    private static final BigDecimal W_AUDIO = new BigDecimal("0.4");
    private static final BigDecimal HALF = new BigDecimal("0.5");
    private static final BigDecimal TWO = new BigDecimal("2");
    private static final int SCALE = 4; // DECIMAL(5,4) in the database and 4 decimals on the wire

    private final FusionProperties props;
    private final ReliabilityGate gate;

    @Autowired
    public FusionService(FusionProperties props) {
        this(props, new ReliabilityGate.ZeroGate());
    }

    FusionService(FusionProperties props, ReliabilityGate gate) {
        this.props = props;
        this.gate = gate;
    }

    public FusionProperties properties() {
        return props;
    }

    public FusionResult fuse(FusionInput input) {
        FusionBasis basis = input.basis();
        SourceScore video = input.video();
        SourceScore audio = input.audio();
        double g = clampUnit(gate.weight(input));

        Logit vLogit = video == null ? null : logit(video, props.video());
        Logit aLogit = audio == null ? null : logit(audio, props.audio());
        // Zero offsets make the gate irrelevant, so default parameters take the exact decimal path.
        boolean exact = props.isUncalibratedIdentity()
                && (vLogit == null || !vLogit.raw()) && (aLogit == null || !aLogit.raw());

        States states = switch (basis) {
            case AV -> exact ? exactJoint(video.prob(), audio.prob())
                    : joint(vLogit.scaled(), aLogit.scaled(), props.gamma(), props.delta(), g);
            case VIDEO_ONLY -> exact && props.marginal().videoOnlyBias() == 0.0
                    ? States.videoOnly(video.prob(), video.prob())
                    : States.videoOnly(sigmoid(vLogit.scaled() + props.marginal().videoOnlyBias()));
            case AUDIO_ONLY -> exact && props.marginal().audioOnlyBias() == 0.0
                    ? States.audioOnly(audio.prob(), audio.prob())
                    : States.audioOnly(sigmoid(aLogit.scaled() + props.marginal().audioOnlyBias()));
        };
        BigDecimal pFake = states.pFake();
        BigDecimal linearProb = linear(video == null ? null : video.prob(), audio == null ? null : audio.prob());
        // Decide verdict, conformal set and confidence on full precision; round only for persisted details.
        BigDecimal applied = props.strategy() == FusionStrategy.LINEAR_V1 ? linearProb : states.pFakeExact();

        ConformalBucket bucket = ConformalBucket.of(basis, input.lowReliability());
        FusionProperties.QHat qhat = props.conformal().enabled() ? props.conformal().qhat(bucket) : null;
        List<String> predictionSet = null;
        Verdict verdict;
        if (qhat != null) {
            predictionSet = predictionSet(applied, qhat);
            verdict = predictionSet.size() == 1 ? Verdict.valueOf(predictionSet.getFirst()) : Verdict.UNCERTAIN;
        } else {
            verdict = applied.compareTo(props.decisionThreshold()) > 0 ? Verdict.FAKE : Verdict.REAL;
        }

        // av_sync may only tip a decision when one modality independently exceeds the threshold.
        boolean avSyncApplied = false;
        boolean guardTriggered = false;
        Double avSync = input.avSyncScore();
        if (props.corroboration().avSyncEnabled() && avSync != null
                && avSync > props.corroboration().avSyncUncertainAbove() && verdict != Verdict.FAKE) {
            avSyncApplied = true;
            if (exceeds(video) || exceeds(audio)) {
                verdict = Verdict.FAKE;
            } else {
                verdict = Verdict.UNCERTAIN;
                guardTriggered = true;
            }
        }

        BigDecimal rawConfidence = applied.subtract(HALF).abs().multiply(TWO);
        BigDecimal confidence = props.strategy() == FusionStrategy.LINEAR_V1
                || (exact && basis != FusionBasis.AV) ? rawConfidence : round(rawConfidence);

        Map<String, Object> details = new LinkedHashMap<>();
        details.put("version", VERSION);
        details.put("configVersion", props.configVersion());
        details.put("appliedStrategy", props.strategy().name());
        details.put("basis", basis.name());
        details.put("inputs", inputs(vLogit, aLogit));
        details.put("params", params(g));
        details.put("states", states.toMap());
        details.put("pFake", pFake);
        details.put("linearProb", linearProb);
        details.put("decisionThreshold", props.decisionThreshold());
        Map<String, Object> conformal = new LinkedHashMap<>();
        conformal.put("enabled", props.conformal().enabled());
        conformal.put("bucket", bucket.name());
        conformal.put("qhatReal", qhat == null ? null : qhat.qhatReal());
        conformal.put("qhatFake", qhat == null ? null : qhat.qhatFake());
        conformal.put("predictionSet", predictionSet);
        details.put("conformal", conformal);
        Map<String, Object> corroboration = new LinkedHashMap<>();
        corroboration.put("avSyncApplied", avSyncApplied);
        corroboration.put("guardTriggered", guardTriggered);
        details.put("corroboration", corroboration);
        Map<String, Object> reliability = new LinkedHashMap<>();
        reliability.put("faceFound", input.faceFound());
        reliability.put("benignProcessing", (video != null && video.benignProcessingDetected())
                || (audio != null && audio.benignProcessingDetected()));
        details.put("reliability", reliability);
        return new FusionResult(verdict, confidence, details);
    }

    private boolean exceeds(@Nullable SourceScore source) {
        return source != null && source.prob().compareTo(props.decisionThreshold()) > 0;
    }

    // C(x) = { y : 1 - p(y|x) <= qhat_y } with p(FAKE) = applied, p(REAL) = 1 - applied.
    private static List<String> predictionSet(BigDecimal applied, FusionProperties.QHat qhat) {
        List<String> set = new ArrayList<>(2);
        if (applied.compareTo(qhat.qhatReal()) <= 0) {
            set.add(Verdict.REAL.name());
        }
        if (BigDecimal.ONE.subtract(applied).compareTo(qhat.qhatFake()) <= 0) {
            set.add(Verdict.FAKE.name());
        }
        return set;
    }

    /** Legacy 0.6 video + 0.4 audio; a single source is used as-is. */
    static BigDecimal linear(@Nullable BigDecimal videoProb, @Nullable BigDecimal audioProb) {
        if (videoProb == null) return audioProb;
        if (audioProb == null) return videoProb;
        return videoProb.multiply(W_VIDEO).add(audioProb.multiply(W_AUDIO));
    }

    private Logit logit(SourceScore source, FusionProperties.Modality modality) {
        boolean raw = modality.useRawLogit() && source.rawLogit() != null;
        double l = raw ? source.rawLogit() : logit(source.prob().doubleValue(), props.probEpsilon());
        return new Logit(l, l / modality.temperature() + modality.bias(), raw);
    }

    static double logit(double p, double epsilon) {
        double clamped = Math.min(Math.max(p, epsilon), 1.0 - epsilon);
        return Math.log(clamped) - Math.log1p(-clamped);
    }

    static double sigmoid(double x) {
        if (x >= 0) {
            return 1.0 / (1.0 + Math.exp(-x));
        }
        double e = Math.exp(x);
        return e / (1.0 + e);
    }

    /**
     * Joint distribution over (video fake, audio fake) by log-sum-exp. Returns
     * {@code [P00, P10, P01, P11]} in double precision; index 1 is fake video, index 2 fake audio.
     */
    static double[] jointStates(double v, double a, double gamma, FusionProperties.Delta delta, double g) {
        double z00 = g * delta.rvRa();
        double z10 = v + g * delta.fvRa();
        double z01 = a + g * delta.rvFa();
        double z11 = v + a + gamma + g * delta.fvFa();
        double m = Math.max(Math.max(z00, z10), Math.max(z01, z11));
        double e00 = Math.exp(z00 - m);
        double e10 = Math.exp(z10 - m);
        double e01 = Math.exp(z01 - m);
        double e11 = Math.exp(z11 - m);
        double sum = e00 + e10 + e01 + e11;
        return new double[] {e00 / sum, e10 / sum, e01 / sum, e11 / sum};
    }

    private static States joint(double v, double a, double gamma, FusionProperties.Delta delta, double g) {
        double[] p = jointStates(v, a, gamma, delta, g);
        // Sum the fake states directly: 1 - P00 cancels catastrophically when P00 is close to 1.
        double pFake = p[1] + p[2] + p[3];
        return new States(dec(p[0]), dec(p[1]), dec(p[2]), dec(p[3]), dec(pFake), BigDecimal.valueOf(pFake));
    }

    // Uncalibrated defaults factorize: P(i,j) = P_v(i) P_a(j), so pFake is the exact noisy-OR.
    private static States exactJoint(BigDecimal pv, BigDecimal pa) {
        BigDecimal rv = BigDecimal.ONE.subtract(pv);
        BigDecimal ra = BigDecimal.ONE.subtract(pa);
        BigDecimal p00 = rv.multiply(ra);
        BigDecimal exactFake = BigDecimal.ONE.subtract(p00);
        return new States(round(p00), round(pv.multiply(ra)), round(rv.multiply(pa)), round(pv.multiply(pa)),
                round(exactFake), exactFake);
    }

    private Map<String, Object> inputs(@Nullable Logit v, @Nullable Logit a) {
        Map<String, Object> inputs = new LinkedHashMap<>();
        inputs.put("videoLogit", v == null ? null : dec(v.value()));
        inputs.put("audioLogit", a == null ? null : dec(a.value()));
        boolean anyRaw = (v != null && v.raw()) || (a != null && a.raw());
        boolean allRaw = (v == null || v.raw()) && (a == null || a.raw());
        inputs.put("logitSource", !anyRaw ? "PROB_FAKE" : allRaw ? "RAW_LOGIT" : "MIXED");
        return inputs;
    }

    private Map<String, Object> params(double g) {
        Map<String, Object> params = new LinkedHashMap<>();
        params.put("tVideo", props.video().temperature());
        params.put("tAudio", props.audio().temperature());
        params.put("bVideo", props.video().bias());
        params.put("bAudio", props.audio().bias());
        params.put("gamma", props.gamma());
        Map<String, Object> delta = new LinkedHashMap<>();
        delta.put("rvRa", props.delta().rvRa());
        delta.put("fvRa", props.delta().fvRa());
        delta.put("rvFa", props.delta().rvFa());
        delta.put("fvFa", props.delta().fvFa());
        params.put("delta", delta);
        params.put("gate", g);
        params.put("videoOnlyBias", props.marginal().videoOnlyBias());
        params.put("audioOnlyBias", props.marginal().audioOnlyBias());
        return params;
    }

    private static double clampUnit(double g) {
        if (!Double.isFinite(g)) {
            return 0.0;
        }
        return Math.min(Math.max(g, 0.0), 1.0);
    }

    private static BigDecimal dec(double value) {
        return round(BigDecimal.valueOf(value));
    }

    private static BigDecimal round(BigDecimal value) {
        return value.setScale(SCALE, RoundingMode.HALF_UP);
    }

    private record Logit(double value, double scaled, boolean raw) {
    }

    private record States(@Nullable BigDecimal pRvRa, @Nullable BigDecimal pFvRa, @Nullable BigDecimal pRvFa,
            @Nullable BigDecimal pFvFa, @Nullable BigDecimal pRv, @Nullable BigDecimal pFv,
            @Nullable BigDecimal pRa, @Nullable BigDecimal pFa, BigDecimal pFake, BigDecimal pFakeExact) {

        States(BigDecimal p00, BigDecimal p10, BigDecimal p01, BigDecimal p11, BigDecimal pFake,
                BigDecimal pFakeExact) {
            this(p00, p10, p01, p11, null, null, null, null, pFake, pFakeExact);
        }

        static States videoOnly(BigDecimal pFake, BigDecimal pFakeExact) {
            return new States(null, null, null, null, BigDecimal.ONE.subtract(pFake), pFake, null, null,
                    pFake, pFakeExact);
        }

        static States videoOnly(double pFake) {
            return videoOnly(dec(pFake), BigDecimal.valueOf(pFake));
        }

        static States audioOnly(BigDecimal pFake, BigDecimal pFakeExact) {
            return new States(null, null, null, null, null, null, BigDecimal.ONE.subtract(pFake), pFake,
                    pFake, pFakeExact);
        }

        static States audioOnly(double pFake) {
            return audioOnly(dec(pFake), BigDecimal.valueOf(pFake));
        }

        Map<String, Object> toMap() {
            Map<String, Object> map = new LinkedHashMap<>();
            map.put("pRvRa", pRvRa);
            map.put("pFvRa", pFvRa);
            map.put("pRvFa", pRvFa);
            map.put("pFvFa", pFvFa);
            map.put("pRv", pRv);
            map.put("pFv", pFv);
            map.put("pRa", pRa);
            map.put("pFa", pFa);
            return map;
        }
    }
}
