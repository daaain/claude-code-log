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
-- The UPDATE fills the column for every cached session from its cached
-- entries, by the rule `compute_session_data` applies: the largest
-- input + cache creation + cache read over the session's main-thread
-- (non-sidechain) assistant entries that carry usage, NULL when there is
-- none or it is 0. Repeats of a request carry the same usage, so the
-- maximum needs no deduplication. Filling it here, rather than marking
-- projects for a full refresh, also reaches archived projects (sources
-- gone), which no refresh ever visits again; a session whose files change
-- later is recomputed from its entries as usual.

ALTER TABLE sessions ADD COLUMN peak_context_tokens INTEGER;

UPDATE sessions
SET peak_context_tokens = (
    SELECT NULLIF(
        MAX(
            COALESCE(m.input_tokens, 0)
            + COALESCE(m.cache_creation_tokens, 0)
            + COALESCE(m.cache_read_tokens, 0)
        ),
        0
    )
    FROM messages m
    WHERE m.project_id = sessions.project_id
      AND m.session_id = sessions.session_id
      AND m.type = 'assistant'
      AND COALESCE(m._is_sidechain, 0) = 0
);
