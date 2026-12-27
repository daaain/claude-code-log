"""Tests for the Claude PR review workflow (.github/workflows/claude-pr-review.yml).

Each test runs a step's own shell, taken from the workflow file, against a fake `gh`. A mistake
there is hard to see on GitHub: the job log is public, so the steps say little on purpose.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).parent.parent
_WORKFLOW = _ROOT / ".github" / "workflows" / "claude-pr-review.yml"
_PROMPT = _ROOT / ".claude" / "commands" / "pr-review.md"
_REPORT_SCRIPT = _ROOT / ".github" / "scripts" / "report-private-findings.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq") or not shutil.which("bash"),
    reason="the steps are bash and jq, and run on ubuntu",
)

# Logs every call; answers GETs from $FAKE_GH/<name>.json through the caller's own --jq filter,
# and keeps what a write sends on stdin. Fails a call that matches $FAKE_GH_FAIL,
# and a submission whose body contains $FAKE_GH_REJECT. <name>.page2.json needs --paginate.
_FAKE_GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE_GH/calls"
if [ -n "${FAKE_GH_FAIL-}" ] && [[ "$*" == *"$FAKE_GH_FAIL"* ]]; then
  echo "gh: failed: $*" >&2; exit 1
fi
case "$*" in
  *"--body-file -"* | *"--input -"*)
    body=$(cat; printf x); body=${body%x}
    [ -z "${FAKE_GH_REJECT-}" ] || [[ "$body" != *"$FAKE_GH_REJECT"* ]] || exit 1
    printf '%s' "$body" >>"$FAKE_GH/sent"; exit 0 ;;
  *"/comments?"*) file=comments.json ;;
  *"/security-advisories?state="*) args=$*; args=${args#*state=}; file=${args%%&*}.json ;;
  *) file=empty.json ;;
esac
next=
[[ "$*" != *--paginate* ]] || next=$FAKE_GH/${file%.json}.page2.json
while [ $# -gt 0 ]; do [ "$1" = --jq ] && filter=$2; shift; done
if [ -f "$FAKE_GH/$file" ]; then jq -r "$filter" "$FAKE_GH/$file"; else echo '[]' | jq -r "$filter"; fi
[ ! -f "$next" ] || jq -r "$filter" "$next"
"""


def _job() -> dict[str, Any]:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["review"]


def _steps() -> dict[str, dict[str, Any]]:
    return {step["name"]: step for step in _job()["steps"]}


