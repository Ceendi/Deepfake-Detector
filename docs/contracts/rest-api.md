# REST API Contracts

Convention: **camelCase** for REST/JSON (Java/TS-friendly). The Orchestrator
maps snake_case (AMQP) → camelCase (REST) internally — AMQP payloads are
never forwarded to clients as-is.

Base path: `/api`. Auth: Bearer JWT (Keycloak OIDC, PKCE).

File-service and orchestrator validate the signature, issuer, timestamps and client.
`JWT_ALLOWED_CLIENTS` is a comma-separated allowlist (default
`deepfake-web,deepfake-cli,deepfake-loadtest`). When present, `azp` must be a non-empty allowed
client ID; an allowed `aud` cannot override a foreign or malformed `azp`.
Without `azp`, at least one `aud` must be allowed. Missing client claims and tokens
for another client in the same realm return `401`. Roles and ownership checks still apply.

Both services expose aggregate health and Prometheus on their internal application
ports without authentication so Compose healthchecks and Prometheus discovery keep working.
Anonymous health responses hide components/details. OpenAPI (`/v3/api-docs/**`) and
Swagger UI require a valid token. No file-service application port is published by Compose.
Gateway diagnostics are available only on its internal management port 9090.
Traffic generators and E2E harnesses must wait for gateway
`http://gateway:9090/actuator/health/readiness`, not liveness: readiness stays refusing
until the synchronous limiter warm-up completes (success, failure or the existing 5 s
budget). Redis failure policy is unchanged. Compose intentionally checks liveness.

`X-Correlation-ID` accepts only `^[A-Za-z0-9-]{1,64}$`; missing or invalid values
are replaced with a UUID. Gateway forwards and echoes the accepted/generated ID.
Orchestrator and file-service apply the same validation on direct requests;
orchestrator forwards the request ID on its file-service metadata lookup.
Gateway CORS accepts the comma-separated `GATEWAY_CORS_ORIGINS` (defaults
`http://localhost:5173,http://localhost:4173`). Allowed preflights are answered
before JWT authentication, with credentials and requested headers allowed. Responses expose
`Retry-After` to the allowed origins.

Both servlet services return `400 VALIDATION_FAILED` for invalid parameter types
(including UUID), missing required parameters/file parts, invalid multipart requests
and unknown property references. Unsupported methods return `405 METHOD_NOT_ALLOWED`
with `Allow`; unsupported content types return `415 UNSUPPORTED_MEDIA_TYPE`.
Unacceptable response types return `406` with no body. Multipart size overflow
returns `413 PAYLOAD_TOO_LARGE`. True unexpected failures retain `500 INTERNAL_ERROR`.
Shared HTTP error messages are neutral Polish text; `ResponseStatusException` reasons
are not echoed. When the caller accepts only a binary/SSE representation, error
responses keep their status/headers with an empty body instead of attempting JSON.
Async disconnects write no further response and are not logged as errors;
async timeouts return an empty `503` when the response is still writable.

## File Service

### `POST /api/files/upload`

Upload a file for analysis.

```
Content-Type: multipart/form-data
Authorization: Bearer <token>
Body: file=@<file>
```

Two-stage validation (magic bytes via Tika, then `ffprobe`) runs before the file
is stored; `mimetype` is the **detected** type, not the client-supplied one.
File-service uses Tika Core 4.1.0 without parser modules and supplies no filename
or content-type hints. The generated regression corpus produces the same results
with Tika 3.3.3 and 4.1.0:

| Media bytes | Detected MIME in the corpus | Upload validation |
|---|---|---|
| MP4 (ffmpeg default `isom` brand), MOV | `video/quicktime` | Accepted after ffprobe confirmation |
| AVI | `video/x-msvideo` | Accepted after ffprobe confirmation |
| WAV, including a file named `.mp4` | `audio/vnd.wave` | Accepted as audio after ffprobe confirmation |
| MP3 | `audio/mpeg` | Accepted after ffprobe confirmation |
| FLAC | `audio/x-flac` | Accepted after ffprobe confirmation |
| Random bytes named `.mp4`, WebM (also named `.mp4`) | Outside the whitelist | Rejected before ffprobe |

