import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_ISDIR, S_ISREG

LOOKBACK = timedelta(hours=48)
IDLE_AFTER = timedelta(hours=6)
RUNNING_FOR = timedelta(seconds=120)

APPROVAL_EVENTS = {
    "apply_patch_approval_request",
    "approval_request",
    "exec_approval_request",
    "request_permissions",
}
INPUT_EVENTS = {
    "elicitation_request",
    "request_user_input",
    "user_input_request",
}
INPUT_TOOLS = {"ask_user", "request_user_input", "request_user_input_async"}
INPUT_RESOLVED = {
    "approval_response",
    "elicitation_abandoned",
    "request_permissions_response",
    "user_input_response",
}
TOOL_CALLS = {"custom_tool_call", "function_call"}
TOOL_OUTPUTS = {"custom_tool_call_output", "function_call_output"}
WAITING_FOR_APPROVAL = "Требуется разрешение"
WAITING_FOR_INPUT = "Требуется ответ"


@dataclass(frozen=True)
class Session:
    session_id: str
    title: str
    cwd: str
    last_activity: datetime
    what_happened: str
    status: str
    input_text: str
    waiting_since: datetime | None
    file_mtime_ns: int
    waiting_request_line: int | None = None

    def waiting_prompt(self) -> tuple[str, str]:
        reason, _, prompt = self.input_text.partition(". ")
        if reason in (WAITING_FOR_APPROVAL, WAITING_FOR_INPUT):
            return reason, prompt
        return self.what_happened, "" if self.input_text == self.what_happened else self.input_text


@dataclass
class Turn:
    active: bool = False
    completed: bool = False
    summary: str = "Сессия создана"
    input_text: str = ""
    input_at: datetime | None = None
    input_call_id: str = ""
    input_line: int | None = None

    def start(self) -> None:
        self.active = True
        self.completed = False
        self.clear_input()

    def clear_input(self) -> None:
        self.input_text = ""
        self.input_at = None
        self.input_call_id = ""
        self.input_line = None

    def await_input(self, payload: dict, at: datetime, line_number: int, reason: str) -> None:
        arguments = payload.get("arguments") or payload.get("input") or payload
        if isinstance(arguments, str):
            arguments = _object(arguments)
        if not isinstance(arguments, dict):
            arguments = {}
        questions = arguments.get("questions")
        question_text = ""
        if isinstance(questions, list):
            question_text = "\n".join(
                text
                for question in questions
                if isinstance(question, dict)
                and (text := _string(question.get("question")) or _string(question.get("title")))
            )
        details = (
            question_text
            or _string(arguments.get("question"))
            or _string(arguments.get("message"))
            or _string(arguments.get("reason"))
            or _string(arguments.get("justification"))
        )
        self.input_text = f"{reason}. {details}" if details else reason
        self.input_at = at
        self.input_line = line_number
        self.input_call_id = ""
        # Результат асинхронного вызова подтверждает отправку запроса.
        if payload.get("name") != "request_user_input_async":
            self.input_call_id = _string(payload.get("call_id"))

    def resolve_input(self) -> None:
        self.start()
        self.summary = "Получен ответ на запрос Codex"

    def update(self, record_type: str, payload: dict, at: datetime, line_number: int) -> None:
        kind = _string(payload.get("type"))
        name = _string(payload.get("name"))
        role = payload.get("role")
        if kind == "task_started":
            self.start()
            self.summary = "Начат новый запрос"
        elif kind == "user_message" or (kind == "message" and role == "user"):
            self.start()
            self.summary = _message(payload) or "Получено сообщение пользователя"
        elif kind == "agent_message" or (kind == "message" and role == "assistant"):
            phase = payload.get("phase")
            final = phase == "final_answer" or (phase is None and kind == "message")
            self.summary = _message(payload) or self.summary
            self.active = not final
            self.completed = final
        elif kind in APPROVAL_EVENTS or (kind in TOOL_CALLS and name == "request_permissions"):
            self.await_input(payload, at, line_number, WAITING_FOR_APPROVAL)
        elif kind in INPUT_EVENTS or (
            kind in TOOL_CALLS
            and (name in INPUT_TOOLS or payload.get("namespace") == "message_user")
        ):
            self.await_input(payload, at, line_number, WAITING_FOR_INPUT)
        elif kind in INPUT_RESOLVED:
            call_id = _string(payload.get("call_id"))
            if self.input_at is not None and (
                not call_id or not self.input_call_id or call_id == self.input_call_id
            ):
                self.resolve_input()
        elif kind == "task_complete":
            self.active = False
            self.completed = True
            self.summary = _string(payload.get("last_agent_message")) or self.summary
        elif kind in {"task_aborted", "turn_aborted"}:
            self.active = False
            self.completed = False
            self.clear_input()
            self.summary = "Выполнение прервано"
        elif kind in TOOL_CALLS:
            self.active = True
            self.completed = False
            self.summary = f"Вызов инструмента: {name or 'инструмент'}"
        elif kind in TOOL_OUTPUTS:
            if self.input_call_id and payload.get("call_id") == self.input_call_id:
                self.resolve_input()
            elif self.active:
                self.summary = "Получен результат инструмента"
        elif record_type == "response_item" and kind == "reasoning":
            self.active = True
            self.completed = False
            self.summary = "Codex обрабатывает запрос"

    def status_at(self, now: datetime, last_activity: datetime) -> tuple[str, str, datetime | None]:
        age = now - last_activity
        if age >= IDLE_AFTER:
            return "idle", "", None
        if self.input_at is not None:
            return "waiting", self.input_text, self.input_at
        if self.completed:
            return "done", "", None
        if self.active and age < RUNNING_FOR:
            return "running", "", None
        return "idle", "", None


