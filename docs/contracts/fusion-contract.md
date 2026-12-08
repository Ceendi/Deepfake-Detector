# Fusion contract

## Status

This contract defines the optional **evidence fields** detectors may add to
`analysis.results` `result` (see [AMQP Message Contracts](./amqp-messages.md#result--detector--orchestrator)).
The Orchestrator validates them and persists them in the per-source REST details
(`details.video` / `details.audio`). They do **not** change any verdict today: the final
verdict still comes from `prob_fake` and the existing aggregation. The four-state fusion
engine that will consume these fields arrives in later changes and will extend this
document.

No queue, exchange, routing key, queue argument or broker permission changes. Detectors may
start sending the fields at any time; older Orchestrators ignore them.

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
