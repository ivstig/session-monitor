import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt

APP_ID_ENV = "SESSION_MONITOR_REVIEWER_APP_ID"
KEY_ENV = "SESSION_MONITOR_REVIEWER_PRIVATE_KEY"
COORDINATOR_APP_ID_ENV = "SESSION_MONITOR_COORDINATOR_APP_ID"
COORDINATOR_KEY_ENV = "SESSION_MONITOR_COORDINATOR_PRIVATE_KEY"


class GitHubAppAPIError(RuntimeError):
    def __init__(self, status_code: int | None, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = status_code is None or status_code == 429 or status_code >= 500


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(path: str, token: str, body: dict | None = None, method: str | None = None):
    request = Request(
        f"https://api.github.com{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            payload = json.load(error)
            if isinstance(payload, dict):
                detail = payload.get("message", "")
                problems = payload.get("errors")
                if problems:
                    detail = f"{detail}: {json.dumps(problems, ensure_ascii=False)}"
            else:
                detail = ""
        except (ValueError, OSError):
            detail = ""
        detail = f" {detail[:400]}" if isinstance(detail, str) and detail else ""
        raise GitHubAppAPIError(error.code, f"\u0047\u0069\u0074\u0048\u0075\u0062\u0020\u0041\u0070\u0070\u0020\u0041\u0050\u0049\u0020\u0432\u0435\u0440\u043d\u0443\u043b\u0020\u0048\u0054\u0054\u0050 {error.code}.{detail} ({path}).") from None
    except URLError as error:
        raise GitHubAppAPIError(None, f"\u0047\u0069\u0074\u0048\u0075\u0062\u0020\u0041\u0070\u0070\u0020\u0041\u0050\u0049\u0020\u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d\u003a {error.reason}") from None


def _graphql(query: str, token: str, variables: dict):
    request = Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise GitHubAppAPIError(error.code, f"GitHub GraphQL вернул HTTP {error.code}.") from None
    except URLError as error:
        raise GitHubAppAPIError(None, f"GitHub GraphQL недоступен: {error.reason}") from None
    if not isinstance(payload, dict) or payload.get("errors"):
        raise GitHubAppAPIError(422, "GitHub GraphQL отклонил удаление ветки.")
    return payload.get("data")


class InstallationApp:
    def __init__(self, repo: str, app_id: str, private_key: str, permissions: dict[str, str], role: str):
        self.repo = repo
        self.app_id = app_id
        self._private_key = private_key
        self.permissions = permissions
        self.role = role
        self._token = ""
        self._expires = 0.0
        self._login = ""

    def _installation_token(self) -> str:
        now = time.time()
        if self._expires > now + 60:
            return self._token
        try:
            app_jwt = jwt.encode(
                {"iat": int(now) - 60, "exp": int(now) + 540, "iss": self.app_id},
                self._private_key,
                algorithm="RS256",
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            raise RuntimeError(f"Не удалось подписать JWT приложения {self.role}. Проверь приватный ключ.") from None
        if not self._login:
            app = _request("/app", app_jwt)
            self._login = f"{app['slug']}[bot]"
        installation = _request(f"/repos/{self.repo}/installation", app_jwt)
        token = _request(
            f"/app/installations/{installation['id']}/access_tokens",
            app_jwt,
            {"repositories": [self.repo.split("/", 1)[1]], "permissions": self.permissions},
        )
        granted = token["permissions"]
        if not isinstance(granted, dict) or any(
            granted.get(name) != access for name, access in self.permissions.items()
        ):
            raise RuntimeError(f"GitHub не выдал запрошенные права приложению {self.role}.")
        self._expires = datetime.fromisoformat(token["expires_at"]).astimezone(UTC).timestamp()
        self._token = token["token"]
        return self._token

    def login(self) -> str:
        self._installation_token()
        return self._login

    def request(self, path: str, method: str = "GET", body: dict | None = None):
        return _request(path, self._installation_token(), body, method)


class ReviewApp(InstallationApp):
    def __init__(self, repo: str, app_id: str, private_key: str):
        super().__init__(repo, app_id, private_key, {"pull_requests": "write"}, "Ревьюера")

    def check_ready(self) -> None:
        try:
            pulls = _request(f"/repos/{self.repo}/pulls?per_page=1", self._installation_token())
            if not isinstance(pulls, list):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("GitHub вернул некорректный ответ для приложения Ревьюера.") from None

    def reviews(self, number: int) -> list[dict]:
        reviews = []
        page = 1
        while True:
            batch = _request(
                f"/repos/{self.repo}/pulls/{number}/reviews?per_page=100&page={page}",
                self._installation_token(),
            )
            reviews.extend(batch)
            if len(batch) < 100:
                return reviews
            page += 1

    def submit(self, number: int, head: str, event: str, body: str) -> dict:
        return _request(
            f"/repos/{self.repo}/pulls/{number}/reviews",
            self._installation_token(),
            {"commit_id": head, "event": event, "body": body},
        )


class CoordinatorApp(InstallationApp):
    def __init__(self, repo: str, app_id: str, private_key: str):
        super().__init__(
            repo, app_id, private_key,
            {"contents": "write", "issues": "write", "pull_requests": "write"}, "Координатора",
        )

    def check_ready(self) -> None:
        try:
            issues = self.request(f"/repos/{self.repo}/issues?per_page=1")
            pulls = self.request(f"/repos/{self.repo}/pulls?per_page=1")
            main_ref = self.request(f"/repos/{self.repo}/git/ref/heads/main")
            if (
                not isinstance(issues, list) or not isinstance(pulls, list)
                or not isinstance(main_ref, dict) or main_ref.get("ref") != "refs/heads/main"
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("GitHub вернул некорректный ответ для приложения Координатора.") from None

    def comment(self, number: int, body: str) -> dict:
        return self.request(
            f"/repos/{self.repo}/issues/{number}/comments", "POST", {"body": body},
        )

    def create_pull_request(self, title: str, body: str, head: str, base: str) -> dict:
        return self.request(
            f"/repos/{self.repo}/pulls", "POST",
            {"title": title, "body": body, "head": head, "base": base},
        )

    def prepare_merge(self, number: int, head: str) -> Callable[[], dict]:
        return partial(
            _request, f"/repos/{self.repo}/pulls/{number}/merge", self._installation_token(),
            {"sha": head, "merge_method": "squash"}, "PUT",
        )

    def delete_branch(self, branch: str, expected_head: str) -> None:
        repository = self.request(f"/repos/{self.repo}")
        repository_id = repository.get("node_id") if isinstance(repository, dict) else None
        if not isinstance(repository_id, str):
            raise RuntimeError("GitHub не вернул идентификатор репозитория.")
        data = _graphql(
            "mutation($repositoryId: ID!, $refUpdates: [RefUpdate!]!) { "
            "updateRefs(input: {repositoryId: $repositoryId, refUpdates: $refUpdates}) { clientMutationId } }",
            self._installation_token(),
            {"repositoryId": repository_id, "refUpdates": [{
                "name": f"refs/heads/{branch}",
                "beforeOid": expected_head,
                "afterOid": "0" * 40,
                "force": False,
            }]},
        )
        if not isinstance(data, dict) or not isinstance(data.get("updateRefs"), dict):
            raise RuntimeError("GitHub не подтвердил удаление удалённой ветки.")

    def create_issue(self, title: str, body: str) -> dict:
        return self.request(
            f"/repos/{self.repo}/issues", "POST", {"title": title, "body": body},
        )
