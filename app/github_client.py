import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from app.issue_status import (
    NO_STATUS,
    OPERATOR_LABEL,
    NativeIssues,
    StatusAPIError,
    status_mode,
)

PIPELINE_LABELS = ("status:todo", "status:in-progress", "status:review", "status:needs-human")
ISSUE_LIMIT = 1000


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    url: str
    needs_operator: bool = False


@dataclass(frozen=True)
class Pipeline:
    groups: dict[str, list[Issue]] = field(default_factory=dict)
    message: str = ""
    checks: dict[str, str] = field(default_factory=dict)


def fetch_pipeline(repo: str, mode: str = "native") -> Pipeline:
    if not repo:
        return Pipeline(checks={
            "GitHub": "Интеграция отключена. Чтобы подключить Issues, укажите GITHUB_REPO в .env "
                      "и перезапустите Session Monitor.",
        })

    cli_label, auth_label, repo_label = "GitHub CLI", "Авторизация GitHub", "Доступ к репозиторию"
    checks = dict.fromkeys((cli_label, auth_label, repo_label), "Не проверено.")
    pipeline = Pipeline(checks=checks)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+", repo):
        checks[repo_label] = "Укажите GITHUB_REPO в формате owner/repo в .env и перезапустите Session Monitor."
        return pipeline

    install = (
        "Установите GitHub CLI командой winget install --id GitHub.cli --exact. "
        "Откройте новый PowerShell и перезапустите Session Monitor."
    )

    executable = shutil.which("gh")
    if executable is None:
        checks[cli_label] = f"GitHub CLI (gh) не найден в PATH. {install}"
        return pipeline
    checks[cli_label] = "GitHub CLI (gh) найден в PATH."

    def run(*args: str) -> str:
        return subprocess.run(
            [executable, *args], check=True, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=15,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"},
        ).stdout

    try:
        run("auth", "status", "--active", "--hostname", "github.com")
    except OSError:
        checks[cli_label] = f"Не удалось запустить GitHub CLI (gh). {install}"
        return pipeline
    except subprocess.TimeoutExpired:
        checks[auth_label] = "Проверка авторизации заняла слишком много времени. Проверьте сеть и повторите проверку."
        return pipeline
    except subprocess.SubprocessError:
        checks[auth_label] = (
            "Авторизация GitHub не подтверждена. Проверьте сеть и выполните gh auth status. "
            "Для входа выполните gh auth login --hostname github.com."
        )
        return pipeline
    checks[auth_label] = "Авторизация GitHub подтверждена."

    try:
        run("api", f"repos/{repo}", "--silent")
    except (OSError, subprocess.SubprocessError):
        checks[repo_label] = (
            "Репозиторий недоступен. Проверьте сеть, значение GITHUB_REPO и право чтения "
            "у активного аккаунта gh. После изменения .env перезапустите Session Monitor."
        )
        return pipeline
    checks[repo_label] = "Репозиторий доступен."
    return replace(_fetch_issues(repo, mode, run), checks=checks)


def _fetch_issues(repo: str, mode: str, run: Callable[..., str]) -> Pipeline:
    try:
        mode = status_mode(repo, mode)
    except ValueError as error:
        return Pipeline(message=str(error))
    if mode == "native":
        native = NativeIssues(repo, run)
        try:
            statuses = native.statuses()
            issues = native.list("all", statuses)
        except StatusAPIError:
            return Pipeline(message="GitHub Issues недоступны. Проверьте доступ к Issues и нативным статусам.")
        groups = {name: [] for name in statuses}
        for issue in issues:
            groups.setdefault(issue.status or NO_STATUS, []).append(
                Issue(issue.number, issue.title, issue.url, OPERATOR_LABEL in issue.labels)
            )
        return Pipeline(groups)

    try:
        issues = json.loads(run(
            "issue", "list", "--repo", repo, "--state", "open",
            "--limit", str(ISSUE_LIMIT), "--json", "number,title,labels,url",
        ))
    except (OSError, ValueError, subprocess.SubprocessError):
        return Pipeline(message="GitHub Issues недоступны. Проверьте, что Issues включены и доступны аккаунту gh.")

    if not isinstance(issues, list):
        return Pipeline(message="GitHub CLI вернул неожиданный формат данных. Обновите gh и повторите проверку.")

    groups = {label: [] for label in PIPELINE_LABELS}
    for item in issues:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        title = item.get("title")
        url = item.get("url")
        labels = item.get("labels")
        if (
            type(number) is not int
            or not isinstance(title, str)
            or not isinstance(url, str)
            or not url.startswith("https://github.com/")
            or not isinstance(labels, list)
        ):
            continue
        issue = Issue(number, title, url)
        for label in labels:
            if isinstance(label, dict) and (name := label.get("name")) in PIPELINE_LABELS:
                groups[name].append(issue)
    message = f"Достигнут лимит выгрузки — {ISSUE_LIMIT} открытых задач." if (
        len(issues) >= ISSUE_LIMIT
    ) else ""
    return Pipeline(groups, message)
