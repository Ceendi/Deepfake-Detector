-- Separate Flyway transaction from V9 so ADD CONSTRAINT releases ACCESS EXCLUSIVE first;
-- VALIDATE takes SHARE UPDATE EXCLUSIVE and allows concurrent reads and writes.
ALTER TABLE analysis VALIDATE CONSTRAINT chk_analysis_verdict;
