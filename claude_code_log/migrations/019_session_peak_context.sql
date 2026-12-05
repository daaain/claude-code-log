-- Per-session peak context
-- Migration: 019
-- Description: Add `peak_context_tokens` to `sessions`: the largest
-- context a single main-thread turn sent (input + cache creation + cache
-- read). The session totals cannot give it back: summed over every turn,
-- the cache reads count the same context again on each one, so a
-- session's "in" total says how long it ran, not how full it got.
--
-- NULLable with no default: NULL means unknown, and is not shown.
--
-- The UPDATE marks every project unfinished (its message total at 0, the
-- mark an interrupted refresh leaves), so the next run refreshes each
-- project in full once. That full refresh loads unchanged files from the
-- cached entries, not by re-parsing the JSONL, and rewrites every session
-- row it loads with the new column filled. Without it a session whose
-- files never change again would never get a value. Archived sessions
-- (source gone) keep NULL.

ALTER TABLE sessions ADD COLUMN peak_context_tokens INTEGER;
UPDATE projects SET total_message_count = 0;