The retained MIME whitelist is `video/mp4`, `video/quicktime`, `video/x-msvideo`,
`audio/vnd.wave`, `audio/x-wav`, `audio/wav`, `audio/mpeg`, `audio/mp3`,
`audio/x-flac`, `audio/flac`. MP4 brands can yield different allowed aliases;
the filename does not select the MIME or storage extension. The upgrade does not
change response fields, statuses or accepted container formats.

Rejections: `413` (file over 500 MiB = 524288000 bytes, or multipart request over
501 MiB; the extra 1 MiB is reserved for boundaries/headers), `422` (not a whitelisted A/V container —
MP4/MOV/AVI/WAV/MP3/FLAC, invalid duration, or known duration above
`MEDIA_MAX_DURATION_SECONDS`, default 1800 seconds for both audio and video, or
any video stream above `MEDIA_MAX_PIXELS`, default 8294400 = 3840×2160).
Resolution compares width×height regardless of orientation; the `INVALID_FILE` message is
`[MEDIA_RESOLUTION_TOO_HIGH] Rozdzielczość nagrania jest za wysoka (maks. 4K).`
Exactly the limit is accepted. Unknown duration remains accepted; the audio detector
also bounds decoding and checks the decoded WAV before allocating its waveform.
`422` body uses code `INVALID_FILE`; no S3 object or metadata row is stored.
Its message has a stable prefix: `[UNSUPPORTED_MEDIA]` for unsupported MIME,
container or unreadable media; `[INVALID_MEDIA_DURATION]` for invalid duration;
`[MEDIA_TOO_LONG]` for duration above the configured maximum. The existing
`[MEDIA_RESOLUTION_TOO_HIGH]` remains unchanged. English text after the new prefixes
is retained so older frontend text matching still works; `MEDIA_TOO_LONG` already
exists in `frontend/src/api/error-codes.ts`, while unknown format/duration codes use
the existing text fallback until the frontend mapping is extended. HTTP statuses and
the outer `INVALID_FILE` code are unchanged.
Non-zero ffprobe exit, malformed JSON and output above `MEDIA_PROBE_MAX_OUTPUT_BYTES`
also return `422 INVALID_FILE`. A probe timeout, interruption, startup I/O failure or
stdout I/O failure returns `503 SERVICE_UNAVAILABLE` with `Retry-After: 5` instead:
the server could not inspect the file. The temporary upload is deleted and neither
an S3 object nor metadata is stored.

Owner quota: stored `size_bytes` (including soft-deleted files until their physical purge,
72 h by default) plus the upload may not exceed
`STORAGE_QUOTA_BYTES` (5368709120 bytes, 5 GiB). Exact equality is accepted.
Exhaustion returns `409` with code `STORAGE_QUOTA_EXCEEDED` and message
`Przekroczono limit miejsca na pliki. Usuń stare analizy – miejsce zwalnia się po okresie retencji.`
The authoritative check is serialized across replicas per owner after the S3 write; the
object is deleted when admission is certainly rejected before commit. An uncertain
commit outcome retains the object for reference-aware orphan cleanup; a committed
metadata row must never point to an object deleted as compensation.
The gateway permits 10 uploads/minute with burst 10 by default. Over the limit it returns
`429` with an empty body and `Retry-After: <s>`, the whole seconds until the bucket again holds
one upload's tokens (at least 1). When its Redis is unavailable the gateway rejects uploads with
`503` and no `Retry-After`. Before multipart parsing, authenticated uploads first acquire a
per-`jwt.sub` slot on this replica
(`UPLOAD_MAX_CONCURRENT_PER_USER`, default 2), then a global replica slot
(`UPLOAD_MAX_CONCURRENT`, default 4). User saturation returns `429 UPLOAD_USER_LIMIT`;
replica saturation returns `503 SERVICE_UNAVAILABLE`. Both return an `ErrorResponse`
and `Retry-After: 5`. If both limits are reached, the user limit takes precedence.
Slots are released on success, failure or disconnect; user entries disappear at zero.
Temporary S3 client/5xx failures and database connection or transient failures during upload
also return `503 SERVICE_UNAVAILABLE` with `Retry-After: 5`. Permanent storage request or
permission errors remain `500 INTERNAL_ERROR`. At startup each replica removes leftover
upload spool files from its private spool directory.

