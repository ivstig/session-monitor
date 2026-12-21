from datetime import UTC, datetime
from html import escape, unescape
from re import DOTALL, findall, search
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.main import Settings, create_app
from app.parser import Session

PROJECT = r"C:\Work\Data & ML"
OTHER_PROJECT = r"D:\Work\Data & ML"
FILTERS = {"q": "  ОТчЁт + ", "project": PROJECT, "status": "running"}
HX = {"HX-Request": "true"}


@pytest.fixture
def dashboard_client(tmp_path, monkeypatch):
    now = datetime.now(UTC)
    sessions = [
        Session(
            session_id=session_id,
            title=title,
            cwd=cwd,
            status=status,
            last_activity=now,
            what_happened="",
            input_text="Вопрос" if status == "waiting" else "",
            waiting_since=now if status == "waiting" else None,
            file_mtime_ns=1,
        )
        for session_id, title, cwd, status in (
            ("match", "Проверка отчёт + сводка", PROJECT, "running"),
            ("status", "Отчёт + загрузка", PROJECT, "waiting"),
            ("project", "Отчёт + расчёт", OTHER_PROJECT, "running"),
            ("title", "Подготовка витрины", PROJECT, "running"),
        )
    ]
    monkeypatch.setattr("app.main.scan_sessions", lambda *_: sessions)
    app = create_app(Settings(sessions_dir=tmp_path, db_path=tmp_path / "monitor.db"))
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("method, path", [("GET", "/"), ("GET", "/dashboard"), ("POST", "/api/refresh")])
def test_filters_intersect_and_stay_selected_on_refresh(dashboard_client, method, path):
    response = dashboard_client.request(method, path, params=FILTERS, headers=HX)

    assert response.status_code == 200
    assert response.text.count('<th scope="row">') == 1
    assert '<th scope="row">Проверка отчёт + сводка</th>' in response.text
    assert '<h3>Отчёт + загрузка</h3>' in response.text
    assert "<strong>3</strong>" in response.text
    assert "<strong>1</strong>" in response.text
    assert f'value="{FILTERS["q"]}"' in response.text
    assert f'value="{escape(PROJECT)}" selected' in response.text
    assert f'value="{escape(OTHER_PROJECT)}"' in response.text
    assert 'value="running" selected' in response.text


def test_coordinator_schedule_is_visible_in_monitor(dashboard_client):
    response = dashboard_client.get("/")

    assert "Расписание Координатора" in response.text
    assert 'name="interval_hours"' in response.text
    assert 'name="paused"' in response.text
    assert "Последний запуск" in response.text
    assert "Следующий запуск" in response.text
    assert "Причина пропуска" in response.text


def test_coordinator_schedule_settings_persist_without_pausing_monitor(dashboard_client):
    saved = dashboard_client.post(
        "/api/coordinator/schedule", data={"interval_hours": "24"}, headers=HX,
    )
    schedule = dashboard_client.app.state.monitor.coordinator_scheduler.state()
    assert saved.status_code == 200
    assert schedule.interval_hours == 24
    assert schedule.paused is False

    paused = dashboard_client.post(
        "/api/coordinator/schedule", data={"paused": "true"}, headers=HX,
    )
    schedule = dashboard_client.app.state.monitor.coordinator_scheduler.state()
    assert paused.status_code == 200
    assert schedule.paused is True
    assert dashboard_client.app.state.monitor.database.list_sessions()
    assert "monitoring" in paused.text.lower() or "мониторинг" in paused.text.lower()


def test_empty_result_can_reset_all_filters(dashboard_client):
    absent_project = r"C:\Archived\Старый проект"
    response = dashboard_client.get("/dashboard", params={**FILTERS, "project": absent_project})

    assert 'scope="row"' not in response.text
    assert "По выбранным фильтрам сессии не найдены" in response.text
    assert 'href="/" hx-get="/dashboard"' in response.text
    assert "Сбросить фильтры" in response.text
    assert f'value="{absent_project}" selected' in response.text
    assert dashboard_client.get("/dashboard").text.count('<th scope="row">') == 4


def test_refresh_requests_use_applied_filters_and_preserve_the_search_input(dashboard_client):
    index = dashboard_client.get("/").text
    poll = search(r'<div id="dashboard" hx-get="([^"]+)"[^>]*>', index)
    assert poll
    assert 'hx-include="#applied-session-filters"' in poll[0]

    applied = dashboard_client.get("/dashboard", params=FILTERS, headers=HX).text
    applied_fields = search(r'<div id="applied-session-filters" hidden>(.*?)</div>', applied, DOTALL)
    assert applied_fields
    poll_filters = {
        name: unescape(value)
        for name, value in findall(r'<input type="hidden" name="([^"]*)" value="([^"]*)">', applied_fields[1])
    }
    assert poll_filters == FILTERS

    refresh = search(r'hx-post="(/api/refresh[^"]*)"', applied)
    assert refresh
    manual = dashboard_client.post(unescape(refresh[1]), headers=HX)
    automatic = dashboard_client.get(f"{poll[1]}&{urlencode(poll_filters)}", headers=HX)
    for response in (manual, automatic):
        assert response.status_code == 200
        assert response.text.count('<th scope="row">') == 1
        assert f'id="session-search" name="q" type="search" value="{FILTERS["q"]}" hx-preserve' in response.text

    assert "hx-preserve" not in applied
    assert "hx-preserve" not in dashboard_client.get("/dashboard", headers=HX).text


def test_browser_actions_preserve_encoded_filters(dashboard_client):
    response = dashboard_client.post(
        "/api/refresh", params=FILTERS, headers={"Accept": "text/html"}, follow_redirects=False
    )

    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert parse_qs(location.query) == {key: [value] for key, value in FILTERS.items()}

    dismissed = dashboard_client.post(
        "/api/sessions/status/dismiss", params={**FILTERS, "expected_mtime": 1}, headers=HX
    )
    assert dismissed.status_code == 200
    assert '<h3>Отчёт + загрузка</h3>' not in dismissed.text
    assert '<th scope="row">Проверка отчёт + сводка</th>' in dismissed.text
    assert f'value="{escape(PROJECT)}" selected' in dismissed.text
