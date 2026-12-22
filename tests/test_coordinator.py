import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import coordinator
from app.github_client import fetch_pipeline
from app.issue_status import (
    BACKLOG,
    DONE,
    IN_PROGRESS,
    IN_REVIEW,
    OPERATOR_LABEL,
    TODO,
    NativeIssue,
    StatusAPIError,
)
from app.recovery import MERGE_CONFIRMATION_TIMEOUT_SECONDS, MERGE_PENDING

INITIAL_BODY = "**Done when:**\n- [ ] Добавлена инструкция.\n"
UPDATED_BODY = "**Done when:**\n- [ ] Добавлена инструкция по запуску.\n"
PR_URL = "https://github.com/acme/demo/pull/12"
CI_URL = "https://github.com/acme/demo/actions/runs/50/job/300"


class FakeReviewApp:
    def __init__(self):
        self.submissions = []
        self.fail_reviews = False

    def login(self):
        return "reviewer[bot]"

    def reviews(self, number):
        if self.fail_reviews:
            raise coordinator.GitHubAppAPIError(503, "temporary review API failure")
        assert number == 12
        return self.submissions[:]

    def submit(self, number, head, event, body):
        assert number == 12
        state = "APPROVED" if event == "APPROVE" else "CHANGES_REQUESTED"
        review = {
            "id": len(self.submissions) + 1,
            "user": {"login": self.login()}, "state": state, "commit_id": head, "body": body,
        }
        self.submissions.append(review)
        return review


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ("git", *args), cwd=cwd, stderr=subprocess.STDOUT, encoding="utf-8"
    ).strip()


class FakeCoordinatorApp:
    def __init__(self, pilot):
        self.pilot = pilot
        self.requests = []
        self.actors = []
        self.deleted_branches = []

    def request(self, path, method="GET", body=None):
        self.requests.append((path, method, body))
        route = path.lstrip("/")
        if route == "repos/acme/demo/pulls/12/update-branch":
            self.pilot.main_update_calls += 1
            root = self.pilot.coordinator.root
            branch = "feat/issue-11"
            update_worktree = self.pilot.directory / "wt-update-branch"
            git(root, "fetch", "origin", "main")
            git(root, "worktree", "add", "--detach", str(update_worktree), f"origin/{branch}")
            git(update_worktree, "merge", "--no-edit", "origin/main")
            git(update_worktree, "push", "origin", f"HEAD:refs/heads/{branch}")
            git(root, "worktree", "remove", str(update_worktree))
            self.pilot.pr_mergeable = "MERGEABLE"
            self.pilot.pr_merge_state = "CLEAN"
            return {"message": "Updated"}
        if route.endswith("/comments?per_page=100"):
            if self.pilot.api_error_route:
                raise RuntimeError("HTTP 503")
            return [{"body": comment} for comment in self.pilot.comments]
        if route == "repos/acme/demo/issues/11/labels" and method == "POST":
            self.pilot.labels.update((body or {}).get("labels", []))
            return [{"name": label} for label in self.pilot.labels]
        if route.startswith("repos/acme/demo/issues?"):
            visible = "state=all" in route or not self.pilot.closed
            return [*self.pilot.more_issues, *([self.pilot.issue_data()] if visible else [])]
        args = ["gh", "api", route, "--method", method, "-H", "X-GitHub-Api-Version: 2026-03-10"]
        for key, value in (body or {}).items():
            if isinstance(value, list):
                args.extend(("-f", f"{key}[]={value[0]}"))
            else:
                args.extend(("-f", f"{key}={value}"))
        output = self.pilot.run(*args, cwd=self.pilot.coordinator.root, capture=True)
        return json.loads(output)

    def comment(self, number, body):
        self.actors.append(("comment", number))
        if self.pilot.fail_ci_comment and body.startswith("Локальные проверки ruff и pytest прошли."):
            raise subprocess.CalledProcessError(1, ("app", "comment"), stderr="HTTP 503")
        if self.pilot.fail_pr_handoff_comment and body.startswith("PR "):
            raise subprocess.CalledProcessError(1, ("app", "comment"), stderr="HTTP 503")
        if self.pilot.fail_sent_branch_comment and body.startswith("Отправлена ветка feat/issue-11."):
            raise subprocess.CalledProcessError(1, ("app", "comment"), stderr="HTTP 503")
        self.pilot.comments.append(body)

    def create_pull_request(self, title, body, head, base):
        self.actors.append(("create_pr", title))
        self.pilot.pr_created += 1
        self.pilot.pr_title = title
        self.pilot.pr_body = body
        if isinstance(self.pilot, NativePilot) and self.pilot.auto_review:
            self.pilot.status = IN_REVIEW
        return {"html_url": PR_URL}

    def prepare_merge(self, number, head):
        return lambda: self.merge_pull_request(number, head)

    def merge_pull_request(self, number, head):
        self.actors.append(("merge_pr", number, head))
        self.pilot.merge_calls.append(("app", number, head, "squash"))
        if self.pilot.merge_error:
            raise coordinator.GitHubAppAPIError(405, self.pilot.merge_error)
        root = self.pilot.coordinator.root
        squash_worktree = self.pilot.directory / "wt-squash"
        git(root, "fetch", "origin", "main")
        git(root, "worktree", "add", "--detach", str(squash_worktree), "origin/main")
        git(squash_worktree, "merge", "--squash", head)
        git(squash_worktree, "commit", "--no-gpg-sign", "-m", "Squash PR")
        self.pilot.squash_commit = git(squash_worktree, "rev-parse", "HEAD")
        git(squash_worktree, "push", "origin", "HEAD:refs/heads/main")
        git(root, "worktree", "remove", str(squash_worktree))
        self.pilot.merged_head = head
        self.pilot.closed = True
        if isinstance(self.pilot, NativePilot):
            self.pilot.status = DONE
        return {"merged": True, "sha": self.pilot.squash_commit}

    def delete_branch(self, branch, expected_head):
        remote = self.pilot.directory / "remote.git"
        ref = f"refs/heads/{branch}"
        git(self.pilot.coordinator.root, f"--git-dir={remote}", "update-ref", "-d", ref, expected_head)
        self.deleted_branches.append((branch, expected_head))