class _Runner:
    """Runs a workflow step (or a script) in `cwd` with the fake `gh` first on PATH."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "gh"
        self.dir.mkdir()
        gh = self.dir / "gh"
        gh.write_text(_FAKE_GH, encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.execution_file = tmp_path / "execution.json"

    def run(
        self, script: str, cwd: Path, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=cwd,
            env={
                **os.environ,
                "PATH": f"{self.dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_GH": str(self.dir),
                "GITHUB_REPOSITORY": "o/r",
                "EXECUTION_FILE": str(self.execution_file),
                **env,
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def step(
        self, name: str, cwd: Path, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return self.run(_steps()[name]["run"], cwd, **{**_job().get("env", {}), **env})

    def claude_returned(self, structured_output: Any) -> None:
        messages = [
            {"type": "assistant", "message": {"content": []}},
            {"type": "result", "structured_output": structured_output},
        ]
        self.execution_file.write_text(json.dumps(messages), encoding="utf-8")

    @property
    def sent(self) -> str:
        path = self.dir / "sent"
        return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.fixture
def runner(tmp_path: Path) -> _Runner:
    return _Runner(tmp_path)


_GIT_CONFIG = [
    *("-c", "user.name=t"),
    *("-c", "user.email=t@example.com"),
    *("-c", "commit.gpgsign=false"),
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *_GIT_CONFIG, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, file: str, text: str, message: str) -> str:
    (repo / file).write_text(text, encoding="utf-8")
    _git(repo, "add", file)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


class _PullRequest:
    """An origin with a PR branch, checked out as the action does: the merge commit, depth 2."""

    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "-b", "main")
        _git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        _git(self.origin, "config", "uploadpack.allowFilter", "true")
        _commit(self.origin, "base.txt", "base\n", "base")
        _git(self.origin, "checkout", "-qb", "pr")
        self.first = _commit(self.origin, "one.txt", "one\n", "first push")
        self.checkout = tmp_path / "checkout"

    def push(self, file: str, text: str, message: str) -> str:
        _git(self.origin, "checkout", "-q", "pr")
        return _commit(self.origin, file, text, message)

    def move_base(self) -> None:
        _git(self.origin, "checkout", "-q", "main")
        _commit(self.origin, "other.txt", "other\n", "someone else's work")

    def check_out(self) -> Path:
        _git(self.origin, "checkout", "-q", "-B", "merge", "main")
        _git(self.origin, "merge", "-q", "--no-ff", "-m", "merge", "pr")
        url = self.origin.as_uri()
        _git(
            self.origin.parent,
            *("clone", "-q", "--depth", "2", "--branch", "merge", url, "checkout"),
        )
        return self.checkout

    @property
    def head(self) -> str:
        return _git(self.origin, "rev-parse", "pr")


@pytest.fixture
def pull_request(tmp_path: Path) -> _PullRequest:
    return _PullRequest(tmp_path)


def _comment(login: str, association: str, body: str) -> dict[str, Any]:
    return {"user": {"login": login}, "author_association": association, "body": body}


def _review(sha: str) -> str:
    return f"Looks good.\n\n<sub>Claude PR review · reviewed up to `{sha}`</sub>\n"


class TestChangesSinceLastReview:
    STEP = "Fetch the changes since the last review"

    def _since(
        self, runner: _Runner, pr: _PullRequest, comments: list[dict[str, Any]]
    ) -> tuple[str, str]:
        (runner.dir / "comments.json").write_text(json.dumps(comments), "utf-8")
        checkout = pr.check_out()
        result = runner.step(self.STEP, checkout, NUMBER="1", HEAD_SHA=pr.head)
        assert result.returncode == 0, result.stderr
        diff = checkout / ".pr-review-since.diff"
        return (
            (checkout / ".pr-review-since.md").read_text(encoding="utf-8"),
            diff.read_text(encoding="utf-8") if diff.exists() else "",
        )

    def test_first_pass(self, runner: _Runner, pull_request: _PullRequest) -> None:
        since, _ = self._since(runner, pull_request, [])
        assert "a first pass" in since

    def test_nothing_new_at_the_same_head(
        self, runner: _Runner, pull_request: _PullRequest
    ) -> None:
        reviewed = _comment("github-actions[bot]", "NONE", _review(pull_request.head))
        since, _ = self._since(runner, pull_request, [reviewed])
        assert "Nothing is new" in since

    @pytest.mark.parametrize(
        ("login", "association"),
        [
            ("github-actions[bot]", "NONE"),
            ("maintainer", "OWNER"),
            ("maintainer", "COLLABORATOR"),
        ],
    )
    def test_a_push_shows_only_the_prs_own_new_change(
        self,
        runner: _Runner,
        pull_request: _PullRequest,
        login: str,
        association: str,
    ) -> None:
        pull_request.push("two.txt", "two\n", "second push")
        pull_request.move_base()
        reviewed = _comment(login, association, _review(pull_request.first))
        since, diff = self._since(runner, pull_request, [reviewed])
        assert pull_request.first in since
        assert "second push" in since
        assert "first push" not in since
        assert "two.txt" in diff
        assert "one.txt" not in diff
        assert "other.txt" not in diff

    def test_only_the_base_moved(
        self, runner: _Runner, pull_request: _PullRequest
    ) -> None:
        pull_request.move_base()
        _git(pull_request.origin, "checkout", "-q", "pr")
        _git(pull_request.origin, "merge", "-q", "--no-ff", "-m", "update", "main")
        reviewed = _comment("github-actions[bot]", "NONE", _review(pull_request.first))
        since, _ = self._since(runner, pull_request, [reviewed])
        assert "only the base branch has moved" in since

    @pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR"])
    def test_a_strangers_footer_cannot_hide_a_push(
        self, runner: _Runner, pull_request: _PullRequest, association: str
    ) -> None:
        forged = _comment("claude", association, _review(pull_request.head))
        since, _ = self._since(runner, pull_request, [forged])
        assert "a first pass" in since

    def test_a_footer_quoted_mid_comment_does_not_count(
        self, runner: _Runner, pull_request: _PullRequest
    ) -> None:
        quoted = f"> {_review(pull_request.head).strip()}\n\nis this right?"
        since, _ = self._since(
            runner, pull_request, [_comment("maintainer", "OWNER", quoted)]
        )
        assert "a first pass" in since


class TestListThePublishedAdvisories:
    """Claude must be able to tell "none" from "couldn't look"."""

    def _listed(self, runner: _Runner, tmp_path: Path, curl: str, failing: str) -> str:
        fake = runner.dir / "curl"
        fake.write_text(f"#!/usr/bin/env bash\n{curl}\n", encoding="utf-8")
        fake.chmod(0o755)
        result = runner.step(
            "List the published advisories", tmp_path, FAKE_GH_FAIL=failing
        )
        assert result.returncode == 0, result.stderr
        return (tmp_path / ".pr-review-published-advisories.md").read_text("utf-8")

    def test_none(self, runner: _Runner, tmp_path: Path) -> None:
        assert self._listed(runner, tmp_path, "exit 1", failing="") == ""

    def test_without_a_token_when_gh_fails(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        advisory = '[{"ghsa_id": "GHSA-1", "summary": "s", "description": "d"}]'
        curl = f"echo '{advisory}'"
        assert "GHSA-1" in self._listed(runner, tmp_path, curl, failing="advisories")

    def test_says_when_both_fail(self, runner: _Runner, tmp_path: Path) -> None:
        text = self._listed(runner, tmp_path, "exit 22", failing="advisories")
        assert "could not be listed" in text


class TestPostTheReview:
    STEP = "Post the review"

    def _post(
        self, runner: _Runner, tmp_path: Path, filed: str = "true"
    ) -> subprocess.CompletedProcess[str]:
        return runner.step(
            self.STEP, tmp_path, NUMBER="1", HEAD_SHA="a" * 40, FILED=filed
        )

    def test_posts_the_review_with_a_footer_the_next_run_can_read(
        self, runner: _Runner, tmp_path: Path, pull_request: _PullRequest
    ) -> None:
        runner.claude_returned({"review": "## Fine\n\n`a` $b", "private_findings": []})
        head = pull_request.head
        result = runner.step(
            self.STEP, tmp_path, NUMBER="1", HEAD_SHA=head, FILED="true"
        )
        assert result.returncode == 0, result.stderr
        assert runner.sent.startswith("## Fine\n\n`a` $b\n")

        posted = _comment("github-actions[bot]", "NONE", runner.sent)
        (runner.dir / "comments.json").write_text(json.dumps([posted]), "utf-8")
        checkout = pull_request.check_out()
        runner.step(
            TestChangesSinceLastReview.STEP, checkout, NUMBER="1", HEAD_SHA=head
        )
        since = (checkout / ".pr-review-since.md").read_text(encoding="utf-8")
        assert "Nothing is new" in since

    # Claude's own text may end with a footer, which mustn't stand in for the workflow's.
    @pytest.mark.parametrize("own_footer", [False, True])
    def test_leaves_the_push_to_the_next_run_when_filing_did_not_finish(
        self,
        runner: _Runner,
        tmp_path: Path,
        pull_request: _PullRequest,
        own_footer: bool,
    ) -> None:
        head = "a" * 40
        review = _review(head) if own_footer else "Fine."
        runner.claude_returned({"review": review, "private_findings": [_FINDING]})
        result = self._post(runner, tmp_path, filed="")
        assert result.returncode == 0, result.stderr
        assert runner.sent.startswith(review.strip())
        assert "SECRET" not in runner.sent + result.stdout + result.stderr

        posted = _comment("github-actions[bot]", "NONE", runner.sent)
        (runner.dir / "comments.json").write_text(json.dumps([posted]), "utf-8")
        checkout = pull_request.check_out()
        runner.step(
            TestChangesSinceLastReview.STEP, checkout, NUMBER="1", HEAD_SHA=head
        )
        since = (checkout / ".pr-review-since.md").read_text(encoding="utf-8")
        assert "a first pass" in since

    def test_runs_after_private_findings_are_filed(self) -> None:
        # The footer tells the next run this push is done. Posted first, it would lose a finding
        # whose filing then failed, or was cancelled by a new push.
        steps = _steps()
        names = list(steps)
        filing = steps["File private findings"]
        assert names.index("File private findings") < names.index(self.STEP)
        assert (
            steps[self.STEP]["env"]["FILED"]
            == f"${{{{ steps.{filing['id']}.outputs.filed }}}}"
        )
        assert "!cancelled()" in steps[self.STEP]["if"]  # not skipped by a failure

    def test_posts_nothing_for_an_empty_review(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned({"review": " \n", "private_findings": []})
        result = self._post(runner, tmp_path)
        assert result.returncode == 0, result.stderr
        assert runner.sent == ""

    def test_fails_when_there_is_no_structured_output(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned(None)
        assert self._post(runner, tmp_path).returncode != 0
        assert runner.sent == ""

    def test_never_mentions_a_private_finding(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned({"review": "Fine.", "private_findings": [_FINDING]})
        result = self._post(runner, tmp_path)
        assert "SECRET" not in runner.sent + result.stdout + result.stderr


_FINDING = {
    "path": "./claude_code_log/x.py",
    "symbol": " Class.method ",
    "cwe": "cwe-79",
    "severity": "medium",
    "summary": "SECRET summary",
    "description": "SECRET description",
}


class TestReportPrivateFindings:
    def _report(
        self, runner: _Runner, tmp_path: Path, failing: str = "", rejecting: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return runner.run(
            f'bash "{_REPORT_SCRIPT}"',
            tmp_path,
            PR_NUMBER="7",
            HEAD_SHA="a" * 40,
            FAKE_GH_FAIL=failing,
            FAKE_GH_REJECT=rejecting,
        )

    def test_files_a_finding_and_logs_nothing_about_it(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned({"review": "", "private_findings": [_FINDING]})
        result = self._report(runner, tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout + result.stderr == ""
        report = json.loads(runner.sent)
        assert report["summary"] == "SECRET summary"
        assert report["cwe_ids"] == ["CWE-79"]
        package = report["vulnerabilities"][0]["package"]
        assert package == {"ecosystem": "pip", "name": "claude-code-log"}
        fingerprint = "`claude_code_log/x.py::Class.method::CWE-79`"
        assert report["description"].endswith(f"Fingerprint: {fingerprint}")

    # A published one was fixed, so finding it again means the fix is incomplete.
    @pytest.mark.parametrize(
        ("state", "filed"),
        [("triage", 0), ("draft", 0), ("closed", 0), ("published", 1)],
    )
    def test_skips_a_finding_an_unpublished_advisory_carries(
        self, runner: _Runner, tmp_path: Path, state: str, filed: int
    ) -> None:
        known = "Fingerprint: `claude_code_log/x.py::Class.method::CWE-79`"
        (runner.dir / f"{state}.json").write_text(
            json.dumps([{"description": f"text\n{known}"}]), "utf-8"
        )
        runner.claude_returned({"review": "", "private_findings": [_FINDING]})
        assert self._report(runner, tmp_path).returncode == 0
        assert runner.sent.count("SECRET summary") == filed

    def test_reads_every_page_of_the_advisories(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        known = "Fingerprint: `claude_code_log/x.py::Class.method::CWE-79`"
        (runner.dir / "closed.page2.json").write_text(
            json.dumps([{"description": known}]), "utf-8"
        )
        runner.claude_returned({"review": "", "private_findings": [_FINDING]})
        assert self._report(runner, tmp_path).returncode == 0
        assert runner.sent == ""

    # GitHub turning one down, every run, must not keep the ones after it from being filed.
    @pytest.mark.parametrize("bad", [{"summary": "REJECTED"}, {"symbol": ["x"]}])
    def test_one_bad_finding_does_not_hold_up_the_next(
        self, runner: _Runner, tmp_path: Path, bad: dict[str, Any]
    ) -> None:
        findings = [{**_FINDING, **bad}, {**_FINDING, "symbol": "other"}]
        runner.claude_returned({"review": "", "private_findings": findings})
        result = self._report(runner, tmp_path, rejecting="REJECTED")
        assert runner.sent.count("SECRET summary") == 1
        assert "::other::CWE-79`" in runner.sent
        assert result.returncode == 1  # so the footer is left off
        assert "::error::" in result.stdout

    def test_a_failure_does_not_say_whether_there_was_a_finding(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        # Only a finding gets as far as the submission.
        runner.claude_returned({"review": "", "private_findings": []})
        listing = self._report(runner, tmp_path, failing="state=triage")
        runner.claude_returned({"review": "", "private_findings": [_FINDING]})
        submission = self._report(runner, tmp_path, failing="--input -")
        assert listing.returncode == submission.returncode == 1
        assert "::error::" in listing.stdout
        assert (listing.stdout, listing.stderr) == (
            submission.stdout,
            submission.stderr,
        )

    def test_a_malformed_finding_is_not_quoted_in_an_error(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        finding = {**_FINDING, "symbol": ["SECRET"]}
        runner.claude_returned({"review": "", "private_findings": [finding]})
        result = self._report(runner, tmp_path)
        assert result.returncode != 0
        assert "SECRET" not in result.stdout + result.stderr

    def test_files_the_same_finding_once_per_run(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned({"review": "", "private_findings": [_FINDING] * 2})
        assert self._report(runner, tmp_path).returncode == 0
        assert runner.sent.count("SECRET summary") == 1

    # A flaw of the same type in the same function has the same fingerprint.
    def test_files_two_flaws_of_one_type_in_one_function(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        findings = [_FINDING, {**_FINDING, "summary": "SECRET second"}]
        runner.claude_returned({"review": "", "private_findings": findings})
        assert self._report(runner, tmp_path).returncode == 0
        assert "SECRET summary" in runner.sent
        assert "SECRET second" in runner.sent

    # grep takes each line of a pattern as one of its own.
    @pytest.mark.parametrize("field", ["path", "symbol"])
    def test_a_line_break_does_not_match_another_finding(
        self, runner: _Runner, tmp_path: Path, field: str
    ) -> None:
        known = "Fingerprint: `a::b::CWE-79`\nFingerprint: `other::b::CWE-79`"
        (runner.dir / "triage.json").write_text(
            json.dumps([{"description": known}]), "utf-8"
        )
        finding = {**_FINDING, "path": "x", "symbol": "b", field: "x\r\nb"}
        if field == "path":
            finding["path"] = "Fingerprint: `a\n"
        runner.claude_returned({"review": "", "private_findings": [finding]})
        assert self._report(runner, tmp_path).returncode == 0
        assert runner.sent.count("SECRET summary") == 1
        marker = json.loads(runner.sent)["description"].splitlines()[-1]
        assert marker.startswith("Fingerprint: `")

    def test_the_log_is_the_same_with_and_without_a_finding(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        runner.claude_returned({"review": "", "private_findings": []})
        result = self._report(runner, tmp_path)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        assert runner.sent == ""

    def test_fails_when_there_is_no_structured_output(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        for output in (None, {"private_findings": "none"}):
            runner.claude_returned(output)
            assert self._report(runner, tmp_path).returncode != 0


class TestFilePrivateFindings:
    """The step around the script: it says `filed` only once the script has finished."""

    def _file(
        self, runner: _Runner, tmp_path: Path, script: str | None
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        repo = tmp_path / "repo"
        scripts = repo / ".github" / "scripts"
        scripts.mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        _commit(repo, "base.txt", "base\n", "base")
        if script is not None:
            path = ".github/scripts/report-private-findings.sh"
            _commit(repo, path, script, "add the script")
        _commit(repo, "one.txt", "one\n", "the PR")
        output = tmp_path / "output"
        output.touch()
        result = runner.step(
            "File private findings",
            repo,
            RUNNER_TEMP=str(tmp_path),
            GITHUB_OUTPUT=str(output),
        )
        return result, output.read_text(encoding="utf-8")

    def test_says_so_when_filed(self, runner: _Runner, tmp_path: Path) -> None:
        result, output = self._file(runner, tmp_path, "true\n")
        assert (result.returncode, output) == (0, "filed=true\n")

    def test_does_not_when_filing_fails(self, runner: _Runner, tmp_path: Path) -> None:
        result, output = self._file(runner, tmp_path, "exit 1\n")
        assert result.returncode == 1
        assert output == ""

    def test_does_not_without_a_script_on_the_base(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        # The same with and without a finding: a job that only failed on one would reveal it.
        shown = []
        for number, findings in enumerate([[], [_FINDING]]):
            runner.claude_returned({"review": "", "private_findings": findings})
            work = tmp_path / str(number)
            work.mkdir()
            result, output = self._file(runner, work, None)
            assert (result.returncode, output) == (0, "")
            shown.append(result.stdout)
        assert shown[0] == shown[1]


class TestUsageSummary:
    def test_names_only_known_tools(self, runner: _Runner, tmp_path: Path) -> None:
        calls = [
            {"type": "tool_use", "id": str(i), "name": name}
            for i, name in enumerate(["Read", "Read", "Bash", "SECRET", "SECRET.b"])
        ]
        failed = {"type": "tool_result", "tool_use_id": "3", "is_error": True}
        messages = [
            {"type": "assistant", "message": {"content": calls}},
            {"type": "user", "message": {"content": [failed]}},
            {"type": "result", "num_turns": 2},
        ]
        runner.execution_file.write_text(json.dumps(messages), encoding="utf-8")
        summary = tmp_path / "summary"
        result = runner.step(
            "Usage summary", tmp_path, GITHUB_STEP_SUMMARY=str(summary)
        )
        assert result.returncode == 0 and result.stderr == ""
        text = summary.read_text(encoding="utf-8")
        assert "SECRET" not in text
        assert "| Read | 2 | 0 |" in text
        assert "| Bash | 1 | 0 |" in text
        assert "| other tool | 2 | 1 |" in text


class TestShowRefusedToolCalls:
    """The log is public, and Claude chooses every word of a refused call."""

    def _shown(self, runner: _Runner, tmp_path: Path, *denials: dict[str, Any]) -> str:
        messages = [{"type": "result", "permission_denials": list(denials)}]
        runner.execution_file.write_text(json.dumps(messages), encoding="utf-8")
        result = runner.step("Show refused tool calls", tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        return result.stdout.strip()

    @pytest.mark.parametrize(
        ("command", "shown"),
        [
            ("git diff HEAD~1 -- SECRET.py", "Bash: git diff"),
            ("git SECRET", "Bash: git"),
            ("gh pr comment 1 --body SECRET", "Bash: gh pr comment"),
            ("gh pr SECRET", "Bash: gh pr"),
            ("gh SECRET", "Bash: gh"),
            ("gh api repos/o/r/SECRET", "Bash: gh api"),
            ("cat claude_code_log/SECRET.py", "Bash: cat"),
            ("cd /SECRET/x && ls", "Bash: cd (chained, piped or redirected)"),
            ("python3 -c SECRET", "Bash: python3"),
            ("SECRET --flag", "Bash: other command"),
            ("./SECRET/run.sh", "Bash: other command"),
            ("X=SECRET cat y", "Bash: other command"),
            ("", "Bash: other command"),
        ],
    )
    def test_names_only_known_commands(
        self, runner: _Runner, tmp_path: Path, command: str, shown: str
    ) -> None:
        denial = {"tool_name": "Bash", "tool_input": {"command": command}}
        assert self._shown(runner, tmp_path, denial) == f"refused: {shown}"

    def test_names_only_known_tools(self, runner: _Runner, tmp_path: Path) -> None:
        shown = self._shown(
            runner,
            tmp_path,
            {"tool_name": "Read", "tool_input": {"file_path": "/SECRET"}},
            {"tool_name": "SECRET", "tool_input": {}},
        )
        assert shown.splitlines() == ["refused: Read", "refused: other tool"]

    def test_a_malformed_command_is_not_quoted_in_an_error(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        denial = {"tool_name": "Bash", "tool_input": {"command": ["SECRET"]}}
        assert self._shown(runner, tmp_path, denial) == "refused: Bash: other command"


class TestUnpackTheLibraries:
    STEP = "Unpack the libraries' source"

    def _unpack(
        self, runner: _Runner, tmp_path: Path, uv: str
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        fake = runner.dir / "uv"
        fake.write_text(f"#!/usr/bin/env bash\n{uv}\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            (checkout / name).write_text("", encoding="utf-8")
        temp = tmp_path / "temp"
        temp.mkdir()
        result = runner.step(
            self.STEP, checkout, RUNNER_TEMP=str(temp), GITHUB_WORKSPACE=str(checkout)
        )
        return result, checkout

    def test_runs_none_of_the_prs_code(self, runner: _Runner, tmp_path: Path) -> None:
        # Building a package runs its code, a `.venv` in the checkout names a Python for uv to
        # run, and uv's settings can name one to download. This job holds secrets.
        result, checkout = self._unpack(
            runner, tmp_path, 'echo "$PWD $*" >>"$FAKE_GH/uv-calls"'
        )
        assert result.returncode == 0, result.stderr
        export, install = (runner.dir / "uv-calls").read_text("utf-8").splitlines()
        for call in (export, install):
            assert not Path(call.split()[0]).is_relative_to(checkout.resolve())
            assert "--no-config" in call
            assert "--no-python-downloads" in call
        assert "--frozen" in export and "--no-emit-project" in export
        assert "--no-build" in install and "--require-hashes" in install

    @pytest.mark.parametrize(
        "uv", ["exit 1", 'mkdir -p "$GITHUB_WORKSPACE/.pr-review-libs/half"; exit 1']
    )
    def test_the_review_goes_ahead_without_them(
        self, runner: _Runner, tmp_path: Path, uv: str
    ) -> None:
        result, checkout = self._unpack(runner, tmp_path, uv)
        assert result.returncode == 0, result.stderr
        assert "::warning::" in result.stdout
        assert not (checkout / ".pr-review-libs").exists()


class TestGuardGh:
    """`gh` contacts any host an argument names, and its --jq can print the job's token."""

    @pytest.fixture
    def guarded(self, runner: _Runner, tmp_path: Path) -> _Runner:
        sudo = runner.dir / "sudo"
        sudo.write_text('#!/usr/bin/env bash\nexec "$@"\n', encoding="utf-8")
        sudo.chmod(sudo.stat().st_mode | stat.S_IXUSR)
        result = runner.step(
            "Limit gh to this repository", tmp_path, RUNNER_TEMP=str(tmp_path)
        )
        assert result.returncode == 0, result.stderr
        return runner

    def _calls(self, runner: _Runner) -> str:
        path = runner.dir / "calls"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    @pytest.mark.parametrize(
        "command",
        [
            "gh pr view https://evil.example/o/r/pull/1",
            "gh pr diff https://evil.example/o/r/pull/1",
            "gh issue view 1 https://evil.example/o/r/issues/1",
            "gh pr view 1 -R evil.example/o/r",
            "gh pr view 1 -Revil.example/o/r",
            "gh pr view 1 -cR evil.example/o/r",
            "gh pr list --repo evil.example/o/r",
            "gh issue list --repo=evil.example/o/r",
            "gh pr view 1 --json=number --repo evil.example/o/r",
            "gh pr view 1 --json number --jq env.GH_TOKEN",
            "gh pr view 1 --json number --jq '$ENV | .GH_TOKEN'",
            "gh pr view 1 --json number '--jq=env'",
            "gh pr view 1 --json number -q 'env\n.GH_TOKEN'",
            "gh pr view 1 --json number '-qenv.GH_TOKEN'",
            "gh pr view 1 --template x",
        ],
    )
    def test_refuses(self, guarded: _Runner, tmp_path: Path, command: str) -> None:
        result = guarded.run(command, tmp_path)
        assert result.returncode == 2
        assert "refused" in result.stderr
        assert self._calls(guarded) == ""

    @pytest.mark.parametrize(
        "args",
        [
            "pr view 1 --json title,body --jq '.title, .environment'",
            "pr view 1 --comments",
            "pr diff 1 --name-only",
            "pr list --search 'in:title https://example.com' --state=all -L 5",
            "issue view 12",
            "issue list --label bug --json number --jq '.[].number'",
            # The workflow's own later steps
            "pr comment 1 --body-file - </dev/null",
            "api --paginate 'repos/o/r/x' --jq .",
        ],
    )
    def test_passes_the_rest_through(
        self, guarded: _Runner, tmp_path: Path, args: str
    ) -> None:
        result = guarded.run(f"gh {args}", tmp_path)
        assert "refused" not in result.stderr
        assert self._calls(guarded).startswith(args.split(" ")[0])

    def test_is_in_place_before_claude_starts(self) -> None:
        names = list(_steps())
        guard = names.index("Limit gh to this repository")
        assert guard < names.index("Run Claude PR review")

    def test_covers_every_gh_command_claude_may_run(self) -> None:
        args = _steps()["Run Claude PR review"]["with"]["claude_args"]
        guard = _steps()["Limit gh to this repository"]["run"]
        commands = re.findall(r"Bash\(gh ([a-z]+ [a-z]+):\*\)", args)
        assert commands
        assert all(f'"{command}"' in guard for command in commands)


