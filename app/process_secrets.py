import os
import re

GH_TOKENS = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
GITHUB_TOKEN = re.compile(r"(?:gh[pousr]_|github_pat_)[a-zA-Z0-9_]+")
APP_TOKEN = re.compile(r"(?:gh[su]_[a-zA-Z0-9_]+|eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+)")
PRIVATE_KEY = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)")


def is_app_credential(value: str) -> bool:
    return bool(APP_TOKEN.search(value) or PRIVATE_KEY.search(value))


def sensitive_name(name: str) -> bool:
    return name.startswith(("SESSION_MONITOR_REVIEWER_", "SESSION_MONITOR_COORDINATOR_", "GITHUB_APP_", "GH_APP_"))


def child_env(command: str) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not sensitive_name(key.upper())
        and not is_app_credential(value)
        and (command in {"git", "gh"} or key.upper() not in GH_TOKENS)
        and key.upper() != "GH_DEBUG"
    }
    if command == "gh":
        env["GH_HOST"] = "github.com"
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GH_PROMPT_DISABLED="1")
    return env


def redact(text: str) -> str:
    text = PRIVATE_KEY.sub("[секрет скрыт]", text)
    text = APP_TOKEN.sub("[секрет скрыт]", text)
    text = GITHUB_TOKEN.sub("[секрет скрыт]", text)
    secrets = {
        line.strip()
        for key, value in os.environ.items()
        if key.upper() in GH_TOKENS or (sensitive_name(key.upper()) and key.upper().endswith(("_TOKEN", "_KEY")))
        for line in value.splitlines() if line.strip()
    }
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[секрет скрыт]")
    return text
