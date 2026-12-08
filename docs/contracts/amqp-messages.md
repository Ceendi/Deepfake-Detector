# AMQP Message Contracts

The broker (RabbitMQ) boots empty. Topology — exchanges, queues, bindings — is
declared by application code at startup (Spring AMQP `@Bean` in the Orchestrator,
`pika channel.queue_declare(...)` in detectors). This document is the single
source of truth: every publisher and consumer must declare with **exactly the
same arguments**, otherwise RabbitMQ will reject with `PRECONDITION_FAILED`.
`rabbitmq-init` also declares both exchanges and `analysis.video`/`analysis.audio` with the
same arguments before granting permissions (see [Broker users](#broker-users)); keep its
arguments in sync with these declarations.

## Topology

Exchange `analysis.exchange` — type `topic`, durable.
Exchange `analysis.dlx` — type `direct`, durable. Receives dead-lettered messages.

| Routing key         | Queue               | Publisher    | Consumer        |
|---------------------|---------------------|--------------|-----------------|
| `analysis.video`    | `analysis.video`    | Orchestrator | Video Detector  |
| `analysis.audio`    | `analysis.audio`    | Orchestrator | Audio Detector  |
| `analysis.progress` | `analysis.progress` | Detectors    | Orchestrator    |
| `analysis.results`  | `analysis.results`  | Detectors    | Orchestrator    |

Cancellation is deliberately **not** an AMQP event — see
[Cancellation](#cancellation--orchestrator--detector-via-redis) below. (The
`analysis.cancel` queue existed pre-V2 with no consumer; deployments that still
have it on the broker can delete it.)

Required arguments for `analysis.video` and `analysis.audio`:

- `durable: true`
- `x-queue-type: quorum`
- `x-delivery-limit: 5`
- `x-dead-letter-exchange: analysis.dlx`
- `x-dead-letter-routing-key: analysis.<source>.dlq`

The limit counts failed deliveries, including process crashes and connection loss with an
unacknowledged task. On RabbitMQ 4.3 it does not count an explicit `basic.nack` return.
The initial delivery has count 0; counts 1–5 are retries, and the next connection failure
routes the task to its DLQ with `x-first-death-reason: delivery_limit`. The existing
source-specific `DeadLetterListener` fails an active, unaccepted source; an already
accepted source cannot fail a FULL analysis. Queue arguments are fixed on both sides;
changing them requires coordinated deployment. See
[upgrade procedure](../reliability.md#task-queue-upgrade).

DLQ queues (`analysis.video.dlq`, `analysis.audio.dlq`) are bound to
`analysis.dlx` with a routing key equal to the queue name.

`analysis.progress` and `analysis.results` are `durable: true` with no further
arguments (no DLX).

`analysis.results.dlq` is bound to `analysis.dlx` with a routing key equal to the
queue name, but it is **not** reached by broker dead-lettering — it is fed by the
Orchestrator's confirmed recoverer after permanent result processing failures exhaust retries,
or immediately for malformed result data.
Progress has an independent advisory policy and never enters this terminal DLQ. `analysis.results` therefore keeps **no** DLX arguments, so the detectors
that also declare it don't hit `PRECONDITION_FAILED`. Only the Orchestrator declares
and consumes `analysis.results.dlq`.

Terminal DLQs use AUTO acknowledgements after the source-specific database commit.
Their HTTP-visible analysis failure message is always
`[DEAD_LETTERED] Nie udało się zakończyć analizy.`; `x-exception-message` is diagnostic
information logged with `analysis_id`, never persisted in the user-visible message.
Poison payloads and exhausted permanent terminal data failures are durably parked in the
backend-owned `analysis.backend.quarantine`, bound to `analysis.dlx` with the same
routing key. That queue has no automatic consumer. Every recovery publication is
mandatory and awaits correlated publisher confirmation/returns before acknowledging
the original. Publication failure pauses the affected listener, requeues the original,
and resumes automatically with a delay increasing from 5s to a 60s cap. Readiness
is DOWN until processing succeeds. See
[listener retries, DLQs and quarantine](../reliability.md#listener-retries-dlqs-and-quarantine).

Transient database failures in results and terminal DLQ listeners retain the original message
by requeueing and pausing only the affected listener, with restart delays 1s/2s/4s up to 30s.
They never trigger results DLQ/quarantine publication. A `COMPLETED` dead letter missing its
result object still fails an active, expected, unaccepted source when the ID/source are valid,
then retains a confirmed quarantine copy. Malformed IDs cannot identify an analysis to fail.

## Broker users

Applications connect as least-privilege users, never as the administrator. Any change to the
topology, publishers or consumers must update `infra/rabbitmq/provision_users.py` as well.

| User | Declares (configure) | Consumes (read) | Publishes |
|---|---|---|---|
| `orchestrator` | both exchanges and all eight queues | `analysis.results`, `analysis.progress`, `analysis.{video,audio,results}.dlq` | `analysis.exchange` with keys `analysis.video`/`analysis.audio` only; `analysis.dlx` |
| `detector` | both exchanges, `analysis.{video,audio}` (+ `.dlq`), `analysis.results`, `analysis.progress` | `analysis.video`, `analysis.audio` | `analysis.exchange` with keys `analysis.results`/`analysis.progress` only |

Binding keys on `analysis.exchange` are limited to the four routing keys above. Neither user may
use the default exchange.

## Message formats

Convention: **snake_case** for AMQP payloads (Python-friendly). All fields
are required unless explicitly marked optional.

Beyond the JSON body, every service propagates the W3C `traceparent` header on
publish and consume: the Java services via Micrometer observation, the Python
detectors via a manual `TraceContextTextMapPropagator` extract/inject in
`consumer.py` (extract on the task message, inject on every progress/result), so
one Tempo trace spans HTTP → AMQP → detector → result. `correlation_id` lives in
the body and is the cross-language correlation id — detectors echo it on every
progress/result. A message without `traceparent` roots a new trace; processing
never depends on the header.

The orchestrator persists the creating request's W3C `traceparent` in the transactional
outbox (`analysis_task_outbox.traceparent`), then restores that parent around publication.
Delayed dispatch and retries therefore retain the HTTP trace even after a process restart.
Existing outbox rows without this optional column value start a dispatch trace as before.

### Task — Orchestrator → Detector

Published to `analysis.video` or `analysis.audio`.

```json
{
  "task_id": "1a4fd596-cd86-4dcc-85cf-2be23e293b13",
  "analysis_id": "550e8400-e29b-41d4-a716-446655440000",
  "file_bucket": "deepfake-uploads",
  "file_key": "550e8400-e29b-41d4-a716-446655440000.mp4",
  "correlation_id": "corr-uuid",
  "timestamp": "2026-04-21T10:30:00Z",
  "mode": "accurate"
}
```

`mode` — **audio tasks only** (optional). Selects the audio model: `"fast"` =
lightweight spectrogram model, `"accurate"` = Wav2Vec2 waveform analysis (slower,
robust to recent generators, e.g. ElevenLabs). The Audio Detector falls back to
`"accurate"` when the field is missing; the Orchestrator nevertheless always sends
it explicitly (REST `mode` absent → `"accurate"`). Video tasks do not carry the
field.

`task_id` — UUID of the durable outbox task, equal to the AMQP `message_id`.
It stays the same across publication retries and is informational for detectors;
result idempotency remains per `analysis_id` and `source`.

`file_key` is the canonical key returned by file-service, following
[`object-storage.md`](./object-storage.md): `{fileId}.{detectedExtension}` for new
uploads (extension chosen from detected MIME). Existing legacy keys such as
`{fileId}_{originalFilename}` remain valid. Treat the key as opaque; never reconstruct
it from a filename or shorten its full UUID.

### Progress — Detector → Orchestrator

Published to `analysis.progress` while processing.

```json
{
  "analysis_id": "550e8400-e29b-41d4-a716-446655440000",
  "correlation_id": "corr-uuid",
  "source": "video",
  "progress": 50,
  "stage": "INFERENCE"
}
```

`stage` values: `LOADING`, `PREPROCESSING`, `INFERENCE`, `POSTPROCESSING`. This is a
closed set — clients switch on it, detectors must not invent their own names.

`details` (optional) — small detector-defined object with stage context, e.g. the audio
detector sends `{ "current_segment": 12, "total_segments": 40 }` during `INFERENCE`.
Consumers must tolerate its absence.

Detectors send a start-ping (`progress: 0`, `stage: LOADING`) as soon as they pick up
a task. The Orchestrator flips the analysis `PENDING` → `PROCESSING` on it and treats
every later progress from an expected, unaccepted source as that source's heartbeat
(bumps `updated_at` and its own progress clock). A FULL source still waiting for pickup
retains its dispatch-based queue allowance; sibling heartbeats cannot extend the idle
clock of a source that already started. Accepted sources and invalid/unexpected sources
cannot refresh recovery clocks. Payloads and allowed stage values are unchanged.

### Result — Detector → Orchestrator

Published to `analysis.results` on completion (success or failure).

Success:

```json
{
  "analysis_id": "550e8400-e29b-41d4-a716-446655440000",
  "correlation_id": "corr-uuid",
  "source": "video",
  "status": "COMPLETED",
  "result": {
    "prob_fake": 0.87,
    "verdict": "FAKE",
    "confidence": 0.74,
    "model_version": "dummy-v0.1",
    "gradcam_keys": ["550e8400-e29b-41d4-a716-446655440000/video/frame1.png"],
    "metadata": {}
  },
  "error": null
}
```

Artifact filenames include a per-attempt UUID (for example
`gradcam_<attemptUuid>.png` or `gradcam_frame_01_<attemptUuid>.png`). Recomputed
deliveries must not overwrite images referenced by an already accepted result.
The object-key shape and result fields are unchanged.

`gradcam_keys` — list of **bare object keys** in the `analysis-artifacts` bucket,
following the `{analysisId}/{source}/{name}.png` convention from
[`object-storage.md`](./object-storage.md). No URI scheme, no bucket prefix — the
Orchestrator persists the keys and serves the artifacts itself. Only keys matching
`{analysisId}/{source}/{name}.png` for the reporting analysis and source, with `name` made of
`[A-Za-z0-9_.-]`, are stored; other keys are logged and dropped. Empty list when the
detector produced no visualizations. This is the only accepted field — URI-style
variants (`gradcam_url`, `gradcam_urls`) are ignored.

`prob_fake` is the score consumed by the Orchestrator. Audio uses the versioned
shared decision scale described in [Audio score contract](./audio-score-contract.md),
with `metadata.score_contract: "audio-threshold-v1"`. It is **not** a statistically
calibrated probability. `FAKE` means `prob_fake > 0.5`; equality means `REAL`.
Audio and video confidence on this scale is `2 * abs(prob_fake - 0.5)`.
`confidence` and `verdict` are per-source and persisted in REST `details.audio` /
`details.video`; the top-level result uses four-state fusion, by default the noisy-OR
`1 - (1 - video) * (1 - audio)` (or the only source for AUDIO/VIDEO), see the
[fusion contract](./fusion-contract.md). `FUSION_STRATEGY=linear-v1` restores the legacy
`0.6 * video + 0.4 * audio` aggregation. FULL need not agree with either source verdict
when the sources conflict.

For audio, `metadata.raw_prob_fake` retains the unrounded pooled model score and
`metadata.threshold_used` retains the effective model threshold (default fast:
`0.3049`; accurate: `0.3000`). Each `segment_predictions` entry contains unrounded
`raw_prob_fake` and a four-decimal `prob_fake` on the same shared scale as the
result. `insights` are heuristic descriptions of those published shared scores.
Only versioned segment `prob_fake` values may be compared to `0.5` or rendered
on the shared risk scale. Unversioned historical segments are raw model scores.
See the linked contract for rounding, deployment, drain and historical-record rules.

`metadata` — detector-defined free-form object (e.g. audio publishes
`segment_predictions`, `insights`, `duration_seconds`). The Orchestrator persists it
as-is, except `segment_predictions` is uniformly downsampled to ≤500 entries
(`segment_predictions_downsampled: true` is set when that happens).

Video publishes `duration_seconds`, `fps`, `frames_sampled`, `faces_detected` and
`frame_predictions` — a list of `{ "timestamp": 1.2, "attention": 0.18 }` entries with
the attention-pooling weights of the sampled frames (they sum to 1). **`attention` is
the frame's relative contribution to the clip-level verdict, not a per-frame
`prob_fake`** — the video model emits a single logit per clip, so clients must not
render it as a fake-probability timeline (audio's versioned `segment_predictions` are
per-window decision scores; video attention values are not). On a REAL verdict the highest-attention
frames are the ones that most convinced the model of authenticity. Every `metadata`
field is source-specific and optional — consumers must not require a field published
by the other detector.

#### Optional fusion evidence fields

`result` may also carry five optional fields, defined in
[Fusion contract](./fusion-contract.md). **Consumers must tolerate absence of every new
field.** They are persisted in the per-source REST details under camelCase keys and do not
change the verdict or the aggregation above.

| Field | Type | Accepted when |
|---|---|---|
| `raw_logit` | number | finite; uncalibrated clip logit before any threshold shift |
| `reliability` | object | at most 16 keys; only whitelisted keys with the right type are kept (`face_found` boolean; `face_size_px`, `laplacian_blur`, `est_bitrate_crf`, `speech_ratio`, `snr_db`, `eff_bandwidth_hz`, `face_track_count`, `clip_duration_s`, `stall_ood_dist` finite numbers) |
| `benign_processing` | `{ "score": number, "detected": boolean }` | `score` finite in `[0, 1]`, `detected` boolean |
| `av_sync` | `{ "score": number, "residual_offset_ms"?: number, "windows"?: integer }` | `score` finite in `[0, 1]`, `residual_offset_ms` finite, `windows` non-negative integer |
| `modality_verdict` | string | exactly `FAKE`, `REAL` or `UNCERTAIN` |

JSON `null` is treated as absent. For valid RFC 8259 JSON payloads that pass AMQP
deserialization, an invalid optional field is dropped and logged at `WARN`; it never makes the
result invalid, never sends it to `analysis.results.dlq` and never fails the analysis
(unparseable JSON such as bare `NaN`/`Infinity` tokens is rejected earlier by the AMQP
converter). No queue, routing or argument changes.

Known `error.code` values from the video detector, each with a fixed neutral Polish
message (diagnostic details stay in logs):

| Code | When | Message |
|---|---|---|
| `VIDEO_DECODE_FAILED` | no decodable frames | “Nie udało się odczytać obrazu z pliku. Plik może być uszkodzony.” |
| `NO_FACE_DETECTED` | face found in fewer than the minimum sampled frames | “Nie wykryto twarzy w nagraniu. Wgraj materiał, na którym widać twarz.” |
| `MEDIA_TOO_LONG` | frame count/FPS or decoded frames exceed `MEDIA_MAX_DURATION_SECONDS` | “Materiał przekracza dopuszczalną długość. Wgraj krótsze nagranie.” |
| `MEDIA_RESOLUTION_TOO_HIGH` | `width*height` (metadata or a decoded frame) exceeds `MEDIA_MAX_PIXELS` (default 8 294 400 = 3840×2160, either orientation) | “Rozdzielczość nagrania jest za wysoka (maks. 4K).” |
| `MODEL_UNAVAILABLE` | inference models failed to load | “Usługa analizy jest chwilowo niedostępna. Spróbuj ponownie później.” |
| `PROCESSING_ERROR` | generic fallback (shared with audio), including a non-finite model logit | “Nie udało się przetworzyć materiału. Spróbuj ponownie.” |

Both detectors serialize messages with strict JSON (`allow_nan=False`): a result
containing NaN, infinity or a value that is not JSON-serializable is published as
`FAILED/PROCESSING_ERROR` instead of an unparseable body or endless redelivery. Audio publishes
`MEDIA_TOO_LONG` when the input container or decoded waveform exceeds
`MEDIA_MAX_DURATION_SECONDS` (default 1800 seconds), with the localized message
“Materiał przekracza dopuszczalną długość. Wgraj krótsze nagranie.” This fails both
AUDIO and FULL; result confirmation still precedes task ACK. Audio also publishes
`NO_SPEECH` when no window reaches model inference through its existing energy
threshold, and `NO_AUDIO_TRACK` when a successful ffprobe audio-stream query
returns an empty stream list. Failed, timed-out or invalid probes and failed audio
extraction remain `PROCESSING_ERROR`; they must not be interpreted as missing audio.
`NO_AUDIO_TRACK` carries the neutral localized message “Materiał nie zawiera ścieżki
audio.” Generic processing failures use `PROCESSING_ERROR` with the neutral message
“Nie udało się przetworzyć materiału. Spróbuj ponownie.” without exception text or
local file paths; full exceptions remain in internal logs. Only detector domain errors
(the shared runtime's `DetectorError`) publish their own code and deliberate message;
any other exception, even one carrying a `code` attribute, is `PROCESSING_ERROR`.
`MODEL_UNAVAILABLE` (both detectors) carries “Usługa analizy jest chwilowo niedostępna.
Spróbuj ponownie później.” Transient object storage failures publish no result: the
task is redelivered (see `docs/reliability.md`).

AUDIO remains FAILED for either `NO_SPEECH` or `NO_AUDIO_TRACK`. For FULL, only these
exact audio codes may be accepted as a durable `details.audio` marker with `status:
"NOT_APPLICABLE"`, the matching `reason` and localized `message`; no audio score or
verdict is fabricated. FULL then waits for successful video and completes using
video alone, explicitly explained in the UI/PDF. A first accepted marker or audio
score blocks later audio results/failures/DLQs, regardless of Redis markers. Other
source failures retain the existing whole-analysis failure semantics.

Deploy the orchestrator and frontend support before the audio detector starts
publishing `NO_AUDIO_TRACK`; an older orchestrator treats that code as a fatal FULL
failure. No queue declarations or message fields change.

Failure: `status: "FAILED"`, `result: null`, `error: { "code": "...", "message": "..." }`.

Audio progress is published when the stage changes, the percentage advances by at
least one point, or one second passes since its last published tick. The last
segment tick and 100% tick are always published when reached; a failed analysis
does not emit a fabricated 100%. Cancellation is checked on every tick, including
ticks whose publication is suppressed. Video progress is unchanged.

### Cancellation — Orchestrator → Detector (via Redis)

Cancellation is cooperative and rides Redis, not AMQP. An AMQP cancel queue can't
work here: a shared queue round-robins each cancel to exactly one of N detector
consumers, and pika's `BlockingConnection` can't receive a broadcast while it is
busy processing — while the Redis flag also covers a task that is still waiting
in the queue, with no in-memory state to lose on restart.

Contract:

- On any committed transition to `FAILED` or `CANCELLED` (including stuck recovery,
  DLQ, source failure and user cancel) the Orchestrator sets the
  Redis key **`cancel:{analysis_id}`** = `"1"` with a 2 h TTL (after commit, so a
  rolled-back failure/cancel can never abort a live analysis). One flag covers both
  sources of a FULL analysis. Deleting a `FAILED`/`CANCELLED` analysis
  (`DELETE /api/analysis/{id}/record`) sets the flag again instead of removing it.
- Detectors check the flag (`EXISTS`) at **task pickup** — cancelled-while-queued,
  the common case behind a long job with `prefetch=1` — and on **every progress
  tick**, so an in-flight inference aborts within one chunk/frame batch.
- On a hit the detector acks and drops the task, publishing **no** result and no
  further progress (the analysis is already terminal `FAILED` or `CANCELLED` upstream; a
  `FAILED` result would be ignored anyway).
- Both sides fail open: Redis down ⇒ the flag is skipped / reads as absent, the
  detector simply finishes and the late result bounces off the Orchestrator's
  DB terminal-state guard — wasted compute, never a wrong state. The DB remains
  the correctness authority; the flag is purely a compute saver.

## Reliability (D6)

- **Results retry:** permanent `analysis.results` processing failures use 4 attempts with
  1s/4s/15s backoff. Malformed payloads, invalid IDs/scores, class casts, number parsing and
  illegal arguments, Bean Validation and AMQP/messaging conversion bypass retry and go straight
  to the confirmed recoverer. Redis failures do not qualify as database outages even when
  wrapped in shared Spring DAO exceptions.
- **Database outages:** transient database failures (connection loss, server restart,
  timeouts) on results and terminal DLQs requeue the original and pause only that listener,
  restarting after 1s/2s/4s up to 30s with no attempt limit. They never reach a DLQ or quarantine.
- **Progress retry:** advisory progress uses 3 attempts (100ms/200ms), then log + ACK.
  Exhausted progress never fails an analysis or enters the result DLQ.
- **Dead-lettering:** detector task queues use broker DLX → `*.dlq`. Result failures
  use `ConfirmedMessageRecoverer` to publish persistently and mandatorily to
  `analysis.results.dlq`, with `x-exception-*` headers and confirmation before ACK.
- **DLQ consumer:** one AUTO listener drains `results/video/audio.dlq`. It fails an active
  analysis only for an expected, unaccepted source, then sends SSE after commit.
  A missing/unparseable `analysis_id` and permanent data failures (3 attempts, 250ms/500ms)
  are sent to `analysis.backend.quarantine` for manual inspection with confirmed publication;
  identifiable malformed terminal results first fail the expected source.
  A recovery publication failure requeues the original and pauses the listener with
  backoff (5s → 60s); see [reliability](../reliability.md#listener-retries-dlqs-and-quarantine).
- **Acknowledgement:** detectors use MANUAL; result/progress and terminal DLQ listeners
  use AUTO = container ACK after the transactional handler commits, not broker auto-ack.
- **Detector redelivery:** each non-cancelled delivery is computed, including concurrent
  copies. Detectors do not use Redis processing claims or completion markers. Old
  `processing:{analysis_id}:{source}` keys are ignored without deletion or TTL waits.
  A persistent terminal result is published with `mandatory=True` and synchronous
  publisher confirms before task ACK. Publish/ACK failures close the connection and
  reconnect after five seconds, allowing RabbitMQ to redeliver unacked work. AMQP
  failures do not generate an inference FAILED result. A confirmed result followed
  by process loss before ACK may be published again; source acceptance in PostgreSQL
  makes this safe. Cancelled work is ACKed without a result after a cancellation flag
  check. See [detector workers](../reliability.md#detector-workers).
- **Result acceptance:** PostgreSQL accepts the first terminal result of an expected source.
  `VIDEO` expects `video`, `AUDIO` expects `audio`, and `FULL` expects both. Source names
  are case-sensitive; invalid/missing sources and statuses other than `COMPLETED` or
  `FAILED` are ignored. Conditional updates check the analysis type, active status and
  a NULL source probability in the same transaction. A success owns probability and
  details together; later success or failure deliveries from that source cannot replace
  them. An accepted `FAILED` still fails the whole analysis. FULL fuses both scores with
  [four-state fusion](fusion-contract.md) (noisy-OR by default; `FUSION_STRATEGY=linear-v1`
  restores 0.6 video / 0.4 audio) and keeps the [PR04 audio contract](audio-score-contract.md).
- **Idempotency:** `dedup:{analysis_id}:{source}` in Redis is an optional early-exit hint,
  set only after an accepted result commits. PostgreSQL remains the correctness authority
  when the marker expires, is lost, or Redis is unavailable. Rollback leaves the source
  retryable and does not set a marker. Terminal transitions and capacity changes commit
  together; duplicates of terminal analyses do not release capacity again.
  See [result acceptance](../reliability.md#result-acceptance-and-idempotence).
- **Stuck-job recovery:** a scheduled scan fails active analyses for an unsent outbox
  task older than 120s, an unstarted dispatched source waiting over 1800s, a started
  source idle over 600s, or an absolute analysis age over 7200s. The final transaction
  locks and rechecks eligibility before FAILED, PostgreSQL capacity release and SSE.
  See [recovery](../reliability.md#stuck-job-recovery) for per-source clocks and scan timing.
- **Redis degradation:** every Redis touch fails open (cache → DB, dedup → DB guard,
  cancel flag → detector finishes). Redis is an accelerator,
  not the source of truth.


## Transactional task dispatch (PR07)

New tasks originate in the PostgreSQL transactional outbox, after analysis commit.
Each expected source has one durable `task_id` (also the AMQP message ID); retries
preserve its payload, correlation ID, timestamp and audio mode. Workers continue
using `analysis_id` and `source` for result identity. Persistent mandatory publication
must receive an ACK confirm with no return before the outbox sent marker commits.
A nack, return or timeout schedules bounded retry; confirm followed by a process or
database failure can cause a duplicate. PR05/PR06 make those duplicates safe.

Cancel/recovery/results serialize with publication on the analysis row. Terminal
analyses and expired dispatch deadlines are never replayed. FULL sources have
independent sent markers and a finite creation-based dispatch deadline, even if
one source is already progressing. See
[transactional dispatch](../reliability.md#creating-an-analysis) for retry settings and deadlines.

## Detector startup and frame safety

Invalid detector configuration stops the process before importing/loading models, with a
setting name and validation reason only. Missing/broken model files or ML imports still leave
the consumer running and return `FAILED` / `MODEL_UNAVAILABLE`. Required `RABBITMQ_PASSWORD`,
`S3_ACCESS_KEY` and `S3_SECRET_KEY` have no fallback; missing values also stop startup.
See [runtime configuration](../../detector-runtime/README.md#startup-validation) for ranges.

Video checks the pixel limit on every decoded frame before resizing or face detection,
including frames omitted from the inference sample. Uniform/middle-window sampling uses the
observed frame count: incorrect/missing container counts cause a sequential second pass,
without seeking through container indexes or retaining the whole clip. The reported duration
uses observed frames and usable FPS. The existing metadata duration guard, bounded decode
budget, progress/cancellation checks and thresholds are unchanged.
