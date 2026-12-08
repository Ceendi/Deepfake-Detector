# Fusion contract

## Status

This contract defines:

1. the optional **evidence fields** detectors may add to `analysis.results` `result`
   (see [AMQP Message Contracts](./amqp-messages.md#result--detector--orchestrator)). The
   Orchestrator validates them and persists them in the per-source REST details
   (`details.video` / `details.audio`);
2. the Orchestrator's **four-state fusion** of the accepted source scores and its REST view,
   `fusionDetails` (see [ADR-0002](../adr/0002-four-state-fusion.md)).

Four-state fusion decides the verdict by default (`fusion.strategy=four-state`): with the
uncalibrated defaults a two-source FULL analysis uses the noisy-OR `1 - (1 - p_v)(1 - p_a)`, and a
single source keeps its own score. The legacy `0.6·video + 0.4·audio` score is still computed and
stored next to it. Rollback needs no code change: `FUSION_STRATEGY=linear-v1` makes the legacy
score decide again (shadow mode). Conformal `UNCERTAIN` and the `av_sync` guard are implemented
but disabled.

No queue, exchange, routing key, queue argument or broker permission changes. Detectors may
start sending the evidence fields at any time; older Orchestrators ignore them.

## Compatibility rules

- **Consumers must tolerate absence of every new field.** Each field is optional, may be
  sent by one detector only and may be added later by the other. JSON `null` means absent.
- For valid RFC 8259 JSON payloads that pass AMQP deserialization, an invalid optional field
  is **dropped** and logged at `WARN`. It never makes the result invalid, never sends it to
  `analysis.results.dlq` and never fails the analysis: `prob_fake` remains the authoritative
  score. Unparseable JSON (such as bare `NaN`/`Infinity` tokens or numbers exceeding parser
  limits) is rejected earlier by the AMQP message converter before extraction.
- Numbers must be finite JSON numbers. Numeric strings (`"2.31"`), booleans and numbers that
  overflow to infinity (e.g. `1e400`) are invalid (detectors serialize with `allow_nan=False`).
- Legacy `verdict` stays binary `FAKE | REAL`; `modality_verdict` is a separate field.

## Fields

```json
"result": {
  "prob_fake": 0.87, "verdict": "FAKE", "confidence": 0.74, "model_version": "…",
  "gradcam_keys": [], "metadata": {},

  "raw_logit": 2.31,
  "reliability": { "face_found": true, "face_size_px": 182, "laplacian_blur": 143.2,
                   "est_bitrate_crf": 23, "face_track_count": 1, "clip_duration_s": 29.9,
                   "stall_ood_dist": 0.41 },
  "benign_processing": { "score": 0.12, "detected": false },
  "av_sync": { "score": 0.08, "residual_offset_ms": 40, "windows": 6 },
  "modality_verdict": "REAL"
}
```

| AMQP field | REST key | Type | Validation (invalid → field dropped + `WARN`) |
|---|---|---|---|
| `raw_logit` | `rawLogit` | finite number | non-number or non-finite |
| `reliability` | `reliability` | object of whitelisted keys | not an object, or more than 16 keys; unknown keys and wrong value types are dropped individually, the field is dropped when nothing valid remains |
| `benign_processing` | `benignProcessing` | `{ score: number, detected: boolean }` | missing `score` or `detected`, `score` outside `[0, 1]` or non-finite, `detected` not a boolean |
| `av_sync` | `avSync` | `{ score: number, residual_offset_ms?: number, windows?: integer }` | missing `score`, `score` outside `[0, 1]` or non-finite, non-finite `residual_offset_ms`, `windows` not a non-negative integer |
| `modality_verdict` | `modalityVerdict` | `"FAKE" \| "REAL" \| "UNCERTAIN"` | any other value (case-sensitive) |

Unknown sub-keys of `benign_processing` and `av_sync` are not persisted. Accepted numbers keep
their JSON form (integers stay integers).

### `raw_logit`

The **uncalibrated** clip-level logit, taken before any threshold shift, bias or score
mapping. Video: the temporal head output before `calibration_shift`, so `prob_fake` is in
general **not** `sigmoid(raw_logit)`. Audio: the clip logit definition belongs to the audio
detector and must be documented here before it is sent. Consumers must not derive a verdict
from `raw_logit`.

### `reliability`

Input-quality and coverage signals. Only these keys are accepted:

| Key | Type | Meaning |
|---|---|---|
| `face_found` | boolean | at least one usable face track |
| `face_size_px` | number | typical face size in pixels |
| `laplacian_blur` | number | Laplacian variance (higher = sharper) |
| `est_bitrate_crf` | number | estimated compression level (CRF-equivalent) |
| `face_track_count` | number | number of face tracks |
| `clip_duration_s` | number | analysed duration in seconds |
| `stall_ood_dist` | number | out-of-distribution distance of the input |
| `speech_ratio` | number | fraction of audio with speech |
| `snr_db` | number | signal-to-noise ratio in dB |
| `eff_bandwidth_hz` | number | effective audio bandwidth in Hz |

### `benign_processing`

Detected benign neural processing (codec, denoiser, restoration). It is **not** evidence of
forgery.

### `av_sync`

Audio-visual desynchronisation evidence after removing the global lag. It must **never**
produce `FAKE` on its own.

### `modality_verdict`

The per-source three-state verdict. `UNCERTAIN` is accepted on the wire and stored in the
source details only; it does not reach the top-level analysis verdict.

## Four-state fusion

The fusion is a pure function of the accepted source scores, the per-source details above and
the `fusion.*` configuration. It runs once per analysis, inside the terminal transition: its result
(`verdict`, `confidence`, `fusionDetails`) is written by the same conditional `UPDATE` as
`status = COMPLETED`, so only the transition winner writes it. Waiting for the second source,
idempotency, retries and recovery are unchanged.

### Inputs

For each source with an accepted score (`p` = `prob_fake`, 4 decimals):

```text
l = (use-raw-logit && rawLogit present) ? rawLogit : logit(clamp(p, eps, 1 - eps))
s = l / T + b                      (s = v for video, a for audio)
logit(p) = ln(p) - ln(1 - p),  eps = fusion.prob-epsilon = 1e-4  ->  |l| <= 9.2102
```

`use-raw-logit` defaults to `false` because `raw_logit` is not on the `prob_fake` scale until it
is calibrated. `inputs.logitSource` records `PROB_FAKE`, `RAW_LOGIT` or `MIXED`.

### Joint distribution (both sources: basis `AV`)

States `(i, j)`: `i` = video fake, `j` = audio fake.

```text
z00 = 0             + g·delta_rvRa
z10 = v             + g·delta_fvRa
z01 = a             + g·delta_rvFa
z11 = v + a + gamma + g·delta_fvFa
P(i,j) = exp(z_ij - m) / sum exp(z_kl - m),   m = max z      (log-sum-exp)
pFake  = P10 + P01 + P11 = 1 - P00
```

`g` in `[0, 1]` is a reliability gate that depends only on input reliability, never on `v` or
`a`, so `pFake` never decreases when either source score increases. The current gate is `g = 0`.

With the default parameters (`T = 1`, `b = 0`, `gamma = 0`, `delta = 0`) the distribution
factorizes and `pFake = 1 - (1 - p_v)(1 - p_a)` (noisy-OR). This case is computed exactly in
decimal arithmetic from the 4-decimal source scores.

### Missing modality (basis `VIDEO_ONLY` / `AUDIO_ONLY`)

A modality without an accepted score (VIDEO, AUDIO, or FULL whose audio is `NOT_APPLICABLE`) is
marginalized, never replaced by zero:

```text
VIDEO_ONLY: pFake = sigmoid(v + marginal.video-only-bias)
AUDIO_ONLY: pFake = sigmoid(a + marginal.audio-only-bias)
```

With default parameters `pFake` is the source `prob_fake` itself, without a float round trip, so
single-source verdicts and confidences are identical to the legacy behaviour
(`0.5000 -> REAL`, `0.5001 -> FAKE`).

### Strategy, verdict and confidence

| `fusion.strategy` | Applied score `p` |
|---|---|
| `four-state` (default) | `pFake` |
| `linear-v1` (rollback, `FUSION_STRATEGY=linear-v1`) | `linearProb`: `0.6·p_v + 0.4·p_a`, or the single source score |

Both scores are always stored. Then:

```text
conformal disabled: verdict = p > decision-threshold ? FAKE : REAL     (strictly greater)
conformal enabled:  C = { y : 1 - p(y) <= qhat[bucket][y] },  p(FAKE) = p, p(REAL) = 1 - p
                    {REAL} -> REAL, {FAKE} -> FAKE, {REAL, FAKE} or {} -> UNCERTAIN
confidence = 2·|p - 0.5|
```

`confidence` keeps its existing meaning (distance from `0.5`, stored as `DECIMAL(5,4)`), also when
`decision-threshold != 0.5` and for `UNCERTAIN`. It is not a calibrated probability.

### Conformal buckets

The bucket is always computed and stored, also when conformal is disabled:

| Basis | `NORMAL` | `LOW` |
|---|---|---|
| `AV` | `AV_NORMAL` | `AV_LOW` |
| `VIDEO_ONLY` | `VIDEO_ONLY_NORMAL` | `VIDEO_ONLY_LOW` |
| `AUDIO_ONLY` | `AUDIO_ONLY_NORMAL` | `AUDIO_ONLY_LOW` |

`LOW` means a present source reports `reliability.face_found == false` or
`benign_processing.detected == true`. A missing field is not evidence. When
`fusion.conformal.enabled=true`, all six buckets need `qhat-real` and `qhat-fake` in `[0, 1]`,
otherwise the Orchestrator does not start.

### `av_sync` corroboration guard

Disabled by default (`fusion.corroboration.av-sync-enabled=false`). When enabled and the highest
`avSync.score` of the present sources exceeds `av-sync-uncertain-above` while the verdict is not
`FAKE`, `av_sync` would tip the decision. It may do so only when at least one source score
alone exceeds `decision-threshold` (verdict becomes `FAKE`); otherwise the verdict becomes
`UNCERTAIN` and `corroboration.guardTriggered = true`. `av_sync` alone never produces `FAKE`.

## REST `fusionDetails`

`GET /api/analysis/{id}` returns `fusionDetails` (see [REST API](./rest-api.md#analysis-shape)):
`null` unless `COMPLETED` and for analyses completed before the column existed (no backfill).
Probabilities and logits are rounded to 4 decimals; `linearProb` keeps the exact legacy value and
`params` echo the configuration.

```json
"fusionDetails": {
  "version": "fusion-4state-v1",
  "configVersion": "uncalibrated-2026-12",
  "appliedStrategy": "FOUR_STATE",
  "basis": "AV",
  "inputs": { "videoLogit": -2.9444, "audioLogit": 3.1781, "logitSource": "PROB_FAKE" },
  "params": { "tVideo": 1.0, "tAudio": 1.0, "bVideo": 0.0, "bAudio": 0.0, "gamma": 0.0,
              "delta": { "rvRa": 0.0, "fvRa": 0.0, "rvFa": 0.0, "fvFa": 0.0 }, "gate": 0.0,
              "videoOnlyBias": 0.0, "audioOnlyBias": 0.0 },
  "states": { "pRvRa": 0.038, "pFvRa": 0.002, "pRvFa": 0.912, "pFvFa": 0.048,
              "pRv": null, "pFv": null, "pRa": null, "pFa": null },
  "pFake": 0.962,
  "linearProb": 0.414,
  "decisionThreshold": 0.5,
  "conformal": { "enabled": false, "bucket": "AV_NORMAL", "qhatReal": null, "qhatFake": null,
                 "predictionSet": null },
  "corroboration": { "avSyncApplied": false, "guardTriggered": false },
  "reliability": { "faceFound": null, "benignProcessing": false }
}
```

| Key | Meaning |
|---|---|
| `version` | fusion algorithm version (`fusion-4state-v1`) |
| `configVersion` | `fusion.config-version` of the parameters used |
| `appliedStrategy` | `LINEAR_V1` \| `FOUR_STATE`: which score decided `verdict` |
| `basis` | `AV` \| `VIDEO_ONLY` \| `AUDIO_ONLY` |
| `states` | `AV`: `pRvRa` (real video, real audio), `pFvRa`, `pRvFa`, `pFvFa`; `VIDEO_ONLY`: `pRv`, `pFv`; `AUDIO_ONLY`: `pRa`, `pFa`; all others `null` |
| `pFake` / `linearProb` | four-state and legacy scores (both always present) |
| `conformal.predictionSet` | `null` when disabled, otherwise the labels in the prediction set |
| `reliability.faceFound` | video `reliability.face_found`, `null` when not reported |

`AnalysisSummary` (history list) and the SSE `result` event do not carry `fusionDetails`.
Consumers must tolerate unknown keys. The shared fixture
`orchestrator/src/test/resources/contracts/fusion-v1-results.json` pins the expected values and is
exercised by both the Orchestrator and the frontend tests.