def _object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _message(payload: dict) -> str:
    content = payload.get("content")
    if isinstance(content, list):
        return "\n".join(
            text
            for part in content
            if isinstance(part, dict)
            and _string(part.get("type")).lower() in {"input_text", "output_text", "text"}
            and (text := _string(part.get("text")))
        )
    return _string(payload.get("message")) or _string(content)


def _request_text(payload: dict) -> str:
    text = _message(payload)
    if text.startswith("# AGENTS.md instructions for "):
        _, _, instructions = text.partition("\n")
        if instructions.lstrip().startswith("<INSTRUCTIONS>"):
            _, _, text = instructions.partition("</INSTRUCTIONS>")
            text = text.lstrip()
    if text.startswith("<environment_context>"):
        _, _, text = text.partition("</environment_context>")
    return text.strip()


def _conversation_payload(payload: dict) -> dict:
    item = payload.get("item")
    if payload.get("type") != "item_completed" or not isinstance(item, dict):
        return payload
    item_type = item.get("type")
    if item_type == "UserMessage":
        return {**item, "type": "message", "role": "user"}
    if item_type == "AgentMessage":
        return {**item, "type": "message", "role": "assistant"}
    return payload


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                return timestamp.astimezone(UTC)
        except (ValueError, OverflowError):
            return None
    return None


def _shorten(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    if len(compact) > limit:
        return compact[:limit - 1].rstrip() + "…"
    return compact


def parse_session(path: Path, now: datetime, file_mtime_ns: int) -> Session | None:
    file_mtime = datetime.fromtimestamp(file_mtime_ns / 1_000_000_000, UTC)
    last_activity = file_mtime
    session_id = ""
    title = ""
    first_request = ""
    cwd = ""
    turn = Turn()

    # Чтение допускает одновременную запись Codex. Незаконченную строку подхватит следующий опрос.
    # Номер строки запроса не меняется при дописывании журнала.
    with path.open("r", encoding="utf-8", errors="replace") as log:
        for line_number, line in enumerate(log, start=1):
            row = _object(line)
            payload = row.get("payload")
            record_type = row.get("type")
            if not isinstance(payload, dict) or not isinstance(record_type, str):
                continue
            at = _timestamp(row.get("timestamp")) or file_mtime
            last_activity = max(last_activity, at)
            if record_type == "session_meta":
                session_id = _string(payload.get("id")) or _string(payload.get("session_id"))
                title = _string(payload.get("title")) or _string(payload.get("name"))
                cwd = _string(payload.get("cwd")) or cwd
            elif record_type == "turn_context":
                cwd = _string(payload.get("cwd")) or cwd
            elif record_type in {"response_item", "event_msg"}:
                payload = _conversation_payload(payload)
                kind = _string(payload.get("type"))
                if not first_request and (
                    kind == "user_message"
                    or (kind == "message" and payload.get("role") == "user")
                ):
                    first_request = _request_text(payload)
                turn.update(record_type, payload, at, line_number)

    if not session_id:
        return None
    status, input_text, waiting_since = turn.status_at(now, last_activity)
    return Session(
        session_id=session_id,
        title=_shorten(title or first_request or "Сессия без названия", 110),
        cwd=cwd,
        last_activity=last_activity,
        what_happened=_shorten(input_text or turn.summary, 180),
        status=status,
        input_text=input_text,
        waiting_since=waiting_since,
        file_mtime_ns=file_mtime_ns,
        waiting_request_line=turn.input_line if waiting_since is not None else None,
    )


def scan_sessions(root: Path, now: datetime) -> list[Session]:
    if not S_ISDIR(root.stat().st_mode):
        raise FileNotFoundError(root)
    cutoff = (now - LOOKBACK).timestamp() * 1_000_000_000
    sessions: dict[str, Session] = {}
    for path in root.rglob("*.jsonl"):
        try:
            metadata = path.stat()
            file_mtime_ns = metadata.st_mtime_ns
            if not S_ISREG(metadata.st_mode) or file_mtime_ns < cutoff:
                continue
            session = parse_session(path, now, file_mtime_ns)
        except FileNotFoundError:
            # Codex мог переместить файл между перечислением и открытием.
            continue
        if session is not None:
            previous = sessions.get(session.session_id)
            if previous is None or session.last_activity > previous.last_activity:
                sessions[session.session_id] = session
    return list(sessions.values())