The gateway bounds the entire upload request, including body transfer and processing, by
`gateway.upload-deadline` (`UPLOAD_DEADLINE`, default `15m`). Expiry cancels the downstream
connection and returns `408 Request Timeout`; progress bytes do not reset this deadline.
At the 500 MiB file limit the default requires about 0.56 MiB/s including processing time.
Security runs first: unauthenticated requests receive `401` without occupying a slot.
This guard also covers multipart requests on other paths/methods before MVC routing.
The frontend displays a Polish temporary-unavailability message for upload `503` and
a wait-and-retry message for `429`; upload response DTOs are unchanged.

Response `200 OK`:

```json
{
  "fileId": "550e8400-e29b-41d4-a716-446655440000",
  "fileKey": "550e8400-e29b-41d4-a716-446655440000.mp4",
  "size": 10485760,
  "mimetype": "video/mp4"
}
```

### `GET /api/files/{id}/metadata`

Metadata for an uploaded file. Returns `200 OK`; `404 Not Found` if the file does
not exist, was soft-deleted, OR `userId != jwt.sub` (IDOR guard — never `403`).

```json
{
  "fileId": "550e8400-e29b-41d4-a716-446655440000",
  "name": "test.mp4",
  "size": 10485760,
  "duration": 12.5,
  "mimetype": "video/mp4",
  "objectKey": "550e8400-e29b-41d4-a716-446655440000.mp4"
}
```

`objectKey` is the canonical storage key from the owned, active metadata row.
This additive field lets the orchestrator resolve its input through the authorized
API using the caller's verified Bearer token.

`duration` is the media length in seconds (from `ffprobe`); `null` if unknown.
`name` is the original upload filename without control characters, truncated to 512
Unicode code points, and may be `null`. New storage keys use the UUID plus an
extension from detected MIME; historical keys continue to be read from metadata.

### `POST /api/files/{id}/claim`

Marks an owned active upload as used for analysis. Returns `200 OK` with exactly
the same body as `GET /metadata` (no request body). `404` for missing, soft-deleted
or foreign files. The first `analyzed_at` is retained on repeated claims. Claim and
unused-retention expiry are atomic: expiry cannot delete a claimed upload, and a
claim cannot revive an expired upload. The orchestrator calls claim before its
analysis creation transaction. A later backpressure rejection, timeout or rollback
does not undo an already committed claim.

Unclaimed uploads older than `UPLOAD_UNUSED_RETENTION` (default 7 days) are
soft-deleted by cleanup, then purged after the existing 72-hour deleted-file retention.
Migration conservatively marks historical uploads used because their analysis
references live in the orchestrator database. New uploads start unclaimed.

### `GET /api/files/{id}/presign`

Returns a short-lived (1 h) presigned URL for fetching the file directly from object
storage (e.g. `<video src=...>`). `200 OK`; `404 Not Found` for a missing, soft-deleted,
or non-owned file (IDOR — never `403`). The URL host is browser-reachable (not the
internal storage endpoint).

```json
{
  "url": "http://localhost:8333/deepfake-uploads/550e8400-....mp4?X-Amz-Algorithm=...&X-Amz-Signature=...",
  "expiresAt": "2026-04-21T11:30:00Z"
}
```

### `DELETE /api/files/{id}`

Soft-deletes a file (sets `deleted_at`; the stored object is retained and reclaimed by
a later cleanup job). `204 No Content` on success. Afterwards the file is gone from the
API: metadata/presign and a repeated delete all return `404`. `404` also for a missing or
non-owned file (IDOR — never `403`).

## Orchestrator

### `POST /api/analysis`

Start an analysis for an active uploaded file owned by the authenticated user.

```
Content-Type: application/json
Authorization: Bearer <token>
```

Body:

```json
{
  "fileId": "550e8400-e29b-41d4-a716-446655440000",
  "type": "VIDEO"
}
```

`type`: `VIDEO` | `AUDIO` | `FULL`. Response `201 Created`: `Analysis` (see below).
`fileId` must be a UUID (maximum 255 characters); invalid values return `400`
before lookup or capacity admission. The optional audio `mode` remains unchanged
(`fast` or `accurate`, default `accurate`).

Legacy clients may still send `fileKey` (maximum 500 characters), but it is
**ignored**, including when it disagrees with metadata. The orchestrator forwards
the verified Bearer token to `POST /api/files/{id}/claim` and uses only its
canonical `objectKey` for the saved analysis and every detector task. The response's
`fileKey` is that canonical value. `X-User-ID` does not establish identity.

