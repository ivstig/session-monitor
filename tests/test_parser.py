import json
import os
import re
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from app.database import Database
from app.main import Settings, create_app
from app.parser import scan_sessions

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
SESSION_ID = "01a28b37-0000-7000-8000-000000000001"
PROJECT = "C:/Code/session-monitor"
AGENTS_BLOCK = f"""# AGENTS.md instructions for {PROJECT}

<INSTRUCTIONS>
Пиши на русском.
</INSTRUCTIONS>"""
ENVIRONMENT_CONTEXT = f"<environment_context>\n  <cwd>{PROJECT}</cwd>\n</environment_context>"


def event(record_type, timestamp, **payload):
    return {"type": record_type, "timestamp": timestamp.isoformat(), "payload": payload}


def message(role, text, timestamp, **payload):
    content_type = "input_text" if role == "user" else "output_text"
    return event(
        "response_item",
        timestamp,
        type="message",
        role=role,
        content=[{"type": content_type, "text": text}],
        **payload,
    )


class SessionTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[1]
        temp = TemporaryDirectory(dir=workspace)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "2026" / "12" / "19" / "rollout-test.jsonl"
        self.file.parent.mkdir(parents=True)

    def write_log(
        self, modified_at, *events, partial="", first_request="Проверь задачу", title=""
    ):
        start = modified_at - timedelta(seconds=2)
        records = [
            event("session_meta", start, id=SESSION_ID, cwd=PROJECT, title=title),
            event("event_msg", start, type="task_started"),
            message("user", first_request, start),
            *events,
        ]
        data = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        self.file.write_text(data + partial, encoding="utf-8")
        mtime_ns = int(modified_at.timestamp()) * 1_000_000_000
        os.utime(self.file, ns=(mtime_ns, mtime_ns))

    def test_title_from_request_after_agents_block_in_same_message(self):
        self.write_log(NOW, first_request=f"{AGENTS_BLOCK}\n\nПроверь задачу")
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.title, "Проверь задачу")

    def test_title_from_next_user_request_after_agents_block(self):
        self.write_log(
            NOW,
            event("event_msg", NOW, type="user_message", message="Проверь задачу"),
            message("user", "Проверь ещё одну задачу", NOW),
            first_request=AGENTS_BLOCK,
        )
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.title, "Проверь задачу")

    def test_fallback_title_for_instructions_without_request(self):
        self.write_log(NOW, first_request=f"{AGENTS_BLOCK}\n\n{ENVIRONMENT_CONTEXT}")
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.title, "Сессия без названия")

    def test_explicit_title_takes_priority_over_request(self):
        self.write_log(
            NOW, first_request=f"{AGENTS_BLOCK}\n\nПроверь задачу", title="Заголовок из журнала"
        )
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.title, "Заголовок из журнала")

    def test_refresh_replaces_cached_title_in_card_and_table(self):
        now = datetime.now(UTC)
        self.write_log(
            now,
            event("event_msg", now, type="user_input_request", question="Какую задачу проверить?"),
            first_request=f"{AGENTS_BLOCK}\n\n{ENVIRONMENT_CONTEXT}\n\nПроверь задачу",
        )
        app = create_app(Settings(sessions_dir=self.root, db_path=self.root / "monitor.db"))
        with TestClient(app) as client:
            database = app.state.monitor.database
            (session,) = database.list_sessions()
            old_title = AGENTS_BLOCK.splitlines()[0]
            database.replace_sessions([replace(session, title=old_title)])
            before = client.get("/dashboard")
            self.assertIn(f"<h3>{old_title}</h3>", before.text)
            self.assertIn(f'<th scope="row">{old_title}</th>', before.text)

            response = client.post("/api/refresh", headers={"HX-Request": "true"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("<h3>Проверь задачу</h3>", response.text)
            self.assertIn('<th scope="row">Проверь задачу</th>', response.text)

    def test_waiting_cards_show_oldest_first_with_full_request_in_details(self):
        now = datetime.now(UTC)
        request = "Выберите вариант.\n" + "x" * 700 + "\nПоследняя строка <вариант>"
        full_request = f"Требуется ответ. {request}"
        self.write_log(
            now, event("event_msg", now - timedelta(minutes=10), type="user_input_request", question=request)
        )
        app = create_app(Settings(sessions_dir=self.root, db_path=self.root / "monitor.db"))
        with TestClient(app) as client:
            database = app.state.monitor.database
            (session,) = database.list_sessions()
            self.assertEqual(session.input_text, full_request)
            # Время последней активности не должно определять порядок карточек.
            oldest = replace(session, last_activity=now - timedelta(seconds=45))
            middle = replace(
                session,
                session_id="middle-session",
                cwd="C:/Code/middle-project",
                last_activity=now - timedelta(seconds=20),
                waiting_since=now - timedelta(minutes=5),
            )
            newest = replace(
                session,
                session_id="newer-session",
                cwd="C:/Code/newer-project",
                last_activity=now - timedelta(minutes=1),
                waiting_since=now - timedelta(minutes=1),
                what_happened="Продолжить?",
                input_text="Продолжить?",
            )
            database.replace_sessions([newest, oldest, middle])

            for url in ("/", "/dashboard"):
                with self.subTest(url=url):
                    response = client.get(url, params={"status": "running"})
                    self.assertEqual(response.status_code, 200)
                    _, first_card, second_card, third_card = response.text.split(
                        '<article class="waiting-card">'
                    )
                    visible, details = first_card.split("<details ", maxsplit=1)
                    self.assertIn(">session-monitor</span>", visible)
                    self.assertIn("Waiting on you", visible)
                    self.assertIn(">10m</time>", visible)
                    self.assertIn('<p class="waiting-reason">Требуется ответ</p>', visible)
                    self.assertIn(
                        f"/dismiss?status=running&amp;expected_mtime={session.file_mtime_ns}",
                        visible,
                    )
                    self.assertIn('type="submit"', visible)
                    self.assertIn("Не требует ответа", visible)
                    self.assertNotIn("Выберите вариант", visible)
                    self.assertNotIn("Последняя строка", visible)
                    self.assertNotIn(" open", details.partition(">")[0])
                    self.assertIn("<summary ", details)
                    self.assertIn(f"<p>{escape(request)}</p>", details)
                    self.assertIn(">middle-project</span>", second_card)
                    self.assertIn(">5m</time>", second_card)
                    self.assertIn(">newer-project</span>", third_card)
                    self.assertIn(">1m</time>", third_card)
                    self.assertNotIn("<details ", third_card.partition("</article>")[0])

            response = client.post(
                f"/api/sessions/{SESSION_ID}/dismiss",
                params={"status": "running", "expected_mtime": session.file_mtime_ns},
                headers={"HX-Request": "true"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(f'id="dismiss-{SESSION_ID}"', response.text)
            self.assertIn('id="dismiss-newer-session"', response.text)

    def test_dashboard_refresh_keeps_the_id_and_waiting_order_for_the_same_request(self):
        now = datetime.now(UTC).replace(microsecond=0)
        first_wait = now - timedelta(minutes=8)
        second_wait = now - timedelta(minutes=4)
        question = "Выберите вариант. " + "x" * 700
        # У записи без timestamp время ожидания меняется вместе с mtime.
        request = {
            "type": "event_msg",
            "payload": {"type": "user_input_request", "question": question},
        }
        self.write_log(first_wait, request)
        other_file = self.file.with_name("rollout-other.jsonl")
        other_file.write_text(
            "".join(json.dumps(record) + "\n" for record in (
                event("session_meta", second_wait, id="other-session", cwd=PROJECT),
                event("event_msg", second_wait, type="user_input_request", question="Дальше?"),
            )),
            encoding="utf-8",
        )
        app = create_app(Settings(sessions_dir=self.root, db_path=self.root / "monitor.db"))

        def append_and_refresh(record, modified_at):
            with self.file.open("a", encoding="utf-8") as log:
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
            mtime = int(modified_at.timestamp()) * 1_000_000_000
            os.utime(self.file, ns=(mtime, mtime))
            refreshed = client.post("/api/refresh", headers={"HX-Request": "true"})
            self.assertEqual(refreshed.status_code, 200)
            self.assertIn(f"expected_mtime={mtime}", refreshed.text)
            return refreshed.text

        with TestClient(app) as client:
            first_card = f'id="dismiss-{SESSION_ID}"'
            other_card = 'id="dismiss-other-session"'
            database = app.state.monitor.database
            before = client.get("/").text
            self.assertLess(before.index(first_card), before.index(other_card))
            details = re.search(r'<details id="[^"]+" class="waiting-request">', before)
            self.assertIsNotNone(details)
            disclosure = details.group()

            next_check = now + timedelta(seconds=1)
            update = event("event_msg", next_check, type="task_complete", last_agent_message="Жду")
            after = append_and_refresh(update, next_check)
            self.assertIn(disclosure, after)
            self.assertIn(f'id="waiting-summary-{SESSION_ID}"', after)
            self.assertLess(after.index(first_card), after.index(other_card))
            waiting = {session.session_id: session.waiting_since for session in database.list_sessions()}
            self.assertEqual(waiting[SESSION_ID], first_wait)

            # Новый запрос с тем же текстом должен начинаться свёрнутым.
            replaced = append_and_refresh(request, next_check + timedelta(seconds=1))
            self.assertNotIn(disclosure, replaced)
            self.assertRegex(replaced, r'<details id="[^"]+" class="waiting-request">')
            self.assertLess(replaced.index(other_card), replaced.index(first_card))

    def test_final_answer_with_question_is_done(self):
        at = NOW - timedelta(seconds=61)
        self.write_log(
            at,
            message("assistant", "Подтверждаешь?", at, phase="final_answer"),
        )
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "done")
        self.assertEqual(session.title, "Проверь задачу")
        self.assertEqual(session.cwd, PROJECT)
        self.assertEqual(session.what_happened, "Подтверждаешь?")
        self.assertEqual(session.input_text, "")
        self.assertIsNone(session.waiting_since)

    def test_async_input_waits_after_dispatch_until_user_message(self):
        at = NOW - timedelta(seconds=5)
        request = (
            event(
                "response_item",
                at,
                type="function_call",
                name="request_user_input_async",
                call_id="request",
                arguments=json.dumps({"questions": [{"title": "Укажите проект"}]}),
            ),
            event("response_item", at, type="function_call_output", call_id="request"),
        )
        self.write_log(at, *request)
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "waiting")
        self.assertEqual(session.input_text, "Требуется ответ. Укажите проект")
        self.assertEqual(session.waiting_since, at)

        complete = event("event_msg", at, type="task_complete", last_agent_message="Жду выбора")
        self.write_log(at, *request, complete)
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "waiting")
        self.assertEqual(session.input_text, "Требуется ответ. Укажите проект")

        self.write_log(NOW, *request, complete, message("user", "Session Monitor", NOW))
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "running")
        self.assertEqual(session.input_text, "")
        self.assertIsNone(session.waiting_since)

    def test_sync_input_clears_on_matching_tool_output(self):
        request = event(
            "response_item",
            NOW,
            type="function_call",
            name="request_user_input",
            call_id="request",
            arguments=json.dumps({"questions": [{"question": "Укажите проект"}]}),
        )
        unrelated = event("response_item", NOW, type="function_call_output", call_id="other")
        self.write_log(NOW, request, unrelated)
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "waiting")
        self.assertEqual(session.input_text, "Требуется ответ. Укажите проект")

        response = event("response_item", NOW, type="function_call_output", call_id="request")
        self.write_log(NOW, request, unrelated, response)
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "running")
        self.assertEqual(session.input_text, "")
        self.assertEqual(session.what_happened, "Получен ответ на запрос Codex")

    def test_approval_reason_disappears_from_dashboard_after_response(self):
        now = datetime.now(UTC)
        approval = event(
            "event_msg", now, type="exec_approval_request", call_id="approval", reason="Запись отчёта"
        )
        self.write_log(now, approval)
        app = create_app(Settings(sessions_dir=self.root, db_path=self.root / "monitor.db"))
        with TestClient(app) as client:
            before = client.get("/dashboard")
            self.assertIn('class="waiting-card"', before.text)
            self.assertIn("Требуется разрешение. Запись отчёта", before.text)

            response = event("event_msg", now, type="approval_response", call_id="approval")
            self.write_log(now, approval, response)
            after = client.post("/api/refresh", headers={"HX-Request": "true"})
            self.assertEqual(after.status_code, 200)
            self.assertIn('class="badge running"', after.text)
            self.assertNotIn('class="waiting-card"', after.text)
            self.assertNotIn("Запись отчёта", after.text)

    def test_interruption_clears_pending_input(self):
        request = event("event_msg", NOW, type="user_input_request", question="Продолжить?")
        self.write_log(NOW, request)
        (waiting,) = scan_sessions(self.root, NOW)
        self.assertEqual(waiting.status, "waiting")

        abort = event("event_msg", NOW, type="turn_aborted", reason="interrupted")
        self.write_log(NOW, request, abort)
        (interrupted,) = scan_sessions(self.root, NOW)
        self.assertEqual(interrupted.status, "idle")
        self.assertEqual(interrupted.what_happened, "Выполнение прервано")
        self.assertEqual(interrupted.input_text, "")
        self.assertIsNone(interrupted.waiting_since)

    def test_done_with_item_completed_final_message(self):
        at = NOW - timedelta(seconds=70)
        self.write_log(
            at,
            event(
                "event_msg", at, type="item_completed",
                item={
                    "type": "AgentMessage",
                    "phase": "final_answer",
                    "content": [{"type": "Text", "text": "Продолжить?"}],
                },
            ),
            event("event_msg", at, type="task_complete"),
        )
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "done")
        self.assertEqual(session.what_happened, "Продолжить?")

    def test_running_with_fresh_tool_call_and_lagging_mtime(self):
        disk_mtime = NOW - timedelta(minutes=3)
        call_at = NOW - timedelta(seconds=30)
        self.write_log(
            disk_mtime,
            event("response_item", call_at, type="custom_tool_call", name="exec"),
        )
        (session,) = scan_sessions(self.root, NOW)
        (near_timeout,) = scan_sessions(self.root, call_at + timedelta(seconds=119))
        (at_timeout,) = scan_sessions(self.root, call_at + timedelta(seconds=120))
        self.assertEqual(session.status, "running")
        self.assertEqual(session.last_activity, call_at)
        self.assertEqual(near_timeout.status, "running")
        self.assertEqual(at_timeout.status, "idle")

    def test_done_after_completion_without_question(self):
        at = NOW - timedelta(seconds=2)
        self.write_log(
            at,
            message("assistant", "Проверка завершена.", at, phase="final_answer"),
            event("event_msg", at, type="task_complete", last_agent_message="Проверка завершена."),
        )
        (session,) = scan_sessions(self.root, NOW)
        (before_idle,) = scan_sessions(self.root, at + timedelta(hours=6, seconds=-1))
        (at_idle,) = scan_sessions(self.root, at + timedelta(hours=6))
        self.assertEqual(session.status, "done")
        self.assertEqual(session.what_happened, "Проверка завершена.")
        self.assertEqual(before_idle.status, "done")
        self.assertEqual(at_idle.status, "idle")

    def test_refresh_reads_completion_once_jsonl_line_is_finished(self):
        now = datetime.now(UTC)
        completion = event("event_msg", now, type="task_complete", last_agent_message="Готово.")
        line = json.dumps(completion, ensure_ascii=False)
        prefix, suffix = line[:-1], line[-1:]
        self.write_log(now, partial=prefix)
        app = create_app(Settings(sessions_dir=self.root, db_path=self.root / "monitor.db"))
        with TestClient(app) as client:
            before = client.get("/dashboard")
            self.assertIn('class="badge running"', before.text)

            with self.file.open("a", encoding="utf-8") as log:
                log.write(suffix + "\n")
            after = client.post("/api/refresh", headers={"HX-Request": "true"})
            self.assertEqual(after.status_code, 200)
            self.assertIn('class="badge done"', after.text)
            self.assertIn("Готово.", after.text)

    def test_idle_after_six_hours_and_outside_scan_window(self):
        at = NOW - timedelta(hours=6, seconds=1)
        self.write_log(at, event("event_msg", at, type="user_input_request", question="Подтверждаешь?"))
        (session,) = scan_sessions(self.root, NOW)
        self.assertEqual(session.status, "idle")

        at = NOW - timedelta(hours=48, seconds=1)
        self.write_log(at)
        self.assertEqual(scan_sessions(self.root, NOW), [])

    def test_override_persists_until_mtime_increases(self):
        at = NOW - timedelta(minutes=3)
        self.write_log(at, event("event_msg", at, type="user_input_request", question="Подтверждаешь?"))
        (session,) = scan_sessions(self.root, NOW)

        path = self.root / "monitor.db"
        database = Database(path)
        database.initialize()
        with database.connect() as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        database.replace_sessions([session])
        self.assertEqual(database.dismiss(SESSION_ID, session.file_mtime_ns), "done")

        database = Database(path)
        database.replace_sessions([session])
        self.assertEqual(database.list_sessions()[0].status, "done")
        self.assertEqual(database.list_sessions()[0].input_text, "")

        older = at - timedelta(seconds=1)
        self.write_log(
            older, event("event_msg", older, type="user_input_request", question="Подтверждаешь?")
        )
        database.replace_sessions(scan_sessions(self.root, NOW))
        self.assertEqual(database.list_sessions()[0].status, "done")

        later = at + timedelta(seconds=1)
        self.write_log(later, event("event_msg", later, type="user_input_request", question="Продолжить?"))
        database.replace_sessions(scan_sessions(self.root, NOW))
        self.assertEqual(database.list_sessions()[0].status, "waiting")
        self.assertEqual(database.dismiss(SESSION_ID, session.file_mtime_ns), "changed")
        with database.connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0]
            self.assertEqual(count, 0)