class TestWhatClaudeMayDo:
    """The review reads text anyone on GitHub can write, in a job that holds secrets."""

    def _tools(self, flag: str) -> list[str]:
        args = _steps()["Run Claude PR review"]["with"]["claude_args"]
        return args.split(f'--{flag} "')[1].split('"')[0].split(",")

    def test_no_tool_can_send_a_file_or_url_out(self) -> None:
        allowed = self._tools("allowed-tools")
        assert not [t for t in allowed if "comment:" in t or "gh api" in t]
        for tool in ("WebFetch", "WebSearch"):  # a search query leaves the runner too
            assert tool not in allowed
            assert tool in self._tools("disallowed-tools")

    def test_reads_stay_in_the_checkout(self) -> None:
        # Under dontAsk a file tool that isn't listed still reads the working directory, and only
        # that; listing one bare opens the whole runner, /proc included.
        allowed = self._tools("allowed-tools")
        assert not [t for t in allowed if t.split("(")[0] in {"Read", "Glob", "Grep"}]
        args = _steps()["Run Claude PR review"]["with"]["claude_args"]
        assert "--permission-mode dontAsk" in args
        env = _steps()["Run Claude PR review"]["env"]
        assert "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in env  # it turns dontAsk off
        assert "Read(./.git/**)" in self._tools("disallowed-tools")

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        for step in _steps().values():
            if "uses" in step:
                ref = step["uses"].split("@")[1]
                assert len(ref) == 40 and int(ref, 16)

    # With it on, the action prints private findings to the public log.
    def test_nothing_runs_with_debug_logging(
        self, runner: _Runner, tmp_path: Path
    ) -> None:
        name, step = next(iter(_steps().items()))
        assert step["if"] == "runner.debug == '1'"
        assert runner.step(name, tmp_path).returncode == 1
        for (
            later
        ) in _steps().values():  # one that runs after a failure needs Claude's output
            condition = str(later.get("if", ""))
            if "cancelled()" in condition or "always()" in condition:
                assert re.search(r"steps\.(review|advisory-token)\.outputs", condition)

    def test_the_uv_that_runs_beside_the_secrets_is_pinned(self) -> None:
        version = _steps()["Install uv"]["with"]["version"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)

    def test_the_prompt_names_the_files_the_workflow_writes(self) -> None:
        prompt = _PROMPT.read_text(encoding="utf-8")
        for name in (
            ".pr-review-threads.md",
            ".pr-review-since.md",
            ".pr-review-since.diff",
            ".pr-review-published-advisories.md",
            ".pr-review-libs",
        ):
            assert name in prompt
            assert name in _WORKFLOW.read_text(encoding="utf-8")