Foreign, missing or soft-deleted files return `404`. Dependency timeout, connection
failure, non-200/non-404 responses, or missing/invalid canonical metadata return
`503` (`SERVICE_UNAVAILABLE`). These failures occur before the writer transaction
and capacity admission: no analysis row, task publication or occupied slot.
The complete HTTP response has a finite deadline (default 2 seconds, no retries).
See [input resolution](../reliability.md#creating-an-analysis).

Capacity is the number of committed `PENDING`/`PROCESSING` rows in PostgreSQL.
Both a global limit (default 20) and a per-authenticated-user limit (default 3) apply;
a FULL analysis occupies one place in each. Both are configurable with
`BACKPRESSURE_MAX_INFLIGHT` and `BACKPRESSURE_MAX_INFLIGHT_PER_USER`.
Admission is serialized by a transaction advisory lock until the create commits or
rolls back. A failed create consumes no capacity, and a terminal update frees capacity
only after commit. Redis availability does not affect this limit. See
[capacity](../reliability.md#creating-an-analysis).

Three distinct `429 Too Many Requests` can occur:

- **Orchestrator backpressure** (global or per-user in-flight analysis limit): body
  `{ "reason": "GLOBAL_LIMIT" | "USER_LIMIT", "limit": <int>, "queuePosition": <int>, "retryAfterSeconds": <int> }`
  plus a `Retry-After` header matching `retryAfterSeconds`. `limit` is the configured
  limit that rejected admission. If both limits are reached, `USER_LIMIT` takes precedence.
  These fields are additive: older bodies without `reason` are treated as global backpressure
  by the frontend. `USER_LIMIT` displays the user's active-analysis limit; global backpressure
  keeps the queue message. `queuePosition` is the global active analysis count plus this
  rejected request, capped at the maximum signed integer.
- **SSE connection admission**: empty body and `Retry-After: 5`; configurable global/owner/analysis connection caps apply after ownership checks.
- **Gateway rate limit** (per-user token bucket): no JSON body; rate-limit state is
  carried in `X-RateLimit-*` headers (Spring Cloud Gateway default) and `Retry-After` gives
  the whole seconds until the bucket again holds one request's tokens (at least 1).

Gateway Redis failures affect only upload availability: `POST /api/files/upload`
(`file-service-upload`) returns `503` before forwarding, without `X-RateLimit-*`
headers. Other file-service and orchestrator routes (including analysis creation,
reads, listing and SSE) are forwarded on Redis error, timeout or `remaining=-1`
fallback, without rate-limit headers. They still enforce authentication, ownership
and backend admission rules. Both policies share a short Redis bypass window
(default 2 s), so subsequent requests avoid the Redis wait. `429` remains unchanged
when Redis is healthy. Other backend causes of `503` remain unchanged.

### `GET /api/analysis/{id}`

Returns `200 OK` with the full `Analysis` (see below). Returns `404 Not Found`
if the resource does not exist OR `userId != jwt.sub` (IDOR guard — never `403`).

### `GET /api/analysis/{id}/report.pdf`

Downloads the analysis report as a PDF (`Content-Type: application/pdf`,
`Content-Disposition: attachment; filename="report-<id>.pdf"`). `200 OK` for the owner of a
`COMPLETED` analysis. `409 Conflict` if the analysis is not `COMPLETED` (report not ready).
`404 Not Found` for a missing or non-owned analysis (IDOR guard — never `403`). `401` without a
token. Semester 1: verdict/confidence/probabilities/timestamps as text + a table; Grad-CAM heatmap
embeds land in semester 2.

### `GET /api/analysis/{id}/artifacts/{source}/{name}`

Downloads one Grad-CAM artifact (`Content-Type: image/png`) referenced by
`details.gradcamUrls` of the analysis. `source` is `video` | `audio`; `name` must match
the filename of an artifact the detector actually reported for that source — anything
else is `404` (the bucket is never browsable through this endpoint). `404 Not Found`
also for a missing or non-owned analysis (IDOR — never `403`). `503 Service
Unavailable` when object storage is down. Responses carry
`Cache-Control: private, max-age=86400, immutable` (artifacts never change once
written).

### `GET /api/analysis`

Paginated history for the authenticated user. Query params: `page` (default `0`),
`size` (default `20`, maximum `100`); ordered by `createdAt DESC, id DESC`.
The `sort` parameter is ignored, including unknown property names. Returns `200 OK` with a
`PagedModel` of the lightweight `AnalysisSummary` projection — **not** the full
`Analysis` (detail-only fields such as `fileKey`, `videoProb`, `audioProb`,
`errorMessage`, `details` are omitted; fetch them via `GET /api/analysis/{id}`).

The effective `page * size` offset (after capping size at 100) must fit in a signed
32-bit integer (`<= 2147483647`). Larger offsets return `400 VALIDATION_FAILED`
with the Polish message `Nieprawidłowe parametry żądania.` before querying PostgreSQL.

```json
{
  "content": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "fileId": "550e8400-e29b-41d4-a716-446655440000",
      "type": "VIDEO",
      "status": "COMPLETED",
      "verdict": "FAKE",
      "confidence": 0.74,
      "createdAt": "2026-04-21T10:30:00Z",
      "updatedAt": "2026-04-21T10:30:02Z"
    }
  ],
  "page": { "size": 20, "number": 0, "totalElements": 1, "totalPages": 1 }
}
```

`AnalysisSummary` fields (`id`, `fileId`, `type`, `status`, `verdict`,
`confidence`, `createdAt`, `updatedAt`) follow the same types and nullability as
the matching `Analysis` fields below. The summary never carries `fusionDetails`.

### `GET /api/analysis/stats`

Aggregate stats of the authenticated user's analyses (homepage dashboard). Scoped
to `jwt.sub` by construction (like `GET /api/analysis`), so there is no IDOR
surface. `200 OK`:

```json
{
  "total": 42,
  "byStatus": { "completed": 30, "failed": 5, "cancelled": 2, "inProgress": 5 },
  "byType": { "video": 20, "audio": 10, "full": 12 },
  "verdicts": { "fake": 12, "real": 18, "uncertain": 0 },
  "avgConfidence": 0.83,
  "last7Days": 9,
  "lastAnalysisAt": "2026-06-12T10:30:00Z"
}
```

- `inProgress` = `PENDING` + `PROCESSING`.
- `verdicts` counts `COMPLETED` analyses by verdict (`fake + real + uncertain == byStatus.completed`).
  `uncertain` stays `0` while conformal fusion is disabled (the default).
- `avgConfidence` averages `COMPLETED` analyses only; `null` until the first one completes.
- `last7Days` counts analyses created in the trailing 7 days (any status).
- `lastAnalysisAt` is the `createdAt` of the newest analysis; `null` for a fresh user.

### `DELETE /api/analysis/{id}`

Soft-cancels an in-progress analysis. `200 OK` with the `Analysis` (now
`status: CANCELLED`). Idempotent: cancelling an already-`CANCELLED` analysis also
returns `200`. `409 Conflict` (code `CONFLICT`) if the analysis already finished
(`COMPLETED`/`FAILED`). `404 Not Found` for a missing or non-owned analysis (IDOR —
never `403`). Any open SSE stream (below) receives a `result` event with
`status: CANCELLED` and is then closed. A committed cancel also sets the Redis
flag `cancel:{analysis_id}` (best-effort) so detectors abort queued/in-flight
work early instead of processing the whole file — see the Cancellation section
in [`amqp-messages.md`](./amqp-messages.md).

### `DELETE /api/analysis/{id}/record`

Permanently deletes a **finished** analysis from the caller's history (hard delete — the row is
gone from list/get/stats/stream, not soft-flagged). `204 No Content` on success. `409 Conflict`
(code `CONFLICT`) if the analysis is still in progress (`PENDING`/`PROCESSING`) — cancel it first
(see `DELETE /api/analysis/{id}`), because deleting an active analysis would discard its
state prematurely and race the detector still writing its result. `404 Not Found` for a missing,
already-deleted, or non-owned analysis (IDOR — never `403`); of two concurrent deletes of the same
analysis, one gets `204` and the other `404`.

Distinct route from cancel on purpose: `DELETE /api/analysis/{id}` soft-stops a *running* analysis
(and is idempotent on an already-`CANCELLED` one), whereas this removes a *finished* one — the two
map to different UI affordances and must not collide. The analysis's Grad-CAM objects in
`analysis-artifacts` **are** reclaimed through the durable `artifact_cleanup` queue:
recorded keys are enqueued in the same database transaction as the row delete.
A background worker deletes from S3 after commit and retries failures with bounded
exponential backoff and no attempt limit; missing objects count as deleted. An S3
outage does not block the HTTP delete. Orphan discovery also durably queues eligible
unreferenced objects; see [artifact cleanup](../reliability.md#grad-cam-artifacts).
The orchestrator also requests `DELETE /api/files/{fileId}` using the caller's JWT **only if
no other remaining analysis owned by that user references the input file**. The frontend
only deletes the analysis record. A shared file remains available until the last reference
is deleted. Claim/create and last-reference deletion are serialized per owner/file in the
single orchestrator. If file-service release fails, the record transaction rolls back and
returns `503 SERVICE_UNAVAILABLE`; retrying the record delete is safe (file `404` means
already released). A successful release is a soft-delete; physical purge and quota follow
the file service's retention policy ([`object-storage.md`](./object-storage.md)).

## `Analysis` shape

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "userId": "keycloak-sub-uuid",
  "fileId": "550e8400-e29b-41d4-a716-446655440000",
  "fileKey": "550e8400-e29b-41d4-a716-446655440000.mp4",
  "type": "VIDEO",
  "status": "COMPLETED",
  "verdict": "FAKE",
  "confidence": 0.74,
  "videoProb": 0.87,
  "audioProb": null,
  "details": {
    "video": {
      "modelVersion": "v1.0.0",
      "confidence": 0.74,
      "verdict": "FAKE",
      "gradcamKeys": ["550e8400-e29b-41d4-a716-446655440000/video/frame1.png"],
      "gradcamUrls": ["/api/analysis/550e8400-e29b-41d4-a716-446655440000/artifacts/video/frame1.png"],
      "metadata": { "frames_sampled": 16 }
    }
  },
  "fusionDetails": { "version": "fusion-4state-v1", "appliedStrategy": "FOUR_STATE", "basis": "VIDEO_ONLY", "...": "..." },
  "errorMessage": null,
  "createdAt": "2026-04-21T10:30:00Z",
  "updatedAt": "2026-04-21T10:30:02Z"
}
```

| Field          | Type                                                           | Nullable when                                  |
|----------------|----------------------------------------------------------------|------------------------------------------------|
| `status`       | `PENDING` \| `PROCESSING` \| `COMPLETED` \| `FAILED` \| `CANCELLED` | never                                     |
| `verdict`      | `FAKE` \| `REAL` \| `UNCERTAIN` \| `null`                      | `status != COMPLETED`                          |
| `confidence`   | `number` (0..1) \| `null`                                      | `status != COMPLETED`                          |
| `videoProb`    | `number` (0..1) \| `null`                                      | source not analyzed                            |
| `audioProb`    | `number` (0..1) \| `null`                                      | source not analyzed                            |
| `details`      | `object` \| `null`                                             | no detector has reported yet                   |
| `fusionDetails`| `object` \| `null`                                             | `status != COMPLETED`, or completed before fusion details were recorded (no backfill) |
| `errorMessage` | `string` \| `null`                                             | `status != FAILED`                             |

Backend-generated failures use these neutral `errorMessage` values:

- DLQ: `[DEAD_LETTERED] Nie udało się zakończyć analizy.`
- Stuck recovery: `[ANALYSIS_TIMEOUT] Analiza trwała zbyt długo i została przerwana.`

Broker exception headers and internal recovery details are never exposed in those messages.

For completed FULL analyses whose audio returned `NO_SPEECH` or `NO_AUDIO_TRACK`, `audioProb` remains
null and `details.audio` records an explicit source outcome:

```json
{"status": "NOT_APPLICABLE", "reason": "NO_SPEECH", "message": "..."}
```

`reason` is `NO_SPEECH` or `NO_AUDIO_TRACK`, matching the accepted audio error code.
This marker has no audio verdict, confidence, model version, metadata or artifact
arrays. FULL waits for successful video and then uses the video score alone for its
verdict and distance confidence; completed UI/PDF explain that basis. A successful
two-source FULL uses four-state (noisy-OR) fusion, see the [fusion contract](./fusion-contract.md);
`FUSION_STRATEGY=linear-v1` restores the legacy 0.6/0.4 aggregation. AUDIO `NO_SPEECH` and `NO_AUDIO_TRACK` remain
FAILED; all other unaccepted required-source failures remain fatal for FULL.

`verdict` is `UNCERTAIN` only when either (1) conformal fusion is enabled and the calibrated
prediction set contains both labels or none, or (2) the `av_sync` corroboration guard is enabled
and audio-visual desynchronisation alone would tip the verdict without an independent video or audio
score above the threshold. Both are disabled by default, so the backend emits only `FAKE` / `REAL`
until enabled. `confidence` is always `2·|p − 0.5|` of the applied score, also for `UNCERTAIN`
(a margin, not a calibrated probability).

`fusionDetails` is the Orchestrator's fused outcome, written once by the terminal transition.
Its shape (`version`, `configVersion`, `appliedStrategy`, `basis`, `inputs`, `params`, `states`,
`pFake`, `linearProb`, `decisionThreshold`, `conformal`, `corroboration`, `reliability`) is defined in
[`fusion-contract.md`](./fusion-contract.md#rest-fusiondetails). It is diagnostic: clients render
`verdict`/`confidence`, and must tolerate `null` and unknown keys.

`details` groups per-source detector results under `video` / `audio` keys (only the
sources that have reported are present). Ordinary result entries may carry `modelVersion` (string),
`confidence` (number 0..1 — the **detector's own** confidence, computed with its
specific threshold and formula; distinct from the top-level `confidence` which is the
Orchestrator's aggregate), `verdict` (`FAKE` | `REAL` — the detector's individual
verdict before aggregation), `gradcamUrls` (array of ready-to-fetch artifact endpoint
paths — what clients should use), `gradcamKeys` (the raw object keys in
`analysis-artifacts`, kept for audit) and `metadata` (detector-defined free-form
object, snake_case keys; see [`amqp-messages.md`](./amqp-messages.md) for the audio
fields and the segment cap). Entries may also carry the optional, validated fusion evidence
`rawLogit`, `reliability`, `benignProcessing`, `avSync` and `modalityVerdict`
(see [`fusion-contract.md`](./fusion-contract.md)); clients must tolerate their absence.
They do not affect the top-level `verdict`.

## Realtime progress (SSE)

### `GET /api/analysis/{id}/stream`

Server-Sent Events stream of progress + final result for one analysis (replaces the
earlier, unimplemented STOMP topic).

```
Accept: text/event-stream
Authorization: Bearer <token>
```

`200 OK` (`text/event-stream`) for the owner. `404 Not Found` at open time if the
analysis does not exist OR `userId != jwt.sub` (IDOR guard — never `403`). This open
check is repeated after registration; both reads are scoped to the owner, and events are then
pushed by `analysisId`. Exhausted SSE connection admission returns `429` with
`Retry-After: 5`. Defaults are 128 global, 4 per owner and 4 per analysis; retained
physical connections count until their writer and HTTP request both finish.
Both open-time `404` and `429` have empty bodies even with `Accept: text/event-stream`;
normal missing/foreign subscriptions do not log WARN. Async disconnect/timeout does
not write an error body or log ERROR.

Events:

```
event: progress
data: {"analysisId":"uuid","source":"video","progress":50,"stage":"INFERENCE","status":"PROCESSING"}

event: result
data: {"analysisId":"uuid","status":"COMPLETED","verdict":"FAKE","confidence":0.74}
```

- `progress` coalesces to the latest pending update per detector source; `source` is `video` | `audio`.
- `result` carries the terminal state (`COMPLETED` | `FAILED` | `CANCELLED`; `verdict`
  (`FAKE` | `REAL` | `UNCERTAIN`) and `confidence` are `null` unless `COMPLETED`). The event
  shape is unchanged; clients fetch `fusionDetails` with `GET /api/analysis/{id}`; the server closes the stream right
  after sending it. Opening a stream for an already-finished analysis queues its own `result`
  for delivery after MVC initialization, then closes. Slow connections can instead close
  without terminal delivery and use the GET reconciliation below.
- Comment lines (`: ...`) are sent ~every 15 s as a heartbeat to keep idle connections
  alive through proxies; clients ignore them.

**Subscription consistency:** `openStream` suspends any caller transaction. It reads an
owner-scoped scalar snapshot in a separate `REQUIRES_NEW`, `READ_COMMITTED` transaction,
registers the emitter, then repeats that committed read. The scalar projection bypasses
JPA's managed entity identity map; neither a caller's stale snapshot nor its uncommitted
terminal change can become a replay. Completion before registration is recovered by the
second read; completion afterwards reaches the registered emitter through the existing
after-commit publication. Replay targets only the new emitter. Broadcast terminal delivery
atomically detaches the current subscribers before sending and closing them, so it cannot
close a later subscriber without a result. Concurrent push and replay can race; a completed
mailbox accepts only one terminal event. Failed reads and disconnected emitters are removed.
Delivery uses independent bounded per-connection writers and fixed mailboxes. A dedicated
heartbeat/watchdog scheduler never writes HTTP responses. Routing removal or timeout alone
does not recycle capacity while a physical writer/request remains blocked. See
[SSE delivery](../reliability.md#sse-delivery).

**Client recovery:** both upload and result screens use `watchAnalysis`, a fetch-based SSE
client with a Bearer header. On EOF or a transient stream error without `result`, it immediately
performs a GET catch-up. A result event also stops SSE and loads the complete terminal resource
(the event omits details and errorMessage). If GET is still active or transiently fails, polling
uses delays of 0, 500, 1000, 2000, 4000, 8000, 16000, 30000 and 30000 ms: exactly nine reads
in the bounded recovery window. Each complete GET operation (including token refresh before fetch) has a 10-second timeout. Browser HTTP caching is
disabled for analysis GETs; active responses from the backend's 60-second Redis cache remain
retryable. The 91.5-second backoff window extends beyond that TTL. The result screen uses the
recovered full resource directly, avoiding an additional potentially stale GET.

The caller's AbortSignal stops the stream, pending reads and backoff and suppresses late
callbacks. HTTP 4xx other than 429 stop immediately (including missing/foreign analyses).
If bounded recovery still sees an active analysis, the client reopens SSE with a 5 s to 30 s
backoff and reads once when each reopened stream ends. It stops on a terminal resource or at
`createdAt + 7200 s`. Reaching this age shows an analysis waiting-time message on both screens,
separately from a connection failure; it does not cancel the backend analysis or assign FAILED.
A manual page refresh starts a new subscription. Native `EventSource` cannot send Authorization headers, and a token
in a query string would leak into logs.

**Regression coverage:** `AnalysisStreamCompletionIntegrationTest` runs automatically in the
orchestrator Maven suite against disposable PostgreSQL, with real transaction proxies and
commit/rollback boundaries. It forces completion before, between and after subscription reads,
retains a stale managed entity inside a repeatable-read caller, checks two simultaneous and one
late subscriber, and rejects a foreign owner. Registry tests cover emitter-specific replay,
registration during a broadcast and failed-delivery cleanup. Vitest covers the SSE transport,
both screen hooks, EOF/errors, stale active reads, backoff, nine-attempt exhaustion and abort.
These suites run in the existing CI Java and frontend jobs.

## HTTP status codes

| Code | Meaning                                                    |
|------|------------------------------------------------------------|
| 200  | OK                                                         |
| 201  | Created                                                    |
| 400  | Bad Request (validation `VALIDATION_FAILED`, or malformed body `MALFORMED_REQUEST`) |
| 405  | Method Not Allowed (`METHOD_NOT_ALLOWED`, `Allow` header) |
| 406  | Not Acceptable (empty body)                                |
| 415  | Unsupported Media Type (`UNSUPPORTED_MEDIA_TYPE`)          |
| 401  | Unauthorized (missing/invalid token)                       |
| 404  | Not Found (also IDOR — we never return 403)                |
| 409  | Conflict (e.g. cancel on an already-finished analysis)     |
| 413  | Payload Too Large (file exceeds limit)                     |
| 422  | Unprocessable Entity (e.g. invalid file format)            |
| 429  | Too Many Requests (rate limit / per-user concurrent uploads / queue backpressure) |
| 500  | Internal Server Error                                      |
| 503  | Service Unavailable (e.g. upload capacity, probe or temporary S3/database failure) |
