from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

BACKLOG, TODO, IN_PROGRESS, IN_REVIEW, DONE = (
    "Backlog", "Todo", "In progress", "In review", "Done",
)
REQUIRED_STATUSES = {BACKLOG, TODO, IN_PROGRESS, IN_REVIEW, DONE}
OPERATOR_LABEL = "needs-human"
NO_STATUS = "Без статуса"
PRIORITY_FIELD = "Priority"
PRIORITY_ORDER = {"Urgent": 0, "High": 1, "Medium": 2, "Low": 3}


class StatusAPIError(RuntimeError):
    pass


def status_mode(repo: str, mode: str = "native") -> str:
    if mode not in {"native", "labels"}:
        raise ValueError("GITHUB_STATUS_MODE должен быть native или labels.")
    if mode == "labels" and repo.lower() == "ivstig/session-monitor":
        raise ValueError("ivstig/session-monitor использует нативные статусы GitHub.")
    return mode


@dataclass(frozen=True)
class NativeIssue:
    number: int
    title: str
    body: str
    state: str
    labels: frozenset[str]
    url: str
    status: str | None

    @classmethod
    def from_response(cls, item: dict):
        try:
            status = item["status"]
            issue = cls(
                item["number"], item["title"], item["body"] or "", item["state"].upper(),
                frozenset(label["name"] for label in item["labels"]), item["html_url"],
                status["name"] if status is not None else None,
            )
            if (
                type(issue.number) is not int or issue.state not in {"OPEN", "CLOSED"}
                or not isinstance(issue.title, str) or not isinstance(issue.body, str)
                or not issue.url.startswith("https://github.com/")
                or (status is not None and not (
                    isinstance(issue.status, str) and issue.status and type(status["id"]) is int
                ))
            ):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise StatusAPIError("GitHub API вернул Issue без корректного поля status или данных задачи.") from None
        return issue


class NativeIssues:
    def __init__(self, repo: str, run: Callable[..., str]):
        self.endpoint = f"repos/{repo}"
        self.run = run

    def request(self, route: str, method: str = "GET", *options: str):
        try:
            output = self.run(
                "api", f"{self.endpoint}/{route}", "--method", method,
                "-H", "Accept: application/vnd.github+json",
                "-H", "X-GitHub-Api-Version: 2026-03-10", *options,
            )
            return json.loads(output)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            detail = (getattr(error, "stderr", None) or str(error)).strip()[:500]
            raise StatusAPIError(f"GitHub API {method} {route}: {detail}") from error

    def statuses(self) -> dict[str, int]:
        items = self.request("planning-statuses")
        try:
            if not isinstance(items, list):
                raise TypeError
            statuses = {item["name"]: item["id"] for item in items}
            if len(items) != len(statuses) or any(
                not isinstance(name, str) or type(status_id) is not int
                for name, status_id in statuses.items()
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise StatusAPIError("GitHub API вернул некорректный список нативных статусов.") from None
        missing = REQUIRED_STATUSES - statuses.keys()
        if missing:
            raise StatusAPIError(f"GitHub API не вернул статусы: {', '.join(sorted(missing))}.")
        return statuses

    def list(self, state: str, statuses: dict[str, int]) -> list[NativeIssue]:
        pages = self.request(f"issues?state={state}&per_page=100", "GET", "--paginate", "--slurp")
        if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
            raise StatusAPIError("GitHub API вернул некорректный список Issues.")
        issues = []
        for page in pages:
            for item in page:
                if not isinstance(item, dict):
                    raise StatusAPIError("GitHub API вернул некорректный список Issues.")
                if "pull_request" in item:
                    continue
                issue = NativeIssue.from_response(item)
                if issue.status is not None and statuses.get(issue.status) != item["status"]["id"]:
                    raise StatusAPIError(f"Issue #{issue.number}: статус отсутствует в списке planning-statuses.")
                issues.append(issue)
        return issues

    def priority(self, number: int) -> str | None:
        values = self.request(f"issues/{number}/issue-field-values")
        if not isinstance(values, list):
            raise StatusAPIError(f"Issue #{number}: GitHub вернул некорректные значения полей.")
        matching = [
            value for value in values
            if isinstance(value, dict) and value.get("issue_field_name") == PRIORITY_FIELD
        ]
        if not matching:
            return None
        if len(matching) != 1 or matching[0].get("data_type") != "single_select":
            raise StatusAPIError(f"Issue #{number}: поле Priority настроено некорректно.")
        option = matching[0].get("single_select_option")
        name = option.get("name") if isinstance(option, dict) else None
        if name not in PRIORITY_ORDER:
            raise StatusAPIError(f"Issue #{number}: неизвестный приоритет в поле Priority.")
        return name

    def blocked_by(self, number: int) -> list[NativeIssue]:
        values = self.request(f"issues/{number}/dependencies/blocked_by")
        if not isinstance(values, list):
            raise StatusAPIError(f"Issue #{number}: GitHub вернул некорректные зависимости.")
        blockers = []
        for value in values:
            if not isinstance(value, dict):
                raise StatusAPIError(f"Issue #{number}: GitHub вернул некорректную зависимость.")
            try:
                blockers.append(NativeIssue.from_response(value))
            except StatusAPIError:
                raise StatusAPIError(f"Issue #{number}: GitHub вернул некорректную зависимость.") from None
        return blockers

    def open_blockers(self, number: int) -> list[NativeIssue]:
        return [
            blocker for blocker in self.blocked_by(number)
            if blocker.state == "OPEN" and blocker.status != DONE
        ]

    def ready_todo(self, issues: list[NativeIssue]) -> list[NativeIssue]:
        ready = [
            issue for issue in issues
            if OPERATOR_LABEL not in issue.labels and not self.open_blockers(issue.number)
        ]
        priorities = {issue.number: self.priority(issue.number) for issue in ready}
        return sorted(
            ready,
            key=lambda issue: (PRIORITY_ORDER.get(priorities[issue.number], len(PRIORITY_ORDER)), issue.number),
        )

    def get(self, number: int) -> NativeIssue:
        return NativeIssue.from_response(self.request(f"issues/{number}"))

    def set_status(self, number: int, target: str) -> None:
        data = self.request(f"issues/{number}", "PATCH", "-f", f"status={target}")
        issue = NativeIssue.from_response(data)
        if issue.number != number or issue.state != "OPEN" or issue.status != target:
            raise StatusAPIError(f"GitHub API не подтвердил статус {target} для Issue #{number}.")

    def block(self, number: int) -> None:
        labels = self.request(f"issues/{number}/labels", "POST", "-f", f"labels[]={OPERATOR_LABEL}")
        if not isinstance(labels, list) or not any(
            isinstance(label, dict) and label.get("name") == OPERATOR_LABEL for label in labels
        ):
            raise StatusAPIError(f"GitHub API не подтвердил лейбл {OPERATOR_LABEL} для Issue #{number}.")
