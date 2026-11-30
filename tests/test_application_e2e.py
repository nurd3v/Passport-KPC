"""End-to-end acceptance checks using an isolated DB and the bundled workbook."""
import http.cookiejar
import json
import os
import re
import socket
import sqlite3
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

import test_env  # noqa: F401 - keep imports in this test process isolated too

ROOT = Path(__file__).resolve().parents[1]
ADMIN_LOGIN = "pilot-admin"
ADMIN_PASSWORD = "PilotAdminPassword2026!"
USER_LOGIN = "pilot-owner"
USER_PASSWORD = "PilotOwnerPassword2026!"
ACCESS_TEST_LOGIN = "pilot-owner-access"
EMPLOYEE_PASSWORD = "PilotStaffPassword2026!"


class HttpClient:
    def __init__(self, base_url):
        self.base_url = base_url
        cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))

    def request(self, path, form=None, json_body=None):
        headers = {}
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        else:
            data = None
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers)
        try:
            response = self.opener.open(request, timeout=60)
        except urllib.error.HTTPError as error:
            response = error
        return response.status, response.geturl(), response.headers, response.read()

    def login(self, login, password):
        return self.request("/login", {"login": login, "password": password})


class FullApplicationE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="compas-full-e2e-")
        cls.scratch_path = Path(cls.scratch.name)
        cls.db_path = cls.scratch_path / "pilot.sqlite"
        cls.report_path = cls.scratch_path / "import_report.json"
        cls.env = os.environ.copy()
        cls.env.update({
            "DATABASE_URL": f"sqlite:///{cls.db_path.as_posix()}",
            "SECRET_KEY": "e2e-only-session-secret",
            "ADMIN_LOGIN": ADMIN_LOGIN,
            "ADMIN_PASSWORD": ADMIN_PASSWORD,
            "ADMIN_NAME": "Pilot Admin",
            "COOKIE_HTTPS_ONLY": "0",
            "TEST_REPORT_PATH": str(cls.report_path),
        })
        cls._import_sample_workbook()

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.server_log = (cls.scratch_path / "uvicorn.log").open("w+b")
        cls.server = subprocess.Popen(
            [sys.executable, "tests/serve_e2e.py", str(cls.port)],
            cwd=ROOT, env=cls.env, stdout=cls.server_log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if cls.server.poll() is not None:
                cls.server_log.flush()
                cls.server_log.seek(0)
                server_error = cls.server_log.read().decode("utf-8", "replace")
                cls._stop_server()
                cls.scratch.cleanup()
                raise RuntimeError(server_error)
            try:
                with urllib.request.urlopen(cls.base_url + "/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except Exception:
                time.sleep(0.25)
        else:
            cls._stop_server()
            raise RuntimeError("Compas did not become healthy within 30 seconds")

    @classmethod
    def _import_sample_workbook(cls):
        import_script = r"""
import json, os
from pathlib import Path
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.db import Base, engine, upgrade_schema
from app import models
import app.importer as importer
importer.REPORT_PATH = Path(os.environ["TEST_REPORT_PATH"])
Base.metadata.create_all(engine)
upgrade_schema()
with Session(engine) as session:
    report = importer.Importer(session, Path("data/dataset.xlsx")).run()
    counts = {
        "animals": session.scalar(select(func.count()).select_from(models.Animal)),
        "inseminations": session.scalar(select(func.count()).select_from(models.Insemination)),
        "calvings": session.scalar(select(func.count()).select_from(models.Calving)),
        "milk_tests": session.scalar(select(func.count()).select_from(models.MilkTest)),
        "import_issues": session.scalar(select(func.count()).select_from(models.ImportIssue)),
    }
print(json.dumps({"counts": counts, "issues_total": report["issues_total"]}))
engine.dispose()
"""
        result = subprocess.run(
            [sys.executable, "-c", import_script], cwd=ROOT, env=cls.env,
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode:
            raise RuntimeError(f"Sample workbook import failed:\n{result.stdout}\n{result.stderr}")
        cls.import_result = json.loads(result.stdout.strip().splitlines()[-1])

    @classmethod
    def _stop_server(cls):
        server = getattr(cls, "server", None)
        if server and server.poll() is None:
            try:
                if hasattr(signal, "CTRL_BREAK_EVENT"):
                    server.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    server.terminate()
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        log = getattr(cls, "server_log", None)
        if log and not log.closed:
            log.close()

    @classmethod
    def tearDownClass(cls):
        cls._stop_server()
        cls.scratch.cleanup()

    def setUp(self):
        self.client = HttpClient(self.base_url)

    def test_import_health_and_counts(self):
        self.assertEqual(self.import_result["counts"]["animals"], 2575)
        self.assertEqual(self.import_result["counts"]["inseminations"], 6568)
        self.assertEqual(self.import_result["counts"]["calvings"], 2239)
        self.assertEqual(self.import_result["counts"]["milk_tests"], 19039)
        self.assertEqual(self.import_result["counts"]["import_issues"], 158)
        self.assertEqual(self.import_result["issues_total"], 158)
        status, _, _, body = self.client.request("/health")
        self.assertEqual(status, 200)
        self.assertIn(b'"database":"ok"', body)
        status, url, _, body = self.client.request("/")
        self.assertEqual(status, 200)
        self.assertTrue(url.endswith("/login"))
        self.assertNotIn(b"module-grid", body)

    def test_registration_animal_passport_and_owner_isolation(self):
        status, url, _, _ = self.client.request("/")
        self.assertEqual(status, 200)
        self.assertEqual(self.client.request("/animals")[1].split("?")[0], self.base_url + "/login")
        status, _, _, _ = self.client.request("/register", {
            "login": USER_LOGIN, "full_name": "Pilot Animal Owner",
            "password": USER_PASSWORD, "password_confirm": USER_PASSWORD,
        })
        self.assertEqual(status, 200)

        new_animal_page = self.client.request("/animals/new")[3].decode("utf-8")
        group_select = re.search(r'<select[^>]*id="group_id"[^>]*>(.*?)</select>', new_animal_page, re.S)
        self.assertIsNotNone(group_select)
        group_id = re.search(r'<option[^>]*value="(\d+)"', group_select.group(1)).group(1)
        status, url, _, _ = self.client.request("/animals/new", {
            "inzh": "KZT999999991", "inv_no": "99001", "name": "Pilot Cow",
            "sex": "F", "birth_date": "2020-01-01", "breed": "",
            "group_id": group_id, "origin_type": "own", "dam": "", "sire_id": "",
            "origin_country": "", "origin_country_no": "", "arrival_date": "", "note": "",
        })
        self.assertEqual(status, 200)
        animal_match = re.search(r"/animals/(\d+)", urllib.parse.urlparse(url).path)
        self.assertIsNotNone(animal_match)
        animal_id = int(animal_match.group(1))

        invalid_status, _, _, _ = self.client.request(
            f"/animals/{animal_id}/events/new?type=milk",
            {"date": "2999-01-01", "milk_kg": "-1"},
        )
        self.assertEqual(invalid_status, 422)
        valid_status, _, _, _ = self.client.request(
            f"/animals/{animal_id}/events/new?type=milk",
            {"date": "2024-04-01", "milk_kg": "18.5", "fat_pct": "4.1"},
        )
        self.assertEqual(valid_status, 200)
        passport = self.client.request(f"/animals/{animal_id}")[3]
        self.assertIn(b"KZT999999991", passport)
        records = self.client.request("/records/milk")[3]
        self.assertIn(b"Pilot Cow", records)

        with closing(sqlite3.connect(self.db_path)) as connection:
            imported_id, imported_inzh = connection.execute(
                "SELECT id, inzh FROM animals WHERE owner_id IS NULL AND inzh IS NOT NULL LIMIT 1"
            ).fetchone()
        self.assertEqual(self.client.request(f"/animals/{imported_id}")[0], 404)
        imported_search = urllib.parse.quote(imported_inzh)
        user_list = self.client.request(f"/animals?q={imported_search}")[3]
        self.assertNotIn(f'href="/animals/{imported_id}"'.encode(), user_list)
        duplicate_status, _, _, _ = self.client.request("/register", {
            "login": USER_LOGIN, "full_name": "Duplicate", "password": USER_PASSWORD,
            "password_confirm": USER_PASSWORD,
        })
        self.assertEqual(duplicate_status, 422)

    def test_staff_roles_admin_reports_and_access_boundaries(self):
        admin = HttpClient(self.base_url)
        self.assertEqual(admin.login(ADMIN_LOGIN, ADMIN_PASSWORD)[0], 200)
        home = admin.request("/")[3]
        self.assertIn('href="/problems"'.encode(), home)
        self.assertIn('href="/handover"'.encode(), home)
        self.assertEqual(admin.request("/team")[0], 200)
        self.assertEqual(admin.request("/issues")[0], 200)
        self.assertEqual(admin.request("/reports")[0], 200)
        export_status, _, headers, body = admin.request("/reports/export.xlsx")
        self.assertEqual(export_status, 200)
        self.assertIn("spreadsheet", headers.get("Content-Type", ""))
        self.assertTrue(body.startswith(b"PK"))

        for login, role in (("pilot-operator", "operator"), ("pilot-vet", "vet")):
            status, _, _, _ = admin.request("/team/create", {
                "login": login, "full_name": login, "role": role, "password": EMPLOYEE_PASSWORD,
            })
            self.assertEqual(status, 200)
        self.assertEqual(self.client.request("/register", {
            "login": ACCESS_TEST_LOGIN, "full_name": "Pilot Access Owner",
            "password": USER_PASSWORD, "password_confirm": USER_PASSWORD,
        })[0], 200)
        self.assertEqual(self.client.login(ACCESS_TEST_LOGIN, USER_PASSWORD)[0], 200)
        self.assertEqual(self.client.request("/team")[0], 403)
        self.assertEqual(self.client.request("/handover")[0], 403)

        problem_status, _, _, _ = self.client.request("/problems/new", {
            "title": "Проверка насоса в доильном зале", "category": "equipment",
            "priority": "high", "location": "Доильный зал, линия 2",
            "description": "Насос остановился во время проверки модуля.",
        })
        self.assertEqual(problem_status, 200)
        owner_problems = self.client.request("/problems")[3]
        self.assertIn("Проверка насоса".encode(), owner_problems)
        self.assertEqual(self.client.request("/problems/new", {
            "title": "Ошибка без категории", "category": "invalid", "priority": "normal",
            "location": "Цех", "description": "Проверка валидации",
        })[0], 422)

        operator = HttpClient(self.base_url)
        self.assertEqual(operator.login("pilot-operator", EMPLOYEE_PASSWORD)[0], 200)
        handover_status, handover_url, _, handover_body = operator.request("/handover/new", {
            "title": "Проверить насос после ночного запуска", "shift": "night",
            "priority": "high", "area": "Молочный блок, насосная",
            "details": "Насос шумел при запуске. Следующей смене проверить давление и сообщить механику.",
            "due_at": "",
        })
        self.assertEqual(handover_status, 200)
        handover_match = re.search(r"/handover/(\d+)", urllib.parse.urlparse(handover_url).path)
        self.assertIsNotNone(handover_match)
        handover_id = int(handover_match.group(1))
        self.assertIn("Проверить насос".encode(), handover_body)
        self.assertIn("Ожидает передачи".encode(), operator.request("/handover")[3])
        with closing(sqlite3.connect(self.db_path)) as connection:
            operator_id = connection.execute("SELECT id FROM users WHERE login='pilot-operator'").fetchone()[0]
        self.assertEqual(admin.request(f"/handover/{handover_id}/update", {
            "status": "accepted", "priority": "high", "assignee_id": str(operator_id),
            "note": "Принято в работу следующей сменой",
        })[0], 200)
        self.assertIn("pilot-operator".encode(), admin.request(f"/handover/{handover_id}")[3])
        self.assertEqual(operator.request(f"/handover/{handover_id}/update", {
            "status": "done", "priority": "high", "note": "Давление проверено, вызван механик",
        })[0], 200)
        handover_detail = admin.request(f"/handover/{handover_id}")[3]
        self.assertIn("Выполнено".encode(), handover_detail)
        self.assertIn("Давление проверено".encode(), handover_detail)
        staff_problems = operator.request("/problems")[3]
        self.assertIn("Проверка насоса".encode(), staff_problems)
        problem_match = re.search(rb'href="/problems/(\d+)"', staff_problems)
        self.assertIsNotNone(problem_match)
        problem_id = int(problem_match.group(1))
        self.assertEqual(operator.request(f"/problems/{problem_id}/update", {
            "status": "in_progress", "priority": "high", "note": "Проверяю оборудование",
        })[0], 200)
        updated_status, updated_url, _, updated_body = admin.request(f"/problems/{problem_id}/update", {
            "status": "resolved", "priority": "high", "assignee_id": str(operator_id),
            "note": "Устранено и проверено",
        })
        self.assertEqual(updated_status, 200)
        self.assertIn("Устранено и проверено".encode(), updated_body)
        detail = admin.request(f"/problems/{problem_id}")[3]
        self.assertIn("Решена".encode(), detail)
        self.assertIn("Проверяю оборудование".encode(), detail)
        self.assertIn("pilot-operator".encode(), detail)
        other_owner = HttpClient(self.base_url)
        self.assertEqual(other_owner.login(USER_LOGIN, USER_PASSWORD)[0], 200)
        self.assertEqual(other_owner.request(f"/problems/{problem_id}")[0], 404)
        self.assertEqual(operator.request("/animals/new")[0], 403)
        self.assertEqual(operator.request("/records/treatment")[0], 403)
        self.assertEqual(operator.request("/animals/1/events/new?type=treatment")[0], 403)
        self.assertEqual(operator.request("/animals/1/events/new?type=milk")[0], 200)

        vet = HttpClient(self.base_url)
        self.assertEqual(vet.login("pilot-vet", EMPLOYEE_PASSWORD)[0], 200)
        self.assertEqual(vet.request("/animals/1/events/new?type=treatment")[0], 200)
        self.assertEqual(vet.request("/animals/1/events/new?type=milk")[0], 403)
        status, _, _, _ = vet.request("/animals/1/events/new?type=treatment", {
            "date": "2026-11-30", "diagnosis": "E2E check", "drug": "Test preparation",
        })
        self.assertEqual(status, 200)
        treatment_list = vet.request("/records/treatment")[3]
        self.assertIn(b"E2E check", treatment_list, treatment_list[:400])

        status, _, headers, body = admin.request("/animals/1/qr.svg")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "image/svg+xml")
        self.assertIn(b"<svg", body[:300])
        with closing(sqlite3.connect(self.db_path)) as connection:
            token = connection.execute("SELECT share_token FROM animals WHERE id=1").fetchone()[0]
        self.assertEqual(admin.request(f"/shared/{token}")[0], 200)

        assistant_status, _, _, assistant_response = self.client.request(
            "/api/assistant", json_body={"message": "Сколько животных в стаде?"},
        )
        self.assertEqual(assistant_status, 200)
        self.assertIn(b"answer", assistant_response)


if __name__ == "__main__":
    unittest.main(verbosity=2)
