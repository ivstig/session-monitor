import asyncio
import os
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlencode

from dotenv import dotenv_values
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.database import Database
from app.github_client import Pipeline, fetch_pipeline
from app.parser import scan_sessions
from app.process_secrets import redact
from app.scheduler import SCHEDULER_POLL_SECONDS, CoordinatorScheduler

APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent

STATUS_LABELS = {
    "waiting": "Waiting on you",
    "running": "Running",
    "done": "Done",
    "idle": "Idle",
}
PIPELINE_NAMES = {
    "status:todo": "К работе",
    "status:in-progress": "В работе",
    "status:review": "На ревью",
    "status:needs-human": "Нужен оператор",
}
Filter = Literal["all", "waiting", "running", "done", "idle"]
TEMPLATES = Jinja2Templates(directory=APP_DIR / "templates")


@dataclass(frozen=True)
class SessionFilters:
    status: Filter = "all"
    q: str = ""
    project: str = ""

    def query_string(self) -> str:
        return urlencode({key: value for key, value in asdict(self).items() if value})


DashboardFilters = Annotated[SessionFilters, Depends()]


@dataclass(frozen=True)
class Settings:
    sessions_dir: Path
    db_path: Path
    github_repo: str = ""
    poll_interval: int = 60
    github_status_mode: str = "native"

    @classmethod
    def from_env(cls):
        config = dotenv_values(PROJECT_DIR / ".env")
        config.update(os.environ)
        default_root = Path(os.environ.get("USERPROFILE") or Path.home()) / ".codex" / "sessions"
        configured_root = (config.get("CODEX_SESSIONS_DIR") or "").strip()
        sessions_dir = default_root
        if configured_root:
            sessions_dir = Path(os.path.expandvars(configured_root)).expanduser()
            if not sessions_dir.is_absolute():
                sessions_dir = PROJECT_DIR / sessions_dir
        try:
            poll_interval = int(config.get("POLL_INTERVAL_SECONDS") or "60")
            if poll_interval < 1:
                raise ValueError
        except ValueError:
            raise ValueError("POLL_INTERVAL_SECONDS должен быть целым положительным числом.") from None
        return cls(
            sessions_dir=sessions_dir,
            db_path=PROJECT_DIR / "monitor.db",
            github_repo=(config.get("GITHUB_REPO") or "").strip(),
            poll_interval=poll_interval,
            github_status_mode=(config.get("GITHUB_STATUS_MODE") or "native").strip(),
        )


class Monitor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.database = Database(settings.db_path)
        self.coordinator_scheduler = CoordinatorScheduler(
            settings.db_path, settings.db_path.parent, settings.github_repo,
        )
        self.last_checked: datetime | None = None
        self.last_successful_check: datetime | None = None
        self.scan_error = ""
        self.log_check = ""
        self.coordinator_scheduler_error = ""
        self.pipeline = Pipeline(message="Ожидается первая проверка GitHub Issues.")
        self.refresh_lock = asyncio.Lock()

    def collect_sessions(self) -> bool:
        now = datetime.now(UTC)
        try:
            sessions = scan_sessions(self.settings.sessions_dir, now)
            logs_found = bool(sessions) or any(
                path.is_file() for path in self.settings.sessions_dir.rglob("*.jsonl")
            )
            self.database.replace_sessions(sessions)
        except FileNotFoundError:
            self.scan_error = (
                "Папка журналов отсутствует. Укажите существующую папку в CODEX_SESSIONS_DIR "
                "и перезапустите Session Monitor."
            )
        except OSError:
            self.scan_error = "Не удалось прочитать журналы. Проверьте права чтения папки и файлов .jsonl."
        except sqlite3.Error:
            self.scan_error = "Не удалось обновить сессии. Проверьте права записи в monitor.db и папку проекта."
        else:
            self.scan_error = ""
            if logs_found:
                self.log_check = "Журналы Codex найдены."
            else:
                self.log_check = (
                    "В папке нет журналов Codex (.jsonl). Запустите сессию Codex или укажите "
                    "её папку журналов в CODEX_SESSIONS_DIR и перезапустите Session Monitor."
                )
            return logs_found
        return False

    async def refresh(self) -> None:
        async with self.refresh_lock:
            logs_found = await asyncio.to_thread(self.collect_sessions)
            self.pipeline = await asyncio.to_thread(
                fetch_pipeline, self.settings.github_repo, self.settings.github_status_mode,
            )
            self.last_checked = datetime.now(UTC)
            if logs_found and (not self.settings.github_repo or self.pipeline.groups):
                self.last_successful_check = self.last_checked

    async def poll(self) -> None:
        while True:
            await asyncio.sleep(self.settings.poll_interval)
            await self.refresh()

    async def poll_coordinator_schedule(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.coordinator_scheduler.tick)
                self.coordinator_scheduler_error = ""
            except (OSError, sqlite3.Error, RuntimeError) as error:
                self.coordinator_scheduler_error = redact(str(error))
            await asyncio.sleep(SCHEDULER_POLL_SECONDS)


