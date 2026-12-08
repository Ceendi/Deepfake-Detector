-- Joint four-state fusion outcome, written once by the terminal CAS (docs/contracts/fusion-contract.md).
-- Per-source evidence stays in video_details/audio_details; this column only holds the fused result.
-- Historical rows keep NULL (no backfill).
ALTER TABLE analysis ADD COLUMN fusion_details JSONB;

-- Closed verdict set. Added NOT VALID here so ACCESS EXCLUSIVE stays metadata-only;
-- V10 runs VALIDATE CONSTRAINT in its own transaction under SHARE UPDATE EXCLUSIVE.
ALTER TABLE analysis ADD CONSTRAINT chk_analysis_verdict
    CHECK (verdict IS NULL OR verdict IN ('REAL', 'FAKE', 'UNCERTAIN')) NOT VALID;
