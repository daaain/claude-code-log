#!/usr/bin/env bash
# Files the Claude PR review's private findings (security flaws already on main or released) as
# private vulnerability reports, skipping any whose fingerprint an unpublished advisory carries.
#
# The job log is public, so nothing here prints anything about a finding, not even a count, and
# every run makes the same calls whether or not there is one, up to the submission. A submission
# that fails looks like any other failure: one message for them all, and no command's own errors,
# which can quote what they were given.
#
# Env: EXECUTION_FILE (claude-code-action's execution_file), GH_TOKEN (the advisory App's
# token), GITHUB_REPOSITORY, PR_NUMBER, HEAD_SHA.
set -euo pipefail

# The action writes the file whenever Claude ran, so no file means it didn't (a PR that changes
# the workflow is skipped).
if [[ -z ${EXECUTION_FILE:-} || ! -f $EXECUTION_FILE ]]; then
  echo "::notice::the review didn't run, so there is nothing to file"
  exit 0
fi

findings=$(jq -c '[.[] | select(.type == "result")] | last | .structured_output.private_findings
  | arrays' "$EXECUTION_FILE")
if [[ -z $findings ]]; then
  echo "::error::the review's structured output is missing from its execution file"
  exit 1
fi

exec 2>/dev/null
trap '[[ $? -eq 0 ]] || echo "::error::the private reporting step did not finish"' EXIT

# Published ones are left out: their flaw was fixed, so finding it again means the fix is
# incomplete, or a new flaw is in the same place. Either is worth one more report.
known=$(mktemp)
for state in triage draft closed; do
  gh api --paginate "repos/$GITHUB_REPOSITORY/security-advisories?state=$state&per_page=100" \
    --jq '.[].description // ""' >>"$known"
done

# One that can't be filed doesn't hold up the rest, but fails the step at the end, so the review
# isn't marked as done and the next run finds it again.
failed=
while read -r finding; do
  # shellcheck disable=SC2016 # jq variables and markdown backticks, not the shell's
  if ! report=$(jq -c --arg pr "$PR_NUMBER" --arg sha "$HEAD_SHA" '
      def line: gsub("\\s+"; " ") | gsub("^ | $"; ""); # grep below reads a marker by line
      (.path | line | ltrimstr("./") | ltrimstr("/")) as $path
      | (.symbol | line) as $symbol
      | (.cwe | ascii_upcase | gsub("\\s"; "")
         | if test("^CWE-[0-9]+$") then . else "CWE-UNKNOWN" end) as $cwe
      | "Fingerprint: `\($path)::\($symbol)::\($cwe)`" as $marker
      | {$marker, body: ({
          summary, severity,
          description: "\(.description)\n\n---\nReported by the Claude PR review of #\($pr) at `\($sha)`.\n\($marker)",
          vulnerabilities: [{package: {ecosystem: "pip", name: "claude-code-log"}}]
        } + (if $cwe == "CWE-UNKNOWN" then {} else {cwe_ids: [$cwe]} end))}' <<<"$finding"); then
    failed=1
    continue
  fi
  marker=$(jq -r '.marker' <<<"$report")
  if grep -qF -- "$marker" "$known"; then
    continue
  fi
  # Not added to the known ones: two flaws of one type in one function share a fingerprint. That
  # holds within a run only. A later one skips both once either is filed, as Claude words a finding
  # differently each time, so nothing else in it could tell them apart.
  jq -c '.body' <<<"$report" |
    gh api -X POST "repos/$GITHUB_REPOSITORY/security-advisories/reports" --input - >/dev/null ||
    failed=1
done < <(jq -c 'unique | .[]' <<<"$findings")
[[ -z $failed ]]