def _duration(since: datetime | None, now: datetime) -> str:
    if since is None:
        return "—"
    minutes = max(0, int((now - since).total_seconds() // 60))
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{minutes}m"
    hours, remainder = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {remainder}m" if remainder else f"{hours}h"
    return f"{hours // 24}d {hours % 24}h"


def _local_time(value: datetime, seconds: bool = False) -> str:
    return value.astimezone().strftime("%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M")


def _project_name(cwd: str) -> str:
    return PureWindowsPath(cwd).name or cwd or "—"


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(web_app: FastAPI):
        monitor = Monitor(settings or Settings.from_env())
        web_app.state.monitor = monitor
        await asyncio.to_thread(monitor.database.initialize)
        await asyncio.to_thread(monitor.coordinator_scheduler.initialize)
        await monitor.refresh()
        monitor_task = asyncio.create_task(monitor.poll())
        scheduler_task = asyncio.create_task(monitor.poll_coordinator_schedule())
        try:
            yield
        finally:
            monitor.coordinator_scheduler.stop()
            monitor_task.cancel()
            scheduler_task.cancel()
            with suppress(asyncio.CancelledError):
                await monitor_task
            with suppress(asyncio.CancelledError):
                await scheduler_task

    web_app = FastAPI(title="Session Monitor", lifespan=lifespan)
    web_app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    TEMPLATES.env.filters.update(
        local_time=_local_time, duration=_duration, project_name=_project_name
    )

    def render(
        request: Request,
        filters: SessionFilters,
        page: str,
        notice: str = "",
        *,
        preserve_search: bool = False,
    ) -> HTMLResponse:
        monitor: Monitor = request.app.state.monitor
        sessions = monitor.database.list_sessions()
        counts = Counter(session.status for session in sessions)
        needle = filters.q.strip().casefold()
        project_paths = {session.cwd for session in sessions if session.cwd}
        if filters.project:
            project_paths.add(filters.project)
        project_names = {path: _project_name(path) for path in project_paths}
        name_counts = Counter(name.casefold() for name in project_names.values())
        projects = sorted(
            project_names.items(), key=lambda item: (item[1].casefold(), item[0])
        )
        waiting = sorted(
            (session for session in sessions if session.status == "waiting"),
            key=lambda session: session.waiting_since or session.last_activity,
        )
        return TEMPLATES.TemplateResponse(
            request=request,
            name=page,
            context={
                "sessions": [
                    session for session in sessions
                    if (filters.status == "all" or session.status == filters.status)
                    and (not filters.project or session.cwd == filters.project)
                    and needle in session.title.casefold()
                ],
                "waiting": waiting,
                "counts": counts,
                "filters": filters,
                "preserve_search": preserve_search,
                "filter_query": filters.query_string(),
                "filters_active": bool(needle or filters.project or filters.status != "all"),
                "projects": [
                    (path, name if name_counts[name.casefold()] == 1 else path)
                    for path, name in projects
                ],
                "labels": STATUS_LABELS,
                "pipeline_names": PIPELINE_NAMES,
                "pipeline": monitor.pipeline,
                "coordinator_schedule": monitor.coordinator_scheduler.state(),
                "coordinator_scheduler_error": monitor.coordinator_scheduler_error,
                "last_checked": monitor.last_checked,
                "last_successful_check": monitor.last_successful_check,
                "sessions_dir": redact(str(monitor.settings.sessions_dir)),
                "log_check": monitor.scan_error or monitor.log_check,
                "notice": notice,
                "now": datetime.now(UTC),
            },
            headers={"Cache-Control": "no-store"},
        )

    def action_response(
        request: Request, filters: SessionFilters, payload: dict, notice: str = ""
    ) -> Response:
        if request.headers.get("HX-Request") == "true":
            return render(request, filters, "dashboard.html", notice, preserve_search=True)
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse(url=f"/?{filters.query_string()}", status_code=303)
        return JSONResponse(payload)

    @web_app.get("/", response_class=HTMLResponse)
    def index(request: Request, filters: DashboardFilters):
        return render(request, filters, "index.html")

    @web_app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request, filters: DashboardFilters, preserve_search: bool = False):
        return render(request, filters, "dashboard.html", preserve_search=preserve_search)

    @web_app.post("/api/coordinator/schedule")
    async def update_coordinator_schedule(request: Request, filters: DashboardFilters):
        monitor: Monitor = request.app.state.monitor
        values = parse_qs((await request.body()).decode("utf-8"))
        interval = None
        if "interval_hours" in values:
            try:
                interval = int(values["interval_hours"][0])
            except ValueError:
                raise HTTPException(status_code=422, detail="Интервал должен быть целым числом часов.") from None
        paused = None
        if "paused" in values:
            value = values["paused"][0].lower()
            if value not in {"true", "false", "1", "0"}:
                raise HTTPException(status_code=422, detail="Некорректное значение паузы Scheduler.")
            paused = value in {"true", "1"}
        try:
            state = monitor.coordinator_scheduler.configure(interval_hours=interval, paused=paused)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        notice = "Настройки Scheduler сохранены."
        if state.paused:
            notice = "Планировщик Координатора на паузе; мониторинг сессий продолжается."
        return action_response(
            request, filters,
            {"interval_hours": state.interval_hours, "paused": state.paused}, notice,
        )

    @web_app.post("/api/sessions/{session_id}/dismiss")
    def dismiss_session(
        request: Request,
        session_id: str,
        filters: DashboardFilters,
        expected_mtime: int | None = None,
    ):
        monitor: Monitor = request.app.state.monitor
        result = monitor.database.dismiss(session_id, expected_mtime)
        if result != "done":
            notice = "Сессия обновилась. Проверьте текущий запрос."
            if request.headers.get("HX-Request") == "true":
                return render(request, filters, "dashboard.html", notice, preserve_search=True)
            if result == "missing":
                raise HTTPException(404, "Сессия не найдена")
            raise HTTPException(409, notice)
        return action_response(request, filters, {"session_id": session_id, "status": "done"})

    @web_app.post("/api/refresh")
    async def refresh_now(request: Request, filters: DashboardFilters):
        monitor: Monitor = request.app.state.monitor
        await monitor.refresh()
        if monitor.scan_error and request.headers.get("HX-Request") != "true":
            if "text/html" not in request.headers.get("accept", ""):
                raise HTTPException(503, monitor.scan_error)
        return action_response(request, filters, {"last_checked": monitor.last_checked.isoformat()})

    return web_app


app = create_app()
