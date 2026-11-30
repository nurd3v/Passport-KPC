import unittest
import atexit
from types import SimpleNamespace
from datetime import date

import test_env  # noqa: F401 - configures a disposable database before app imports
from app.normalize import norm_inzh, parse_date, parse_float, parse_int
from app.services import parse_event_values
from app.main import (_can_add_animals, _can_edit_event, _has_full_herd_access,
                      _visible_event_types, app, records_list)
from app.db import Base, upgrade_schema
from app.db import engine as test_engine
from app.models import Animal, MilkTest, User
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from starlette.requests import Request

atexit.register(test_engine.dispose)


class DataNormalizationTests(unittest.TestCase):
    def test_inzh_normalizes_case_and_spaces(self):
        self.assertEqual(norm_inzh(" kzt 143738613 "), "KZT143738613")

    def test_inzh_rejects_bad_checksum_shape(self):
        self.assertIsNone(norm_inzh("KZT123"))

    def test_dates_support_local_excel_formats(self):
        expected = date(2024, 3, 9)
        self.assertEqual(parse_date("09.03.2024"), expected)
        self.assertEqual(parse_date("2024-03-09"), expected)
        self.assertIsNone(parse_date("not a date"))

    def test_numbers_accept_decimal_comma_and_group_spaces(self):
        self.assertEqual(parse_float("1 234,5"), 1234.5)
        self.assertEqual(parse_int("12,4"), 12)
        self.assertIsNone(parse_float("unknown"))


class EventValidationTests(unittest.TestCase):
    def test_control_milk_accepts_valid_values(self):
        parsed, errors = parse_event_values(
            "milk", {"date": "2020-01-02", "milk_kg": "18,5", "fat_pct": "4.1"},
            groups=set(), bulls=set(),
        )
        self.assertEqual(errors, {})
        self.assertEqual(parsed["milk_kg"], 18.5)
        self.assertEqual(parsed["fat_pct"], 4.1)

    def test_event_validation_rejects_future_date_and_negative_values(self):
        _, errors = parse_event_values(
            "milk", {"date": "2999-01-01", "milk_kg": "-1"},
            groups=set(), bulls=set(),
        )
        self.assertIn("date", errors)
        self.assertIn("milk_kg", errors)


class RoleAccessTests(unittest.TestCase):
    @staticmethod
    def request_for(role):
        return SimpleNamespace(state=SimpleNamespace(user={"id": 1, "role": role}))

    def test_operator_can_read_and_edit_only_work_events(self):
        request = self.request_for("operator")
        self.assertEqual(_visible_event_types(request), {"milk", "movement"})
        self.assertTrue(_can_edit_event(request, "milk"))
        self.assertFalse(_can_edit_event(request, "treatment"))
        self.assertTrue(_has_full_herd_access(request))

    def test_manager_has_full_herd_access_and_can_add_animals(self):
        request = self.request_for("manager")
        self.assertTrue(_has_full_herd_access(request))
        self.assertTrue(_can_add_animals(request))
        self.assertTrue(_can_edit_event(request, "treatment"))

    def test_regular_user_is_restricted_to_owned_herd(self):
        request = self.request_for("user")
        self.assertFalse(_has_full_herd_access(request))
        self.assertTrue(_can_add_animals(request))


class SchemaMigrationTests(unittest.TestCase):
    def test_legacy_animal_table_is_upgraded_idempotently(self):
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE animals (id INTEGER PRIMARY KEY)"))
        upgrade_schema(engine)
        upgrade_schema(engine)
        columns = {column["name"] for column in inspect(engine).get_columns("animals")}
        self.assertTrue({"owner_id", "photo_path", "share_token"}.issubset(columns))
        with engine.connect() as connection:
            version = connection.execute(text("SELECT MAX(version) FROM schema_migrations")).scalar_one()
            problem_table = inspect(connection).has_table("facility_problems")
            activity_table = inspect(connection).has_table("facility_problem_activities")
            handover_table = inspect(connection).has_table("shift_handovers")
            handover_activity_table = inspect(connection).has_table("shift_handover_activities")
        self.assertEqual(version, 3)
        self.assertTrue(problem_table)
        self.assertTrue(activity_table)
        self.assertTrue(handover_table)
        self.assertTrue(handover_activity_table)
        engine.dispose()


class RecordsIsolationTests(unittest.TestCase):
    def test_regular_user_list_contains_only_owned_animals(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            user = User(login="owner1", full_name="Owner", role="user", password_hash="hash")
            other = User(login="owner2", full_name="Other", role="user", password_hash="hash")
            session.add_all([user, other])
            session.flush()
            own_animal = Animal(inzh="KZT000000001", sex="F", status="in_herd", owner_id=user.id)
            other_animal = Animal(inzh="KZT000000002", sex="F", status="in_herd", owner_id=other.id)
            session.add_all([own_animal, other_animal])
            session.flush()
            session.add_all([
                MilkTest(animal_id=own_animal.id, date=date(2024, 1, 1), milk_kg=20),
                MilkTest(animal_id=other_animal.id, date=date(2024, 1, 2), milk_kg=25),
            ])
            session.commit()
            scope = {
                "type": "http", "method": "GET", "path": "/records/milk",
                "headers": [], "query_string": b"", "server": ("test", 80),
                "client": ("test", 1234), "scheme": "http", "root_path": "",
                "app": app, "session": {"user_id": user.id, "role": "user"},
                "state": {"user": {"id": user.id, "role": "user"}},
            }
            response = records_list(Request(scope), "milk", 1, session)
            self.assertEqual(response.context["total"], 1)
            self.assertEqual([item["animal"].id for item in response.context["items"]], [own_animal.id])
        engine.dispose()

    def test_required_fields_are_reported(self):
        _, errors = parse_event_values("milk", {}, groups=set(), bulls=set())
        self.assertIn("date", errors)


if __name__ == "__main__":
    unittest.main()
