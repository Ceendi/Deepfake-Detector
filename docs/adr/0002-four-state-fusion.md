# ADR-0002: Four-state audio-visual fusion with shadow mode and UNCERTAIN

- **Status:** Accepted; shadow mode first, then the default strategy switched to `four-state`
  (see [Default switch](#default-switch))
- **Date:** 2026-12-08
- **Deciders:** Backend lead (Osoba 1); verdict thresholds and weights need sign-off from the
  model owners (Osoba 3 video, Osoba 4 audio) and the frontend owner (Osoba 2) for `UNCERTAIN`
- **Contract:** [`docs/contracts/fusion-contract.md`](../contracts/fusion-contract.md)

## Context

A FULL analysis has two independent detectors. Until now the Orchestrator combined them as
`0.6·p_video + 0.4·p_audio` and called `FAKE` above `0.5`. A weighted average assumes both
modalities look at the same evidence. They do not: a clip with a genuine face and a cloned
voice is fake even though the video detector is confident it is real. For `p_video = 0.05`,
`p_audio = 0.96` the average is `0.414`, so the analysis is reported `REAL` (the "real video, fake
audio" failure).

The detectors are being upgraded (calibrated logits, reliability signals, audio-visual sync
evidence), and the final models are not frozen yet. Scores are therefore uncalibrated, so any new
decision rule has to be measured on real traffic before it changes verdicts. At the same time
the product needs a way to say "inconclusive" instead of forcing a binary label when the
calibrated evidence supports both answers.

## Decision

1. **Model the joint state, not an average.** The Orchestrator computes a distribution over four
   states `{real, fake}video × {real, fake}audio` with a log-sum-exp parameterisation
   (temperatures, biases, an interaction term `gamma` and gated offsets `delta`), and
   `pFake = 1 − P(real video, real audio)`. With the default parameters this is exactly the
   noisy-OR `1 − (1 − p_v)(1 − p_a)`, which never reports `REAL` when either modality is
   confidently fake. A missing modality is marginalized explicitly; with default parameters the
   single-source path returns the source score unchanged, so VIDEO, AUDIO and FULL without audio
   keep their exact current verdicts and confidences.
2. **Shadow mode first.** `fusion.strategy` selects the applied score: `four-state` (default
   since the [default switch](#default-switch)) or `linear-v1` (the initial shadow-mode default,
   now the rollback). Both scores are always computed and stored in a new `fusion_details JSONB`
   column, written by the same conditional `UPDATE` (CAS) that completes the analysis. The
   impact of switching can be measured with SQL on real analyses before the default changes,
   and switching back is a configuration change, not a redeploy of code.
3. **Three-valued verdict.** The verdict set becomes `REAL | FAKE | UNCERTAIN`, enforced by a
   database `CHECK` constraint. `UNCERTAIN` is produced only by Mondrian split-conformal
   prediction over six buckets (fusion basis × input reliability) when both labels or none
   remain in the prediction set. It is disabled by default and needs all six calibrated
   thresholds to start; the frontend must handle `UNCERTAIN` before it is enabled.
4. **Evidence cannot convict alone.** Audio-visual desynchronisation may only tip a decision to
   `FAKE` when a modality independently exceeds the threshold; otherwise the result is
   `UNCERTAIN`. The guard is implemented and disabled until the evidence is calibrated.
5. **Configuration is validated at startup.** Non-finite or out-of-range parameters, an
   incomplete conformal table or an unknown bucket stop the Orchestrator instead of silently
   changing verdicts.

The fusion is a pure, deterministic function inside the existing terminal transition. Outbox,
idempotency, retries, DLQ, stuck recovery and the AMQP topology are unchanged. Historical rows are
not backfilled (`fusionDetails: null`).

## Consequences

### Positive

- Fixes the "real video, fake audio" blind spot (`four-state` is the default), and documents
  the legacy behaviour through the stored `linearProb`.
- A data-driven switch: `pFake` and `linearProb` are stored for every completed analysis.
- A versioned, self-describing record (`version`, `configVersion`, parameters, bucket) for
  audits, PDF reports and later calibration.
- Calibration (temperatures, biases, conformal thresholds) is configuration, not code.

### Negative / accepted trade-offs

- **Two weak signals add up.** On uncalibrated scores the noisy-OR reports `0.30 / 0.30` as
  `0.51 → FAKE`. `analysis_verdicts_total{verdict, basis}` tracks the resulting verdict mix; the
  decision threshold is configurable.
- **`confidence` keeps its old meaning** (`2·|p − 0.5|`), also for `UNCERTAIN` and a non-default
  threshold. It is a margin, not a calibrated probability.
- **REST and UI change** even before any verdict changes: `verdict` may be `UNCERTAIN`,
  `verdicts.uncertain` is added to the stats (`fake + real + uncertain == completed`) and the
  response gains `fusionDetails`.
- **Scale coupling.** Raw detector logits are accepted but ignored (`use-raw-logit=false`) until
  they are calibrated on the `prob_fake` scale; enabling them earlier would move decisions.

## Default switch

The second step makes `four-state` the default (`fusion.strategy`, env `FUSION_STRATEGY`). Only
two-source FULL analyses change: with the uncalibrated defaults they are decided by the noisy-OR,
so a verdict can only move from `REAL` to `FAKE` (noisy-OR ≥ max(p_v, p_a) ≥ the weighted
average). VIDEO, AUDIO and FULL without audio keep identical verdicts and confidences.
Conformal `UNCERTAIN` and the `av_sync` guard stay disabled.

- **Rollback:** set `FUSION_STRATEGY=linear-v1` and recreate the orchestrator container
  (`docker compose up -d --no-deps --force-recreate orchestrator` — plain `restart` keeps the old
  container environment), no code change. Both scores keep being stored, so the impact stays
  measurable in either direction.
- **Monitoring:** `analysis_verdicts_total{verdict, basis}` (see
  [`docs/contracts/metrics.md`](../contracts/metrics.md)) and the Grafana panel "Verdicts by basis"
  show the verdict mix per fusion basis, including `uncertain` for the later conformal band.

## Alternatives considered

### 1. Re-weight the linear average

Change `0.6 / 0.4` or the threshold. **Rejected:** any convex combination can be outvoted by one
confident modality, so the "real video, fake audio" case remains a blind spot.

### 2. Maximum of the two scores

`max(p_v, p_a)`. **Rejected:** it ignores corroboration between modalities and has no
probabilistic interpretation to calibrate or extend with reliability and conformal prediction.

### 3. Learned stacking model in the Orchestrator

A trained classifier over both scores and reliability features. **Deferred:** it needs
out-of-fold predictions from frozen models and adds a model artefact to the Orchestrator.
The four-state parameterisation keeps the calibration surface small (tens of parameters)
and stays a pure function.

### 4. Flip the default immediately

**Rejected** for the first step: it would change verdicts on uncalibrated scores without data;
shadow mode costs one JSONB column and gives that data. The flip followed as a separate,
configuration-reversible step ([Default switch](#default-switch)).

## References

- [`docs/contracts/fusion-contract.md`](../contracts/fusion-contract.md): formula, buckets, REST shape
- [`docs/contracts/rest-api.md`](../contracts/rest-api.md): `verdict`, `fusionDetails`, `verdicts.uncertain`
- `orchestrator/src/main/resources/db/migration/V9__fusion_details.sql`
