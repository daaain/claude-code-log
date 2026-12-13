-- Sessions' and projects' last activity
-- Migration: 020
-- Description: A session's `last_timestamp` (which orders recents) and a
-- project's `latest_timestamp` (its card's "last interaction") are now its
-- newest user, assistant or queue-operation entry other than a
-- compaction's summary (`is_activity_entry` in utils.py), not its newest
-- entry of any kind. Entries that report on a session rather than
-- continue it (turn durations, hook and away summaries, PR links, and
-- notices Claude Code appends to every running session at once, such as
-- a plugin being installed) made sessions untouched for days jump to the
-- top of recents.
--
-- The UPDATEs recompute, from the cached entries, the rows the old rule
-- wrote, archived projects (sources gone) included, which no refresh
-- visits again. A session or project with no activity entry keeps its
-- newest entry, as `compute_session_data` and `compute_project_aggregates`
-- do. The cache keeps entry timestamps to the second, so only a row the
-- old rule moved by at least a second is changed; the rest keep the full
-- precision a refresh gave them. A changed session's page sees its
-- timestamp differ from the one it was rendered with and renders once
-- more.
--
-- The one part of the rule SQL cannot apply is the compaction summary:
-- it is told by its text, and the cache stores entries compressed. A
-- session whose newest user entry is a summary keeps the summary's time
-- here until its project next refreshes, and leaves recents (three days)
-- in any case.

WITH activity AS (
    SELECT project_id, session_id, MAX(timestamp) AS last_activity
    FROM messages
    WHERE type IN ('user', 'assistant', 'queue-operation')
    GROUP BY project_id, session_id
)
UPDATE sessions
SET last_timestamp = activity.last_activity
FROM activity
WHERE activity.project_id = sessions.project_id
  AND activity.session_id = sessions.session_id
  AND substr(sessions.last_timestamp, 1, 19)
      > substr(activity.last_activity, 1, 19);

WITH activity AS (
    SELECT project_id, MAX(timestamp) AS last_activity
    FROM messages
    WHERE type IN ('user', 'assistant', 'queue-operation')
    GROUP BY project_id
)
UPDATE projects
SET latest_timestamp = activity.last_activity
FROM activity
WHERE activity.project_id = projects.id
  AND substr(projects.latest_timestamp, 1, 19)
      > substr(activity.last_activity, 1, 19);