class Pilot:
    def __init__(self, directory: Path, mode: str = "labels"):
        self.directory = directory
        repo = directory / "repo"
        repo.mkdir()
        remote = directory / "remote.git"
        git(directory, "init", "--bare", "--initial-branch", "main", str(remote))
        git(repo, "init", "--initial-branch", "main")
        git(repo, "config", "user.name", "Coordinator test")
        git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("Before\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "--no-gpg-sign", "-m", "Initial commit")
        # Use the local Git transport without starting a shell in the Windows sandbox.
        remote_path = remote.as_posix().replace("%", "%%").replace(" ", "% ")
        git(repo, "config", "protocol.ext.allow", "always")
        git(repo, "remote", "add", "origin", f"ext::git %s {remote_path}")
        git(repo, "push", "-u", "origin", "main")
        self.coordinator = coordinator.Coordinator(repo, "acme/demo", "fake-codex", mode=mode)
        self.coordinator.state_dir.mkdir()
        self.worktree = directory / "wt-issue-11"
        self.status = coordinator.TODO
        self.body = INITIAL_BODY
        self.change_during_run = False
        self.called_codex = False
        self.checked = []
        self.pr_title = ""
        self.pr_body = ""
        self.prompt = ""
        self.development_runs = 0
        self.fail_codex = False
        self.review_runs = 0
        self.review_outcome = "approved"
        self.review_author = "developer"
        self.check_bucket = "pass"
        self.check_error = False
        self.ci_log_error = False
        self.fail_push = False
        self.fail_ci_comment = False
        self.fail_check = False
        self.api_error_route = ""
        self.fail_sent_branch_comment = False
        self.fail_pr_handoff_comment = False
        self.fail_review_transition = False
        self.ci_watched = False
        self.labels = set()
        self.pr_created = 0
        self.merge_calls = []
        self.closed = False
        self.merged_head = None
        self.squash_commit = None
        self.comments = []
        self.merge_error = None
        self.pr_mergeable = "MERGEABLE"
        self.pr_merge_state = "CLEAN"
        self.main_update_calls = 0
        self.developer_outcome = "completed"
        self.conflict_resolution = False
        self.coordinator_app = FakeCoordinatorApp(self)
        self.coordinator.coordinator_app = self.coordinator_app

    def run(self, *args, cwd, capture=False, input_text=None):
        if args[0] == "git":
            if self.fail_push and args[1:3] == ("push", "-u"):
                raise subprocess.CalledProcessError(1, args, stderr="fatal: unable to access origin")
            output = git(cwd, *args[1:])
            return output if capture else ""
        if args[0] == sys.executable:
            if self.fail_check:
                raise subprocess.CalledProcessError(1, args, stderr="test process stopped")
            self.checked.append(args[2])
            return ""
        if args[0] == "fake-codex":
            output = Path(args[args.index("--output-last-message") + 1])
            if "read-only" in args:
                self.review_runs += 1
                result = {"outcome": self.review_outcome, "summary": "Критерии проверены"}
                assert "Diff PR:" in input_text and "Done when" in input_text
            else:
                if self.fail_codex:
                    raise subprocess.CalledProcessError(1, args, stderr="Codex process stopped")
                self.called_codex = True
                self.prompt = input_text
                self.development_runs += 1
                text = (
                    "Main + After" if self.conflict_resolution
                    else "After" if self.development_runs == 1
                    else f"After iteration {self.development_runs}"
                )
                (cwd / "README.md").write_text(f"{text}\n", encoding="utf-8")
                result = {
                    "outcome": self.developer_outcome,
                    "why": "Порядок запуска координатора не описан." if self.development_runs == 1 else "",
                    "summary": "В README добавлена команда запуска и ссылка на Issue #7.",
                }
                if self.change_during_run:
                    self.body = UPDATED_BODY
            output.write_text(json.dumps(result), encoding="utf-8")
            return ""
        if args[:3] == ("gh", "issue", "list"):
            label = args[args.index("--label") + 1]
            return json.dumps([{"number": 11}] if self.status == label and not self.closed else [])
        if args[:3] == ("gh", "issue", "view"):
            return json.dumps({
                "number": 11,
                "title": "Описать запуск координатора",
                "body": self.body,
                "state": "CLOSED" if self.closed else "OPEN",
                "labels": [{"name": label} for label in self.labels | {self.status}],
            })
        if args[:3] == ("gh", "issue", "edit"):
            if self.fail_review_transition and args[args.index("--add-label") + 1] == coordinator.REVIEW:
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            self.status = args[args.index("--add-label") + 1]
            if self.status == coordinator.IN_PROGRESS and not self.change_during_run:
                self.body = UPDATED_BODY
            return ""
        if args[:3] == ("gh", "issue", "comment"):
            if self.fail_ci_comment and input_text == "Локальные проверки ruff и pytest прошли.":
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            if self.fail_sent_branch_comment and input_text == "Отправлена ветка feat/issue-11.":
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            self.comments.append(input_text)
            return ""
        if args[:3] == ("gh", "pr", "create"):
            self.pr_created += 1
            self.pr_title = args[args.index("--title") + 1]
            self.pr_body = input_text
            return PR_URL
        if args[:3] == ("gh", "pr", "list"):
            merged_only = args[args.index("--state") + 1] == "merged"
            if not self.pr_created or merged_only != bool(self.merged_head):
                return "[]"
            head = self.merged_head or git(cwd, "rev-parse", "origin/feat/issue-11")
            return json.dumps([{
                "number": 12, "url": PR_URL, "headRefOid": head,
                "baseRefOid": git(cwd, "rev-parse", "origin/main"),
                "headRefName": "feat/issue-11", "baseRefName": "main", "isDraft": False,
                "isCrossRepository": False, "author": {"login": self.review_author},
                "mergeable": self.pr_mergeable, "mergeStateStatus": self.pr_merge_state,
                "closingIssuesReferences": [{"url": "https://github.com/acme/demo/issues/11"}],
            }])
        if args[:3] == ("gh", "pr", "checks"):
            if self.check_error:
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            if "--watch" in args:
                self.ci_watched = True
                self.check_bucket = "pass"
                return ""
            return json.dumps([{"name": "check", "workflow": "CI", "bucket": self.check_bucket, "link": CI_URL}])
        if args[:3] == ("gh", "run", "view"):
            assert args[3:5] == ("50", "--log-failed")
            if self.ci_log_error:
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            return "pytest: test_order failed"
        if args[:3] == ("gh", "pr", "diff"):
            return git(cwd, "diff", "origin/main...origin/feat/issue-11")
        if args[:3] == ("gh", "pr", "merge"):
            self.merge_calls.append(args)
            if self.merge_error:
                raise subprocess.CalledProcessError(1, args, stderr=self.merge_error)
            return ""
        if args[:3] == ("gh", "pr", "view"):
            return json.dumps({
                "state": "MERGED" if self.merged_head else "CLOSED" if self.closed else "OPEN",
                "headRefOid": self.merged_head,
                "mergeCommit": {"oid": self.squash_commit} if self.squash_commit else None,
            })
        raise AssertionError(args)


class NativePilot(Pilot):
    status_ids = {BACKLOG: 2, TODO: 3, IN_PROGRESS: 4, IN_REVIEW: 8, DONE: 5}

    def __init__(self, directory: Path):
        super().__init__(directory, mode="native")
        self.status = BACKLOG
        self.closed = False
        self.api_error_route = ""
        self.auto_review = True
        self.status_writes = []
        self.more_issues = []
        self.priority_values = {}
        self.dependencies = {}

    def issue_data(self, number=11):
        if number == 11:
            return {
                "number": 11, "title": "Инструкция", "body": self.body,
                "state": "closed" if self.closed else "open",
                "labels": [{"name": label} for label in self.labels],
                "html_url": "https://github.com/acme/demo/issues/11",
                "status": {"name": self.status, "id": self.status_ids[self.status]},
            }
        return next(issue for issue in self.more_issues if issue["number"] == number)

    def run(self, *args, cwd, capture=False, input_text=None):
        if args[:2] == ("gh", "api"):
            route = args[2].removeprefix("repos/acme/demo/")
            assert "X-GitHub-Api-Version: 2026-03-10" in args
            if self.api_error_route and (
                route == self.api_error_route or route.startswith(f"{self.api_error_route}/comments")
            ):
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            if route.startswith("issues/11/comments"):
                return json.dumps([{"body": comment} for comment in self.comments])
            if route == "planning-statuses":
                return json.dumps([{"name": name, "id": value} for name, value in self.status_ids.items()])
            if route.startswith("issues?"):
                assert "--paginate" in args and "--slurp" in args
                visible = "state=all" in route or not self.closed
                return json.dumps([[{"pull_request": {}}], self.more_issues, [self.issue_data()] if visible else []])
            if route.startswith("issues/") and route.endswith("/issue-field-values"):
                number = int(route.split("/")[1])
                priority = self.priority_values.get(number)
                if priority is None:
                    return "[]"
                return json.dumps([{
                    "issue_field_name": "Priority",
                    "data_type": "single_select",
                    "single_select_option": {"name": priority},
                }])
            if route.startswith("issues/") and route.endswith("/dependencies/blocked_by"):
                number = int(route.split("/")[1])
                return json.dumps(self.dependencies.get(number, []))
            if route.startswith("issues/") and "/" not in route.removeprefix("issues/"):
                number = int(route.removeprefix("issues/"))
                if number != 11:
                    return json.dumps(self.issue_data(number))
                if "PATCH" in args:
                    self.status = args[-1].removeprefix("status=")
                    self.status_writes.append(self.status)
                return json.dumps(self.issue_data())
            if route == "issues/11/labels":
                assert "POST" in args and args[-1] == f"labels[]={OPERATOR_LABEL}"
                self.labels.add(OPERATOR_LABEL)
                return json.dumps(self.issue_data()["labels"])
            raise AssertionError(args)
        assert args[:3] not in {("gh", "issue", "list"), ("gh", "issue", "view"), ("gh", "issue", "edit")}
        result = super().run(*args, cwd=cwd, capture=capture, input_text=input_text)
        if args[:3] == ("gh", "pr", "create") and self.auto_review:
            self.status = IN_REVIEW
        if args[:3] == ("gh", "pr", "merge"):
            self.status = DONE
            self.closed = True
        return result

    def run_pipeline(self, args, **kwargs):
        if args[1:] in (
            ["auth", "status", "--active", "--hostname", "github.com"],
            ["api", "repos/acme/demo", "--silent"],
        ):
            return subprocess.CompletedProcess(args, 0, stdout="")
        return subprocess.CompletedProcess(args, 0, stdout=self.run(*args, cwd=self.coordinator.root, capture=True))


class NativeCoordinatorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pilot = NativePilot(Path(directory.name).resolve())
        runtime = patch.object(coordinator, "run_command", self.pilot.run)
        runtime.start()
        self.addCleanup(runtime.stop)

    def pipeline(self):
        with patch("app.github_client.shutil.which", return_value="gh"), patch(
            "app.github_client.subprocess.run", self.pilot.run_pipeline,
        ):
            return fetch_pipeline("acme/demo")

    def restart_coordinator(self):
        current = self.pilot.coordinator
        self.pilot.coordinator = coordinator.Coordinator(
            current.root, current.repo, current.codex, current.reviewer,
            mode="native", coordinator_app=current.coordinator_app,
        )

    def advance_main(self, path: str, content: str) -> str:
        root = self.pilot.coordinator.root
        file = root / path
        file.write_text(content, encoding="utf-8")
        git(root, "add", path)
        git(root, "commit", "--no-gpg-sign", "-m", "Change main for conflict test")
        git(root, "push", "origin", "main")
        return git(root, "rev-parse", "HEAD")

    def test_resumes_same_committed_worktree_after_push_failure(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_push = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "committed")
        self.assertEqual(checkpoint.attempts, 1)
        self.assertTrue(pilot.worktree.exists())
        committed_head = git(pilot.worktree, "rev-parse", "HEAD")

        pilot.fail_push = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            result = pilot.coordinator.tick()

        self.assertIn("передан на ревью", result)
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), committed_head)
        self.assertTrue(pilot.worktree.exists())

    def test_recovers_commit_created_before_checkpoint_after_restart(self):
        pilot = self.pilot
        pilot.status = TODO
        original_checkpoint = pilot.coordinator.run_state.checkpoint

        def stop_after_commit(issue, phase, *, pr_url=None):
            if phase == "committed":
                raise subprocess.CalledProcessError(1, ("git", "commit"), stderr="process stopped")
            return original_checkpoint(issue, phase, pr_url=pr_url)

        with patch.object(pilot.coordinator.run_state, "checkpoint", side_effect=stop_after_commit), patch.object(
            coordinator.time, "time", return_value=1000,
        ):
            pilot.coordinator.tick()
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertIn(checkpoint.phase, {"validated", "checks-reported"})
        self.assertFalse(git(pilot.worktree, "status", "--porcelain"))
        committed_head = git(pilot.worktree, "rev-parse", "HEAD")

        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), committed_head)

    def test_recovers_successful_push_before_checkpoint_after_restart(self):
        pilot = self.pilot
        pilot.status = TODO
        original_checkpoint = pilot.coordinator.run_state.checkpoint

        def stop_after_push(issue, phase, *, pr_url=None):
            if phase == "pushed":
                raise subprocess.CalledProcessError(1, ("git", "push"), stderr="process stopped")
            return original_checkpoint(issue, phase, pr_url=pr_url)

        with patch.object(pilot.coordinator.run_state, "checkpoint", side_effect=stop_after_push), patch.object(
            coordinator.time, "time", return_value=1000,
        ):
            pilot.coordinator.tick()
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "committed")
        pushed_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")

        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), pushed_head)

    def test_recovers_in_labels_mode_after_coordinator_restart(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        pilot = Pilot(Path(directory.name).resolve(), mode="labels")
        pilot.status = coordinator.TODO
        pilot.fail_push = True
        with patch.object(coordinator, "run_command", pilot.run), patch.object(
            coordinator.time, "time", return_value=1000,
        ):
            pilot.coordinator.tick()
        checkpoint = pilot.coordinator.run_state.get(11)
        pilot.fail_push = False
        current = pilot.coordinator
        pilot.coordinator = coordinator.Coordinator(
            current.root, current.repo, current.codex, current.reviewer,
            mode="labels", coordinator_app=current.coordinator_app,
        )
        with patch.object(coordinator, "run_command", pilot.run), patch.object(
            coordinator.time, "time", return_value=checkpoint.retry_at,
        ):
            result = pilot.coordinator.tick()
        self.assertIn("передан на ревью", result)
        self.assertEqual(pilot.pr_created, 1)
        self.assertTrue(pilot.worktree.exists())

    def test_resumes_after_push_without_repeating_branch_comment_or_pr(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_sent_branch_comment = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "pushed")
        recovery_comments = [comment for comment in pilot.comments if "session-monitor-recovery:11:1" in comment]
        self.assertEqual(len(recovery_comments), 1)

        pilot.fail_sent_branch_comment = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()

        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(len([c for c in pilot.comments if "session-monitor-recovery:11:1" in c]), 1)
        self.assertTrue(pilot.worktree.exists())

    def test_resumes_codex_after_interruption_without_losing_worktree(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_codex = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "codex-running")
        self.assertTrue(pilot.worktree.exists())

        pilot.fail_codex = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()

        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertTrue(pilot.worktree.exists())

    def test_resumes_uncommitted_changes_after_local_check_interruption(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_check = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "developed")
        self.assertEqual((pilot.worktree / "README.md").read_text(encoding="utf-8"), "After\n")
        self.assertTrue(git(pilot.worktree, "status", "--porcelain"))

        pilot.fail_check = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/feat/issue-11:README.md"), "After")

    def test_stage_comment_is_not_duplicated_when_checkpoint_write_fails(self):
        pilot = self.pilot
        pilot.status = TODO
        original_checkpoint = pilot.coordinator.run_state.checkpoint

        def stop_after_comment(issue, phase, *, pr_url=None):
            if phase == "worktree-reported":
                raise subprocess.CalledProcessError(1, ("app", "checkpoint"), stderr="process stopped")
            return original_checkpoint(issue, phase, pr_url=pr_url)

        with patch.object(pilot.coordinator.run_state, "checkpoint", side_effect=stop_after_comment), patch.object(
            coordinator.time, "time", return_value=1000,
        ):
            pilot.coordinator.tick()
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "worktree-ready")

        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        stage_comments = [comment for comment in pilot.comments if "session-monitor-stage:11:worktree:" in comment]
        self.assertEqual(len(stage_comments), 1)
        self.assertEqual(pilot.pr_created, 1)

    def test_pr_handoff_and_worktree_cleanup_comments_are_idempotent(self):
        pilot = self.pilot
        pilot.coordinator.stage_comment(11, "pr-review:feat/issue-11:head", "PR passed to review")
        pilot.coordinator.stage_comment(11, "pr-review:feat/issue-11:head", "PR passed to review")
        pilot.coordinator.stage_comment(11, "worktree-removed:feat/issue-11:head", "Worktree removed")
        pilot.coordinator.stage_comment(11, "worktree-removed:feat/issue-11:head", "Worktree removed")

        self.assertEqual(
            len([comment for comment in pilot.comments if "session-monitor-stage:11:pr-review:" in comment]),
            1,
        )
        self.assertEqual(
            len([comment for comment in pilot.comments if "session-monitor-stage:11:worktree-removed:" in comment]),
            1,
        )

    def test_api_outage_is_saved_locally_and_reported_after_recovery(self):
        pilot = self.pilot
        pilot.status = TODO
        original_issue = pilot.coordinator.issue
        calls = 0

        def fail_after_claim(number):
            nonlocal calls
            calls += 1
            if calls == 3:
                pilot.api_error_route = "issues/11"
                raise StatusAPIError("HTTP 503")
            return original_issue(number)

        with patch.object(coordinator.time, "time", return_value=1000), patch.object(
            pilot.coordinator, "issue", side_effect=fail_after_claim,
        ):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertTrue(checkpoint.pending_comment)
        self.assertEqual(pilot.status, IN_PROGRESS)

        pilot.api_error_route = ""
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()

        recovery_comments = [comment for comment in pilot.comments if "session-monitor-recovery:11:1" in comment]
        self.assertEqual(len(recovery_comments), 1)
        self.assertEqual(pilot.pr_created, 1)

    def test_pr_handoff_comment_failure_keeps_checkpoint_for_retry(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.status = TODO
        pilot.fail_pr_handoff_comment = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "pr-created")
        self.assertEqual(checkpoint.pr_url, PR_URL)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertTrue(pilot.worktree.exists())

        pilot.fail_pr_handoff_comment = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(len(reviewer.submissions), 1)
        self.assertIsNone(pilot.coordinator.run_state.get(11))

    def test_reviewer_api_outage_retries_same_review_without_spending_review_round(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.status = TODO
        pilot.coordinator.tick()
        reviewer.fail_reviews = True
        with patch.object(coordinator.time, "time", return_value=1000):
            result = pilot.coordinator.tick()
        self.assertIn("сбой сохранён", result)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.attempts, 1)
        reviewer.fail_reviews = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at - 1):
            self.assertIn("Issue #11", pilot.coordinator.tick())
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(len(reviewer.submissions), 1)
        self.assertEqual(reviewer.submissions[0]["state"], "APPROVED")

    def test_repeated_failures_block_only_after_three_retries(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_push = True
        for attempt, now in enumerate((1000, 1060, 1360), start=1):
            if attempt > 1:
                self.assertEqual(pilot.coordinator.run_state.get(11).phase, "committed")
                self.restart_coordinator()
            with patch.object(coordinator.time, "time", return_value=now):
                result = pilot.coordinator.tick()
            checkpoint = pilot.coordinator.run_state.get(11)
            self.assertEqual(checkpoint.attempts, attempt)
        self.assertIn("лимит повторов исчерпан", result)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.status, IN_PROGRESS)
        self.assertEqual(
            len([comment for comment in pilot.comments if "session-monitor-recovery:11:3" in comment]),
            1,
        )

        pilot.labels.remove(OPERATOR_LABEL)
        pilot.fail_push = False
        with patch.object(coordinator.time, "time", return_value=2000):
            pilot.coordinator.tick()
        self.assertEqual(pilot.pr_created, 1)
        self.assertTrue(pilot.worktree.exists())

    def test_board_controls_the_queue_and_merge_closes_issue(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.update({coordinator.TODO, coordinator.AUTO_MERGE})
        self.assertIn("#11 — Backlog (status:todo)", pilot.coordinator.status_report())
        self.assertEqual(self.pipeline().groups[BACKLOG][0].number, 11)
        pilot.coordinator.tick()
        pilot.coordinator.tick(requested=11)
        self.assertEqual(pilot.development_runs, 0)

        pilot.status = TODO  # The operator moves the card on the GitHub board.
        self.assertEqual(self.pipeline().groups[TODO][0].number, 11)
        self.assertIn("передан на ревью", pilot.coordinator.tick())
        self.assertEqual(pilot.status_writes, [IN_PROGRESS])
        self.assertEqual(self.pipeline().groups[IN_REVIEW][0].number, 11)
        self.assertTrue(pilot.worktree.exists())
        head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
        self.assertIn("влит", pilot.coordinator.tick())
        pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertTrue(pilot.closed)
        self.assertEqual(self.pipeline().groups[DONE][0].number, 11)
        self.assertIn(
            ("/repos/acme/demo/issues/11", "PATCH", {"status": IN_PROGRESS}),
            pilot.coordinator_app.requests,
        )
        self.assertIn(("create_pr", "Инструкция"), pilot.coordinator_app.actors)
        self.assertIn(("merge_pr", 12, head), pilot.coordinator_app.actors)
        self.assertFalse(pilot.worktree.exists())
        self.assertEqual(git(pilot.coordinator.root, "branch", "--list", "feat/issue-11"), "")
        self.assertEqual(git(pilot.coordinator.root, "ls-remote", "origin", "refs/heads/feat/issue-11"), "")
        root = pilot.coordinator.root
        git(root, "fetch", "origin", "main")
        self.assertEqual(git(root, "rev-parse", "origin/main"), pilot.squash_commit)
        self.assertNotEqual(pilot.squash_commit, head)
        self.assertEqual(git(root, "show", "origin/main:README.md"), "After")

    def test_reviewer_that_authored_pr_cannot_publish_review(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.review_author = reviewer.login().upper()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)

        result = pilot.coordinator.tick(requested=11)

        self.assertIn("является автором PR", result)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.review_runs, 0)
        self.assertFalse(reviewer.submissions)
        self.assertFalse(pilot.merge_calls)

    def test_retries_third_review_when_request_never_reaches_github(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.review_outcome = "changes-requested"
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        for _ in range(2):
            pilot.coordinator.tick(requested=11)
        head = git(pilot.worktree, "rev-parse", "HEAD")
        with patch.object(reviewer, "submit", side_effect=coordinator.GitHubAppAPIError(None, "Lost request")):
            with patch.object(coordinator.time, "time", return_value=1000):
                pilot.coordinator.tick(requested=11)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "review-publishing:3")
        self.assertEqual(len(reviewer.submissions), 2)
        self.assertNotIn(OPERATOR_LABEL, pilot.labels)
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(len(reviewer.submissions), 3)
        self.assertEqual(reviewer.submissions[-1]["state"], "CHANGES_REQUESTED")
        self.assertEqual(reviewer.submissions[-1]["commit_id"], head)
        self.assertEqual(pilot.development_runs, 3)

    def test_three_existing_review_rounds_require_operator_action(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        for number in range(3):
            reviewer.submit(12, str(number) * 40, "REQUEST_CHANGES", "<!-- session-monitor-review:11:prior -->")

        result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertEqual(pilot.review_runs, 0)
        self.assertEqual(pilot.development_runs, 1)
        self.assertFalse(pilot.merge_calls)
        self.assertTrue(pilot.worktree.exists())

    def test_dismissed_review_still_counts_after_restart_without_double_counting(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.review_outcome = "changes-requested"
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        pilot.coordinator.tick(requested=11)
        reviewer.submissions[0]["state"] = "DISMISSED"
        # Старый формат ревью не содержит отдельного признака REQUEST_CHANGES.
        reviewer.submissions[0]["body"] = reviewer.submissions[0]["body"].splitlines()[0]
        self.restart_coordinator()

        pilot.coordinator.tick(requested=11)
        self.assertNotIn(OPERATOR_LABEL, pilot.labels)
        self.assertIn("Раунд 2 из 3", reviewer.submissions[-1]["body"])
        result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertEqual(len(reviewer.submissions), 3)
        self.assertEqual(pilot.development_runs, 3)
        self.assertTrue(pilot.worktree.exists())
        self.assertFalse(pilot.merge_calls)

    def test_third_request_changes_leaves_issue_in_review_with_operator_label(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.review_outcome = "changes-requested"
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        for _ in range(2):
            pilot.coordinator.tick(requested=11)
            self.assertNotIn(OPERATOR_LABEL, pilot.labels)
        head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")

        submit = reviewer.submit

        def lose_review_response(*args):
            self.assertNotIn(OPERATOR_LABEL, pilot.labels)
            self.assertEqual(pilot.coordinator.run_state.get(11).phase, "review-publishing:3")
            submit(*args)["state"] = "DISMISSED"
            raise coordinator.GitHubAppAPIError(None, "Lost review response")

        with patch.object(reviewer, "submit", side_effect=lose_review_response):
            with patch.object(coordinator.time, "time", return_value=1000):
                pilot.coordinator.tick(requested=11)
            retry_at = pilot.coordinator.run_state.get(11).retry_at
            self.restart_coordinator()
            with patch.object(coordinator.time, "time", return_value=retry_at):
                result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(len(reviewer.submissions), 3)
        self.assertEqual(reviewer.submissions[-1]["state"], "DISMISSED")
        self.assertEqual(reviewer.submissions[-1]["commit_id"], head)
        self.assertEqual(pilot.development_runs, 3)
        self.assertTrue(pilot.worktree.exists())
        self.assertFalse(pilot.merge_calls)

    def test_third_review_is_retried_when_request_never_reaches_github(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.review_outcome = "changes-requested"
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        pilot.coordinator.tick(requested=11)
        pilot.coordinator.tick(requested=11)

        with patch.object(
            reviewer, "submit",
            side_effect=coordinator.GitHubAppAPIError(None, "Connection failed before request"),
        ):
            with patch.object(coordinator.time, "time", return_value=1000):
                result = pilot.coordinator.tick(requested=11)
            self.assertIn("сбой сохранён", result)

        checkpoint = pilot.coordinator.run_state.get(11)
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertEqual(len(reviewer.submissions), 3)
        self.assertEqual(reviewer.submissions[-1]["state"], "CHANGES_REQUESTED")
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertFalse(pilot.merge_calls)

        resolution = pilot.worktree / "resolution.txt"
        resolution.write_text("Operator correction", encoding="utf-8")
        git(pilot.worktree, "add", "resolution.txt")
        git(pilot.worktree, "commit", "--no-gpg-sign", "-m", "Apply operator correction")
        git(pilot.worktree, "push", "origin", "feat/issue-11")
        new_head = git(pilot.worktree, "rev-parse", "HEAD")
        pilot.coordinator.tick(requested=11)
        self.assertEqual(len(reviewer.submissions), 3)

        pilot.labels.remove(OPERATOR_LABEL)
        for _ in range(2):
            pilot.coordinator.tick(requested=11)
            self.assertNotIn(OPERATOR_LABEL, pilot.labels)
        result = pilot.coordinator.tick(requested=11)

        self.assertIn("три раунда", result)
        self.assertEqual(len(reviewer.submissions), 6)
        self.assertEqual(reviewer.submissions[3]["commit_id"], new_head)
        self.assertIn("Раунд 3 из 3", reviewer.submissions[-1]["body"])
        self.assertEqual(pilot.development_runs, 5)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertFalse(pilot.merge_calls)

    def test_restart_finishes_merge_after_done_arrives(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        merge = pilot.coordinator_app.merge_pull_request

        def delayed_done(number, head):
            result = merge(number, head)
            pilot.status = IN_REVIEW
            return result

        with patch.object(pilot.coordinator_app, "merge_pull_request", side_effect=delayed_done):
            self.assertIn("ждёт подтверждения Done", pilot.coordinator.tick(requested=11))
        self.assertTrue(pilot.worktree.exists())
        self.restart_coordinator()
        pilot.status = DONE
        self.assertIn("ветки очищены", pilot.coordinator.tick())
        self.assertFalse(pilot.worktree.exists())
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_lost_merge_response_recovers_without_second_merge(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        merge = pilot.coordinator_app.merge_pull_request

        with patch.object(
            pilot.coordinator_app, "merge_pull_request",
            side_effect=coordinator.GitHubAppAPIError(None, "Lost merge response"),
        ) as merge_request:
            pilot.coordinator.tick(requested=11)
            self.restart_coordinator()
            self.assertIn("результат запроса merge пока неизвестен", pilot.coordinator.tick(requested=11))
            self.assertIn("результат запроса merge пока неизвестен", pilot.coordinator.tick())
            self.assertTrue(pilot.worktree.exists())
            self.assertEqual(pilot.coordinator.run_state.pending_merges(), [11])
            merge(*merge_request.call_args.args)
            self.assertIn("ветки очищены", pilot.coordinator.tick(requested=11))
            merge_request.assert_called_once()
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_merge_request_that_never_reaches_github_requires_operator(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)

        with patch.object(
            pilot.coordinator_app, "merge_pull_request",
            side_effect=coordinator.GitHubAppAPIError(None, "Connection failed before sending"),
        ) as merge_request:
            with patch.object(coordinator.time, "time", return_value=1000):
                self.assertIn("результат запроса merge пока неизвестен", pilot.coordinator.tick(requested=11))
            self.restart_coordinator()
            deadline = 1000 + MERGE_CONFIRMATION_TIMEOUT_SECONDS
            with patch.object(coordinator.time, "time", return_value=deadline - 1):
                self.assertIn("результат запроса merge пока неизвестен", pilot.coordinator.tick())
                self.assertNotIn(OPERATOR_LABEL, pilot.labels)
            with patch.object(coordinator.time, "time", return_value=deadline):
                self.assertIn("Нужно решение оператора", pilot.coordinator.tick())
                self.assertIn("Нужно решение оператора", pilot.coordinator.tick(requested=11))
                self.assertEqual(pilot.status, IN_REVIEW)
                self.assertIn(OPERATOR_LABEL, pilot.labels)
                self.assertEqual(pilot.coordinator.run_state.get(11).phase, MERGE_PENDING)
                self.assertTrue(pilot.worktree.exists())
                self.assertEqual(sum("истёк срок подтверждения merge" in c for c in pilot.comments), 1)
            merge_request.assert_called_once()
        self.assertFalse(pilot.merge_calls)
        self.assertFalse(pilot.closed)

    def test_labels_mode_done_label_does_not_allow_cleanup(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        pilot = Pilot(Path(directory.name).resolve(), mode="labels")
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        with patch.object(coordinator, "run_command", pilot.run):
            self.assertIn("передан на ревью", pilot.coordinator.tick(requested=11))
            self.assertTrue(pilot.worktree.exists())
            self.assertIn("ждёт подтверждения Done", pilot.coordinator.tick(requested=11))
            self.assertTrue(pilot.closed)
            self.assertTrue(pilot.worktree.exists())

            pilot.closed = False
            self.assertIn("ждёт подтверждения Done", pilot.coordinator.tick())
            self.assertTrue(pilot.worktree.exists())
            pilot.labels.add("status:done")
            pilot.closed = True
            self.assertIn("ждёт подтверждения Done", pilot.coordinator.tick())
            self.assertTrue(pilot.worktree.exists())
            self.assertFalse(pilot.coordinator_app.deleted_branches)
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_automatic_pass_cleans_up_after_manual_merge_and_native_done(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        root = pilot.coordinator.root
        head = git(pilot.worktree, "rev-parse", "HEAD")
        git(root, "merge", "--squash", head)
        git(root, "commit", "--no-gpg-sign", "-m", "Manually squash PR")
        git(root, "push", "origin", "main")
        pilot.merged_head = head
        pilot.squash_commit = git(root, "rev-parse", "HEAD")
        pilot.closed = True
        self.restart_coordinator()
        self.assertIsNone(pilot.coordinator.run_state.get(11))

        pilot.coordinator.tick()
        self.assertTrue(pilot.worktree.exists())
        pilot.status = DONE
        self.assertIn("ветки очищены", pilot.coordinator.tick())
        pilot.coordinator.tick()

        self.assertFalse(pilot.worktree.exists())
        self.assertFalse(git(root, "branch", "--list", "feat/issue-11"))
        self.assertFalse(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertEqual(pilot.coordinator_app.deleted_branches, [("feat/issue-11", head)])
        self.assertFalse(pilot.merge_calls)

    def test_explicit_pass_cleans_up_branches_after_manual_merge_without_worktree(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        root = pilot.coordinator.root
        head = git(pilot.worktree, "rev-parse", "HEAD")
        git(root, "merge", "--squash", head)
        git(root, "commit", "--no-gpg-sign", "-m", "Manually squash PR")
        git(root, "push", "origin", "main")
        git(root, "worktree", "remove", str(pilot.worktree))
        pilot.merged_head = head
        pilot.squash_commit = git(root, "rev-parse", "HEAD")
        pilot.closed = True
        self.restart_coordinator()
        self.assertIsNone(pilot.coordinator.run_state.get(11))

        pilot.coordinator.tick(requested=11)
        self.assertTrue(git(root, "branch", "--list", "feat/issue-11"))
        self.assertTrue(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        pilot.status = DONE
        self.assertIn("ветки очищены", pilot.coordinator.tick(requested=11))
        pilot.coordinator.tick(requested=11)

        self.assertFalse(git(root, "branch", "--list", "feat/issue-11"))
        self.assertFalse(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertEqual(pilot.coordinator_app.deleted_branches, [("feat/issue-11", head)])
        self.assertFalse(pilot.merge_calls)

    def test_head_changed_at_merge_requires_new_review(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        old_head = git(pilot.worktree, "rev-parse", "HEAD")

        def reject_stale_head(number, head):
            self.assertEqual((number, head), (12, old_head))
            git(pilot.worktree, "commit", "--allow-empty", "--no-gpg-sign", "-m", "New PR head")
            git(pilot.worktree, "push", "origin", "feat/issue-11")
            raise coordinator.GitHubAppAPIError(409, "Head SHA changed")

        with patch.object(pilot.coordinator_app, "merge_pull_request", side_effect=reject_stale_head):
            self.assertIn("Ревью будет повторено", pilot.coordinator.tick(requested=11))
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertNotIn(OPERATOR_LABEL, pilot.labels)
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())
        self.assertFalse(pilot.merge_calls)

        new_head = git(pilot.worktree, "rev-parse", "HEAD")
        self.assertIn("ветки очищены", pilot.coordinator.tick(requested=11))
        self.assertEqual([review["commit_id"] for review in reviewer.submissions], [old_head, new_head])
        self.assertEqual(pilot.merge_calls, [("app", 12, new_head, "squash")])

    def test_auto_merge_stops_when_label_is_removed_during_final_approval_check(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        read_reviews = reviewer.reviews

        def remove_permission(number):
            reviews = read_reviews(number)
            if reviews:
                pilot.labels.remove(coordinator.AUTO_MERGE)
            return reviews

        with patch.object(reviewer, "reviews", side_effect=remove_permission):
            self.assertIn("Merge ждёт оператора", pilot.coordinator.tick(requested=11))
        self.assertNotIn(coordinator.AUTO_MERGE, pilot.labels)
        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())

    def test_auto_merge_stops_when_approval_is_dismissed_while_saving_merge_intent(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        save_merge = pilot.coordinator.run_state.save_merge

        def dismiss_approval(*args, **kwargs):
            save_merge(*args, **kwargs)
            reviewer.submissions[-1]["state"] = "DISMISSED"

        with patch.object(pilot.coordinator.run_state, "save_merge", side_effect=dismiss_approval):
            self.assertIn("не подтверждено актуальное одобрение", pilot.coordinator.tick(requested=11))
        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())

    def test_auto_merge_stops_when_permission_is_revoked_while_saving_merge_intent(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        save_merge = pilot.coordinator.run_state.save_merge

        def revoke_permission(*args, **kwargs):
            save_merge(*args, **kwargs)
            pilot.labels.discard(coordinator.AUTO_MERGE)

        with patch.object(pilot.coordinator.run_state, "save_merge", side_effect=revoke_permission):
            self.assertIn("Merge ждёт оператора", pilot.coordinator.tick(requested=11))

        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())

    def test_auto_merge_stops_when_permission_is_revoked_during_token_refresh(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        prepare_merge = pilot.coordinator_app.prepare_merge

        def refresh_token(*args):
            pilot.labels.discard(coordinator.AUTO_MERGE)
            return prepare_merge(*args)

        with patch.object(pilot.coordinator_app, "prepare_merge", side_effect=refresh_token):
            self.assertIn("Merge ждёт оператора", pilot.coordinator.tick(requested=11))

        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())

    def test_cleanup_preserves_dirty_worktree_and_unpublished_commit(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        draft = pilot.worktree / "draft.txt"
        draft.write_text("draft", encoding="utf-8")
        self.assertIn("незакоммиченные правки", pilot.coordinator.tick(requested=11))
        git(pilot.worktree, "add", "draft.txt")
        git(pilot.worktree, "commit", "--no-gpg-sign", "-m", "Unpublished draft")
        self.restart_coordinator()
        self.assertIn("коммиты вне влитого head", pilot.coordinator.tick(requested=11))
        self.assertEqual(draft.read_text(encoding="utf-8"), "draft")
        root = pilot.coordinator.root
        self.assertEqual(git(root, "show", "feat/issue-11:draft.txt"), "draft")
        self.assertIn(pilot.merged_head, git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_cleanup_preserves_ignored_files(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        exclude = Path(git(pilot.worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        with exclude.open("a", encoding="utf-8") as file:
            file.write("\nlocal-cache/\n")
        cache = pilot.worktree / "local-cache" / "draft.txt"
        cache.parent.mkdir()
        cache.write_text("local data", encoding="utf-8")

        self.assertIn("игнорируемые файлы", pilot.coordinator.tick(requested=11))
        self.assertEqual(cache.read_text(encoding="utf-8"), "local data")
        self.assertIn(pilot.merged_head, git(pilot.coordinator.root, "ls-remote", "origin", "refs/heads/feat/issue-11"))

    def test_cleanup_preserves_remote_branch_changed_at_push(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        root = pilot.coordinator.root
        ref = "refs/heads/feat/issue-11"
        delete_branch = pilot.coordinator_app.delete_branch

        def move_remote_before_delete(branch, expected_head):
            git(root, f"--git-dir={pilot.directory / 'remote.git'}", "update-ref", ref, pilot.squash_commit)
            return delete_branch(branch, expected_head)

        with patch.object(pilot.coordinator_app, "delete_branch", side_effect=move_remote_before_delete):
            self.assertIn("завершение отложено", pilot.coordinator.tick(requested=11))
        self.assertEqual(git(root, "ls-remote", "origin", ref), f"{pilot.squash_commit}\t{ref}")
        self.assertTrue(pilot.worktree.exists())
        self.assertTrue(git(root, "branch", "--list", "feat/issue-11"))

    def test_closed_issue_without_merge_preserves_worktree_and_branches(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        pilot.closed = True
        pilot.status = DONE
        pilot.coordinator.tick(requested=11)
        pilot.coordinator.tick()
        self.assertTrue(pilot.worktree.exists())
        root = pilot.coordinator.root
        self.assertTrue(git(root, "branch", "--list", "feat/issue-11"))
        self.assertTrue(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertFalse(pilot.merge_calls)

    def test_partial_cleanup_retries_remaining_branches_without_merge(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        delete_branch = pilot.coordinator_app.delete_branch

        def fail_delete(*args, **kwargs):
            if not pilot.coordinator_app.deleted_branches:
                raise subprocess.CalledProcessError(1, args, stderr="Remote deletion unavailable")
            return delete_branch(*args, **kwargs)

        with patch.object(pilot.coordinator_app, "delete_branch", side_effect=fail_delete):
            self.assertIn("Remote deletion unavailable", pilot.coordinator.tick(requested=11))
        self.assertTrue(pilot.worktree.exists())
        root = pilot.coordinator.root
        self.assertTrue(git(root, "branch", "--list", "feat/issue-11"))
        self.assertTrue(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.restart_coordinator()
        self.assertIn("ветки очищены", pilot.coordinator.tick())
        self.assertFalse(git(root, "branch", "--list", "feat/issue-11"))
        self.assertFalse(git(root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_partial_cleanup_after_remote_delete_resumes_worktree_and_local_branch(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.status = TODO
        pilot.coordinator.tick(requested=11)
        git_command = pilot.coordinator.git

        def fail_worktree_remove_once(*args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                raise subprocess.CalledProcessError(1, args, stderr="Worktree is busy")
            return git_command(*args, **kwargs)

        with patch.object(pilot.coordinator, "git", side_effect=fail_worktree_remove_once):
            result = pilot.coordinator.tick(requested=11)
        self.assertIn("Worktree is busy", result)
        self.assertFalse(git(pilot.coordinator.root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertTrue(pilot.worktree.exists())
        self.assertTrue(git(pilot.coordinator.root, "branch", "--list", "feat/issue-11"))

        self.restart_coordinator()
        result = pilot.coordinator.tick(requested=11)
        self.assertIn("ветки очищены", result)
        self.assertFalse(pilot.worktree.exists())
        self.assertFalse(git(pilot.coordinator.root, "branch", "--list", "feat/issue-11"))
        self.assertFalse(git(pilot.coordinator.root, "ls-remote", "origin", "refs/heads/feat/issue-11"))
        self.assertEqual(len(pilot.merge_calls), 1)

    def test_updates_mergeable_pr_branch_from_main_without_new_pr(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.status = TODO
        pilot.coordinator.tick()
        old_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
        self.advance_main("MAIN.md", "main update\n")
        pilot.pr_mergeable = "MERGEABLE"
        pilot.pr_merge_state = "BEHIND"

        result = pilot.coordinator.tick()
        git(pilot.coordinator.root, "fetch", "origin", "feat/issue-11")
        updated_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")

        self.assertIn("ветка обновляется из main", result)
        self.assertEqual(pilot.main_update_calls, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertNotEqual(updated_head, old_head)
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/feat/issue-11:MAIN.md"), "main update")
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertFalse(pilot.coordinator.reviewer.submissions)

    def test_resolves_pr_conflict_in_same_worktree_and_pr(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.status = TODO
        pilot.coordinator.tick()
        old_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
        main_head = self.advance_main("README.md", "Main\n")
        pilot.pr_mergeable = "CONFLICTING"
        pilot.pr_merge_state = "DIRTY"
        pilot.conflict_resolution = True
        git_dir = git(pilot.worktree, "rev-parse", "--absolute-git-dir")

        result = pilot.coordinator.tick()

        self.assertEqual(git(pilot.worktree, "rev-parse", "--absolute-git-dir"), git_dir)
        git(pilot.coordinator.root, "fetch", "origin", "feat/issue-11")
        updated_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")

        self.assertIn("передан на ревью", result)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/main:README.md"), "Main")
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/feat/issue-11:README.md"), "Main + After")
        git(pilot.coordinator.root, "merge-base", "--is-ancestor", old_head, updated_head)
        git(pilot.coordinator.root, "merge-base", "--is-ancestor", main_head, updated_head)
        self.assertIn("README.md", pilot.prompt)
        self.assertIn("Done when", pilot.prompt)
        self.assertTrue(pilot.worktree.exists())

    def test_unresolved_pr_conflict_preserves_worktree_and_lists_files(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.status = TODO
        pilot.coordinator.tick()
        old_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
        self.advance_main("README.md", "Main\n")
        pilot.pr_mergeable = "CONFLICTING"
        pilot.pr_merge_state = "DIRTY"
        pilot.developer_outcome = "needs-human"

        result = pilot.coordinator.tick()

        self.assertIn("Issue #11", result)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.status, IN_PROGRESS)
        self.assertTrue(pilot.worktree.exists())
        self.assertEqual(git(pilot.worktree, "diff", "--name-only", "--diff-filter=U"), "README.md")
        self.assertIn("README.md", "\n".join(pilot.comments))
        self.assertEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), old_head)
        git(pilot.worktree, "merge", "--abort")
        git(pilot.coordinator.root, "worktree", "remove", str(pilot.worktree))

    def test_conflict_after_interrupted_transition_reuses_pending_merge(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.tick()
        self.advance_main("README.md", "Main\n")
        pilot.pr_mergeable = "CONFLICTING"
        pilot.pr_merge_state = "DIRTY"
        pilot.conflict_resolution = True
        manager = pilot.coordinator
        with patch.object(manager, "transition", side_effect=StatusAPIError("HTTP 503")):
            self.assertIn("сбой сохранён", manager.tick())
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertEqual(git(pilot.worktree, "diff", "--name-only", "--diff-filter=U"), "README.md")
        checkpoint = manager.run_state.get(11)
        self.assertEqual(checkpoint.phase, "main-conflict")

        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            self.assertIn("передан на ревью", pilot.coordinator.tick())
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.worktree, "status", "--porcelain"), "")

    def test_resumed_ci_repair_passes_failed_job_log_to_developer_again(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.status = TODO
        pilot.coordinator.tick()
        pilot.check_bucket = "fail"
        pilot.fail_codex = True
        with patch.object(coordinator.time, "time", return_value=1000):
            self.assertIn("сбой сохранён", pilot.coordinator.tick())
        self.assertEqual(pilot.status, IN_PROGRESS)
        self.assertEqual(pilot.coordinator.run_state.get(11).phase, "codex-running")

        pilot.fail_codex = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=1060):
            self.assertIn("передан на ревью", pilot.coordinator.tick())
        self.assertIn("pytest: test_order failed", pilot.prompt)
        self.assertIn("Попытка 1 из 3", pilot.prompt)
        self.assertEqual(pilot.pr_created, 1)

    def test_ready_review_is_processed_before_todo_development(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.status = TODO
        pilot.coordinator.tick()
        pilot.status = IN_REVIEW
        pilot.more_issues = [{
            **pilot.issue_data(), "number": 12, "title": "Ready development",
            "status": {"name": TODO, "id": pilot.status_ids[TODO]},
        }]
        pilot.priority_values = {12: "Urgent"}

        result = pilot.coordinator.tick()

        self.assertIn("одобрил PR", result)
        self.assertEqual(reviewer.submissions[0]["state"], "APPROVED")
        self.assertEqual(pilot.pr_created, 1)

    def test_explicit_run_checks_only_requested_issue(self):
        pilot = self.pilot
        manager = pilot.coordinator
        pilot.status = TODO
        pilot.labels.add(coordinator.NEEDS_HUMAN)
        with (
            patch.object(manager.issues, "list", side_effect=AssertionError("queue queried")),
            patch.object(manager.issues, "get", wraps=manager.issues.get) as read,
            patch.object(manager, "process", return_value="selected") as process,
            patch.object(manager, "report_pending_recovery") as report,
        ):
            self.assertEqual(manager.tick(requested=11), "selected")
        read.assert_called_once_with(11)
        report.assert_called_once_with(11)
        self.assertEqual(process.call_args.args[0].number, 11)

    def test_explicit_run_reports_all_admission_blockers_without_developing(self):
        pilot = self.pilot
        manager = pilot.coordinator
        blocker = {
            **pilot.issue_data(), "number": 12,
            "status": {"name": IN_PROGRESS, "id": pilot.status_ids[IN_PROGRESS]},
        }
        cases = (
            (BACKLOG, set(), INITIAL_BODY, [], "недоступна"),
            (TODO, {OPERATOR_LABEL}, INITIAL_BODY, [], OPERATOR_LABEL),
            (TODO, set(), "", [], "Done when"),
            (TODO, set(), INITIAL_BODY, [blocker], "#12"),
            (IN_PROGRESS, set(), INITIAL_BODY, [], "нет сохранённого состояния"),
        )
        for status, labels, body, dependencies, expected in cases:
            with self.subTest(status=status, reason=expected):
                pilot.status, pilot.labels, pilot.body = status, labels, body
                pilot.dependencies[11] = dependencies
                with patch.object(manager, "process", side_effect=AssertionError("development started")):
                    self.assertIn(expected, manager.tick(requested=11))
        self.assertEqual(pilot.status_writes, [])

    def test_explicit_run_resumes_or_reviews_target_by_its_status(self):
        pilot = self.pilot
        manager = pilot.coordinator
        pilot.status = IN_PROGRESS
        manager.run_state.start(11, IN_PROGRESS, "feat/issue-11", pilot.worktree)
        with patch.object(manager, "process", return_value="resumed") as process:
            self.assertEqual(manager.tick(requested=11), "resumed")
        self.assertEqual(process.call_args.args[0].number, 11)
        self.assertEqual(process.call_args.kwargs, {"resume": True})

        pilot.status = IN_REVIEW
        with patch.object(manager, "review", return_value="reviewed") as review:
            self.assertEqual(manager.tick(requested=11), "reviewed")
        self.assertEqual(review.call_args.args[0].number, 11)

    def test_full_development_slot_blocks_todo_but_allows_recovery(self):
        pilot = self.pilot
        manager = pilot.coordinator
        pilot.status = IN_PROGRESS
        pilot.more_issues = [{
            **pilot.issue_data(), "number": 12,
            "status": {"name": TODO, "id": pilot.status_ids[TODO]},
        }]
        with patch.object(manager, "process", return_value="resumed") as process:
            self.assertIn("лимит активных разработок", manager.tick())
            process.assert_not_called()
            manager.run_state.start(11, IN_PROGRESS, "feat/issue-11", pilot.worktree)
            self.assertEqual(manager.tick(), "resumed")
        self.assertEqual(process.call_args.args[0].number, 11)
        self.assertEqual(process.call_args.kwargs, {"resume": True})

    def test_review_waiting_for_developer_does_not_block_recovery(self):
        pilot = self.pilot
        pilot.status = IN_PROGRESS
        manager = pilot.coordinator
        pilot.more_issues = [{
            **pilot.issue_data(), "number": 12,
            "status": {"name": IN_REVIEW, "id": pilot.status_ids[IN_REVIEW]},
        }]
        manager.run_state.start(11, IN_PROGRESS, "feat/issue-11", pilot.worktree)
        with (
            patch.object(manager, "review", side_effect=coordinator.DevelopmentSlotUnavailable("waiting")) as review,
            patch.object(manager, "process", return_value="resumed") as process,
        ):
            self.assertEqual(manager.tick(), "resumed")
        self.assertEqual(review.call_args.args[0].number, 12)
        self.assertEqual(process.call_args.args[0].number, 11)

    def test_native_priority_field_orders_todo_and_ignores_priority_labels(self):
        pilot = self.pilot
        issue_client = pilot.coordinator.issues
        issues = [
            NativeIssue(30, "Low by field", "", "OPEN", frozenset({"priority:P1"}), "https://github.com/acme/demo/issues/30", TODO),
            NativeIssue(12, "High by field", "", "OPEN", frozenset({"priority:P3"}), "https://github.com/acme/demo/issues/12", TODO),
            NativeIssue(8, "Same high, older", "", "OPEN", frozenset(), "https://github.com/acme/demo/issues/8", TODO),
            NativeIssue(2, "No field value", "", "OPEN", frozenset({"priority:P1"}), "https://github.com/acme/demo/issues/2", TODO),
            NativeIssue(1, "Operator-blocked", "", "OPEN", frozenset({OPERATOR_LABEL}), "https://github.com/acme/demo/issues/1", TODO),
        ]
        pilot.priority_values = {30: "Low", 12: "High", 8: "High"}

        self.assertEqual([issue.number for issue in issue_client.ready_todo(issues)], [8, 12, 30, 2])

        pilot.priority_values[30] = "Urgent"
        self.assertEqual([issue.number for issue in issue_client.ready_todo(issues)], [30, 8, 12, 2])

    def test_todo_skips_issues_with_open_unfinished_dependencies(self):
        pilot = self.pilot
        issue_client = pilot.coordinator.issues
        issues = [
            NativeIssue(10, "Blocked", "", "OPEN", frozenset(), "https://github.com/acme/demo/issues/10", TODO),
            NativeIssue(11, "Ready", "", "OPEN", frozenset(), "https://github.com/acme/demo/issues/11", TODO),
        ]
        blocker = {
            **pilot.issue_data(), "number": 9, "status": {"name": IN_PROGRESS, "id": pilot.status_ids[IN_PROGRESS]},
        }
        pilot.dependencies[10] = [blocker]
        pilot.priority_values = {10: "Urgent", 11: "Low"}

        self.assertEqual([issue.number for issue in issue_client.ready_todo(issues)], [11])

    def test_priority_field_rejects_unknown_single_select_option(self):
        pilot = self.pilot
        pilot.priority_values[11] = "Critical"

        with self.assertRaisesRegex(StatusAPIError, "неизвестный приоритет"):
            pilot.coordinator.issues.priority(11)

    def test_tick_reads_live_priority_fields_and_dependencies(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.more_issues = [
            {
                **pilot.issue_data(), "number": 12, "title": "High by field",
                "status": {"name": TODO, "id": pilot.status_ids[TODO]},
            },
            {
                **pilot.issue_data(), "number": 13, "title": "Blocked urgent",
                "status": {"name": TODO, "id": pilot.status_ids[TODO]},
            },
        ]
        pilot.priority_values = {11: "Medium", 12: "High", 13: "Urgent"}
        pilot.dependencies[13] = [{
            **pilot.issue_data(), "number": 9,
            "status": {"name": IN_PROGRESS, "id": pilot.status_ids[IN_PROGRESS]},
        }]
        with patch.object(
            pilot.coordinator, "process", side_effect=lambda issue, *args: f"selected #{issue.number}"
        ):
            first = pilot.coordinator.tick()
            pilot.priority_values[11] = "Urgent"
            pilot.dependencies[13] = []
            second = pilot.coordinator.tick()

        self.assertEqual(first, "selected #12")
        self.assertEqual(second, "selected #11")

    def test_explicit_transition_when_github_has_not_moved_linked_pr(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.auto_review = False
        pilot.coordinator.tick()
        self.assertEqual(pilot.status_writes, [IN_PROGRESS, IN_REVIEW])

    def test_operator_block_survives_queue_checks_until_label_removed(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.coordinator.tick()
        pilot.coordinator.tick()
        count = len(pilot.comments)
        self.assertEqual(pilot.status, IN_REVIEW)
        self.assertTrue(self.pipeline().groups[IN_REVIEW][0].needs_operator)
        self.assertIn("Merge ждёт оператора", pilot.comments[-1])
        self.assertIn("сними лейбл", pilot.comments[-1])
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.coordinator.tick()
        pilot.coordinator.tick(requested=11)
        self.assertEqual(len(pilot.comments), count)
        self.assertFalse(pilot.merge_calls)
        pilot.labels.remove(OPERATOR_LABEL)
        pilot.coordinator.tick()
        self.assertTrue(pilot.closed)

    def test_missing_criteria_preserve_todo_and_block_retries(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.body = "**Done when:**\n- [ ] <!-- Критерий -->"
        self.assertIn("ждёт критериев", pilot.coordinator.tick())
        self.assertEqual(pilot.status, TODO)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        pilot.body = INITIAL_BODY
        pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 0)
        pilot.labels.remove(OPERATOR_LABEL)
        pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)

    def test_reports_preexisting_issues_with_no_status_and_ignores_old_queue_labels(self):
        pilot = self.pilot
        pilot.more_issues = [{
            **pilot.issue_data(), "number": 21, "status": None, "labels": [{"name": coordinator.TODO}],
        }]
        self.assertIn("#21 — Без статуса (status:todo)", pilot.coordinator.status_report())
        self.assertEqual(self.pipeline().groups["Без статуса"][0].number, 21)
        pilot.coordinator.tick()
        self.assertFalse(pilot.called_codex)

    def test_api_unavailable_stops_queue_and_pipeline(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.labels.add(coordinator.TODO)
        pilot.api_error_route = "planning-statuses"
        with self.assertRaisesRegex(StatusAPIError, "planning-statuses: HTTP 503"):
            pilot.coordinator.tick()
        self.assertFalse(pilot.called_codex)
        pipeline = self.pipeline()
        self.assertFalse(pipeline.groups)
        self.assertIn("GitHub Issues недоступны", pipeline.message)

    def test_api_failure_reading_current_issue_is_deferred_and_resumed(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.coordinator.tick()
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot

        def lose_access(issue, pull):
            pilot.api_error_route = "issues/11"
            return "approved", "Checked"

        with patch.object(pilot.coordinator, "review_codex", side_effect=lose_access):
            with patch.object(coordinator.time, "time", return_value=1000):
                pilot.coordinator.tick()
        self.assertFalse(bot.submissions)
        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, IN_REVIEW)
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.attempts, 1)
        self.assertEqual(checkpoint.pr_url, PR_URL)
        pilot.api_error_route = ""
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(len(bot.submissions), 1)

    def test_existing_worktree_blocks_issue_without_changing_stage(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.worktree.mkdir()
        with self.assertRaisesRegex(RuntimeError, "уже существует путь worktree"):
            pilot.coordinator.tick()
        self.assertEqual(pilot.status, TODO)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertIn("Проверь его перед запуском", pilot.comments[-1])

    def test_registered_dirty_worktree_is_reused_after_old_todo_instruction(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.fail_check = True
        with patch.object(coordinator.time, "time", return_value=1000):
            pilot.coordinator.tick()
        checkpoint = pilot.coordinator.run_state.get(11)
        self.assertEqual(checkpoint.phase, "developed")
        self.assertTrue(git(pilot.worktree, "status", "--porcelain"))

        pilot.status = TODO
        pilot.fail_check = False
        self.restart_coordinator()
        with patch.object(coordinator.time, "time", return_value=checkpoint.retry_at):
            pilot.coordinator.tick()
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/feat/issue-11:README.md"), "After")

    def test_existing_worktree_on_another_branch_preserves_changes(self):
        pilot = self.pilot
        pilot.status = TODO
        git(pilot.coordinator.root, "worktree", "add", "-b", "other-task", str(pilot.worktree), "HEAD")
        saved = pilot.worktree / "uncommitted.txt"
        saved.write_text("Keep this\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "занят другой веткой"):
            pilot.coordinator.tick()
        self.assertEqual(saved.read_text(encoding="utf-8"), "Keep this\n")
        self.assertEqual(pilot.status, TODO)
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        self.assertEqual(pilot.pr_created, 0)

    def test_pr_created_before_checkpoint_is_reused_without_developing_or_pushing_again(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.auto_review = False
        manager = pilot.coordinator
        checkpoint = manager.run_state.checkpoint

        def stop_after_pr(issue, phase, *, pr_url=None):
            if phase == "pr-created":
                raise subprocess.CalledProcessError(1, ("checkpoint",), stderr="process stopped")
            return checkpoint(issue, phase, pr_url=pr_url)

        with patch.object(manager.run_state, "checkpoint", side_effect=stop_after_pr), patch.object(
            coordinator.time, "time", return_value=1000,
        ):
            manager.tick()
        self.assertEqual(pilot.status, IN_PROGRESS)
        self.assertEqual(manager.run_state.get(11).phase, "pushed")
        self.assertEqual(pilot.pr_created, 1)
        self.restart_coordinator()
        manager = pilot.coordinator
        with patch.object(coordinator.time, "time", return_value=manager.run_state.get(11).retry_at), patch.object(
            manager, "git", wraps=manager.git,
        ) as git_calls:
            self.assertIn("передан на ревью", manager.tick())
        self.assertFalse(any(call.args[0] == "push" for call in git_calls.call_args_list))
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(pilot.status, IN_REVIEW)

    def test_clearing_operator_block_resumes_without_status_change(self):
        pilot = self.pilot
        pilot.status = TODO
        pilot.developer_outcome = "needs-human"
        with self.assertRaisesRegex(RuntimeError, "запросил решение"):
            pilot.coordinator.tick()
        self.assertEqual(pilot.status, IN_PROGRESS)
        self.assertTrue(pilot.worktree.exists())
        self.assertNotIn("верни задачу в Todo", pilot.comments[-1])
        self.assertIn(OPERATOR_LABEL, pilot.labels)
        pilot.labels.remove(OPERATOR_LABEL)
        self.restart_coordinator()
        with patch.object(pilot.coordinator, "run_codex", return_value=("Причина", "Изменение")) as develop:
            self.assertIn("передан на ревью", pilot.coordinator.tick())
        develop.assert_called_once()
        self.assertEqual(pilot.status_writes, [IN_PROGRESS])
        self.assertEqual(pilot.pr_created, 1)



class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pilot = Pilot(Path(directory.name).resolve())

    def test_publishes_one_task_and_hands_it_to_review(self):
        pilot = self.pilot
        with patch.object(coordinator, "run_command", pilot.run):
            result = pilot.coordinator.tick()

        self.assertIn("передан на ревью", result)
        self.assertIn(UPDATED_BODY, pilot.prompt)
        self.assertEqual(pilot.checked, ["ruff", "pytest"])
        self.assertEqual(pilot.status, coordinator.REVIEW)
        self.assertEqual(pilot.pr_title, "Описать запуск координатора")
        self.assertIn(("create_pr", "Описать запуск координатора"), pilot.coordinator_app.actors)
        self.assertTrue(any(action == "comment" for action, _ in pilot.coordinator_app.actors))
        self.assertEqual(
            pilot.pr_body,
            "Closes #11\n\n"
            "## Зачем\n\nПорядок запуска координатора не описан.\n\n"
            "## Что изменилось\n\nВ README добавлена команда запуска и ссылка на Issue &#35;7.\n\n"
            "## Проверки\n\n- `ruff check .` — прошёл.\n- `pytest` — прошёл.\n",
        )
        self.assertTrue(pilot.worktree.exists())
        self.assertEqual(git(pilot.coordinator.root, "branch", "--show-current"), "main")
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/main:README.md"), "Before")
        self.assertEqual(git(pilot.coordinator.root, "show", "origin/feat/issue-11:README.md"), "After")

    def test_squash_merges_only_approved_head(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.labels.add(coordinator.AUTO_MERGE)
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
            result = pilot.coordinator.tick()
        self.assertIn("влит", result)
        self.assertEqual(len(bot.submissions), 1)
        self.assertEqual(bot.submissions[0]["commit_id"], head)
        self.assertIn(("merge_pr", 12, head), pilot.coordinator_app.actors)
        self.assertEqual(pilot.merge_calls, [("app", 12, head, "squash")])

    def test_old_approval_does_not_merge_updated_pr_head(self):
        pilot = self.pilot
        reviewer = FakeReviewApp()
        pilot.coordinator.reviewer = reviewer
        pilot.labels.add(coordinator.AUTO_MERGE)
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
        old_head = git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11")
        reviewer.submissions.append({
            "user": {"login": reviewer.login()}, "state": "APPROVED",
            "commit_id": old_head, "body": "<!-- session-monitor-review:11:old -->",
        })
        update_worktree = pilot.directory / "wt-approved-head-update"
        git(pilot.coordinator.root, "worktree", "add", "--detach", str(update_worktree), old_head)
        (update_worktree / "followup.txt").write_text("new head\n", encoding="utf-8")
        git(update_worktree, "add", "followup.txt")
        git(update_worktree, "commit", "--no-gpg-sign", "-m", "Update approved PR head")
        new_head = git(update_worktree, "rev-parse", "HEAD")
        git(update_worktree, "push", "origin", "HEAD:refs/heads/feat/issue-11")
        git(pilot.coordinator.root, "worktree", "remove", str(update_worktree))
        pilot.status = coordinator.REVIEW

        with patch.object(coordinator, "run_command", pilot.run):
            result = pilot.coordinator.tick()

        self.assertIn("влит", result)
        self.assertNotEqual(new_head, old_head)
        self.assertEqual(reviewer.submissions[-1]["state"], "APPROVED")
        self.assertEqual(reviewer.submissions[-1]["commit_id"], new_head)
        self.assertEqual(pilot.merge_calls, [("app", 12, new_head, "squash")])

    def test_pilot_stops_at_pr_without_app(self):
        pilot = self.pilot
        pilot.labels.add(coordinator.AUTO_MERGE)
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            self.assertIn(coordinator.PILOT, "\n".join(pilot.comments))
            pilot.coordinator.tick()
        self.assertEqual(pilot.review_runs, 0)
        self.assertIn("не настроен GitHub App", pilot.comments[-1])
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertFalse(pilot.merge_calls)

    def test_approval_without_label_waits_for_operator(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.coordinator.tick()
        self.assertEqual(bot.submissions[0]["state"], "APPROVED")
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertFalse(pilot.merge_calls)

    def test_failed_ci_repairs_the_same_pr_before_review(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.check_bucket = "fail"
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            head = pilot.coordinator.pull_request(11).head
            pilot.coordinator.tick()
            repaired = pilot.coordinator.pull_request(11)
            self.assertNotEqual(repaired.head, head)
            self.assertEqual(repaired.number, 12)
            self.assertEqual(pilot.review_runs, 0)
            self.assertEqual(pilot.status, coordinator.REVIEW)
            self.assertIn("pytest: test_order failed", pilot.prompt)
            self.assertIn(CI_URL, pilot.prompt)
            pilot.check_bucket = "pass"
            pilot.coordinator.tick()
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(pilot.development_runs, 2)
        self.assertEqual(bot.submissions[0]["commit_id"], repaired.head)
        self.assertFalse(pilot.merge_calls)

    def test_ci_repair_limit_survives_restarts(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.check_bucket = "fail"
        root = pilot.coordinator.root
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            for attempt in range(1, 4):
                pilot.coordinator = coordinator.Coordinator(
                    root, "acme/demo", "fake-codex", bot, mode="labels",
                    coordinator_app=pilot.coordinator_app,
                )
                pilot.coordinator.tick()
                self.assertIn(f"Попытка {attempt} из 3", pilot.prompt)
            result = pilot.coordinator.tick()
        self.assertIn("Использованы все 3 попытки", result)
        self.assertIn(CI_URL, pilot.comments[-1])
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertEqual(pilot.development_runs, 4)
        self.assertEqual(pilot.pr_created, 1)

    def test_same_failed_commit_does_not_spend_another_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.check_bucket = "fail"
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            original = pilot.coordinator.pull_request(11)
            pilot.coordinator.tick()
            first = pilot.coordinator.ci_repair_attempt(original, coordinator.CIFailure(CI_URL))
            repeated = pilot.coordinator.ci_repair_attempt(original, coordinator.CIFailure(CI_URL))
        self.assertEqual(first, repeated)
        self.assertEqual(pilot.development_runs, 2)
        self.assertEqual(pilot.status, coordinator.REVIEW)

    def ci_repair_attempt_count(self, pilot):
        path = pilot.coordinator.state_dir / "ci-repairs.db"
        if not path.exists():
            return 0
        with closing(sqlite3.connect(path)) as database, database:
            return database.execute("SELECT COUNT(*) FROM ci_repairs").fetchone()[0]

    def test_retrying_third_failed_ci_head_does_not_create_a_fourth_attempt(self):
        pilot = self.pilot
        manager = pilot.coordinator
        failure = coordinator.CIFailure(CI_URL)
        for index in range(1, 4):
            pull = coordinator.PullRequest(12, PR_URL, f"head-{index}", "base", "author", "MERGEABLE", "CLEAN")
            self.assertEqual(manager.ci_repair_attempt(pull, failure, reserve=True), index)
        self.assertEqual(manager.ci_repair_attempt(pull, failure, reserve=True), 3)
        another_head = coordinator.PullRequest(12, PR_URL, "head-4", "base", "author", "MERGEABLE", "CLEAN")
        with self.assertRaisesRegex(RuntimeError, "все 3 попытки"):
            manager.ci_repair_attempt(another_head, failure, reserve=True)

    def test_github_failure_does_not_spend_ci_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.check_error = True
            pilot.coordinator.tick()
            self.assertFalse((pilot.coordinator.state_dir / "ci-repairs.db").exists())
            pilot.status = coordinator.REVIEW
            pilot.check_error = False
            pilot.check_bucket = "fail"
            pilot.ci_log_error = True
            pilot.coordinator.pull_request(11)
            pilot.coordinator.tick()
        self.assertEqual(self.ci_repair_attempt_count(pilot), 0)
        self.assertEqual(pilot.development_runs, 1)
        self.assertEqual(pilot.status, coordinator.REVIEW)

    def test_push_failure_does_not_spend_ci_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.status = coordinator.REVIEW
            pilot.check_bucket = "fail"
            pilot.coordinator.pull_request(11)
            pilot.fail_push = True
            pilot.coordinator.tick()
        self.assertEqual(self.ci_repair_attempt_count(pilot), 0)
        self.assertEqual(pilot.status, coordinator.IN_PROGRESS)

    def test_issue_comment_failure_does_not_spend_ci_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.status = coordinator.REVIEW
            pilot.check_bucket = "fail"
            pilot.coordinator.pull_request(11)
            pilot.fail_ci_comment = True
            pilot.coordinator.tick()
        self.assertEqual(self.ci_repair_attempt_count(pilot), 0)
        self.assertEqual(pilot.status, coordinator.IN_PROGRESS)

    def test_sent_branch_comment_failure_keeps_successful_push_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.status = coordinator.REVIEW
            pilot.check_bucket = "fail"
            pull = pilot.coordinator.pull_request(11)
            pilot.fail_sent_branch_comment = True
            pilot.coordinator.tick()
        self.assertNotEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), pull.head)
        self.assertEqual(self.ci_repair_attempt_count(pilot), 1)
        self.assertEqual(pilot.status, coordinator.IN_PROGRESS)

    def test_review_transition_failure_keeps_successful_push_attempt(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.status = coordinator.REVIEW
            pilot.check_bucket = "fail"
            pull = pilot.coordinator.pull_request(11)
            pilot.fail_review_transition = True
            pilot.coordinator.tick()
        self.assertNotEqual(git(pilot.coordinator.root, "rev-parse", "origin/feat/issue-11"), pull.head)
        self.assertEqual(self.ci_repair_attempt_count(pilot), 1)
        self.assertEqual(pilot.status, coordinator.IN_PROGRESS)

    def test_waits_until_pending_ci_passes(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.check_bucket = "pending"
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.coordinator.tick()
        self.assertTrue(pilot.ci_watched)
        self.assertEqual(bot.submissions[0]["state"], "APPROVED")
        self.assertFalse((pilot.coordinator.state_dir / "ci-repairs.db").exists())

    def test_does_not_merge_after_operator_removes_label(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.labels.add(coordinator.AUTO_MERGE)

        def remove_label(number, head, event, body):
            pilot.labels.remove(coordinator.AUTO_MERGE)
            return submit(number, head, event, body)

        submit = bot.submit
        with patch.object(coordinator, "run_command", pilot.run), patch.object(
            bot, "submit", side_effect=remove_label,
        ):
            pilot.coordinator.tick()
            pilot.coordinator.tick()
        self.assertEqual(bot.submissions[0]["state"], "APPROVED")
        self.assertFalse(pilot.merge_calls)
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)

    def test_reuses_pull_and_stops_after_third_round(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot
        pilot.review_outcome = "changes-requested"
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            original_description = pilot.pr_body
            for _ in range(3):
                pilot.coordinator.tick()
        self.assertEqual(pilot.pr_created, 1)
        self.assertEqual(pilot.pr_body, original_description)
        self.assertEqual(pilot.development_runs, 3)
        self.assertEqual(pilot.review_runs, 3)
        self.assertEqual(len({review["commit_id"] for review in bot.submissions}), 3)
        self.assertIn("Раунд 3 из 3", bot.submissions[-1]["body"])
        self.assertIn("Раунд 2 из 3", pilot.prompt)
        self.assertEqual(pilot.checked, ["ruff", "pytest"] * 3)
        self.assertTrue(pilot.worktree.exists())
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertFalse(pilot.merge_calls)

    def test_head_changes_during_review_defers_submission(self):
        pilot = self.pilot
        bot = FakeReviewApp()
        pilot.coordinator.reviewer = bot

        def update_head(issue, pull):
            git(pilot.worktree, "commit", "--allow-empty", "-m", "Other commit")
            git(pilot.worktree, "push", "origin", "feat/issue-11")
            return "approved", "Checked"

        with patch.object(coordinator, "run_command", pilot.run), patch.object(
            pilot.coordinator, "review_codex", side_effect=update_head,
        ):
            pilot.coordinator.tick()
            result = pilot.coordinator.tick()
        self.assertIn("будет повторено", result)
        self.assertFalse(bot.submissions)
        self.assertFalse(pilot.merge_calls)

    def test_merge_failure_reports_reason_to_operator(self):
        pilot = self.pilot
        pilot.coordinator.reviewer = FakeReviewApp()
        pilot.labels.add(coordinator.AUTO_MERGE)
        pilot.merge_error = "Repository rule blocked squash merge"
        with patch.object(coordinator, "run_command", pilot.run):
            pilot.coordinator.tick()
            pilot.coordinator.tick()
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertIn(pilot.merge_error, pilot.comments[-1])
        self.assertIsNone(pilot.coordinator.run_state.merge_commits(11))
        self.assertTrue(pilot.worktree.exists())

    def test_changed_issue_stops_publication_and_keeps_the_worktree(self):
        pilot = self.pilot
        pilot.change_during_run = True
        with patch.object(coordinator, "run_command", pilot.run), self.assertRaisesRegex(
            RuntimeError, "Issue изменился во время работы"
        ):
            pilot.coordinator.tick()

        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertEqual(pilot.pr_body, "")
        self.assertEqual((pilot.worktree / "README.md").read_text(encoding="utf-8"), "After\n")

    def test_missing_criteria_are_sent_to_the_operator(self):
        pilot = self.pilot
        pilot.body = "Пока нет критериев."
        with patch.object(coordinator, "run_command", pilot.run):
            result = pilot.coordinator.tick()

        self.assertIn("ждёт критериев", result)
        self.assertEqual(pilot.status, coordinator.NEEDS_HUMAN)
        self.assertFalse(pilot.called_codex)
        self.assertFalse(pilot.worktree.exists())
