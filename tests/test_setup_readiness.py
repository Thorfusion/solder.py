"""Setup must not bypass a failed startup repair."""

import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment


configure_test_environment()


class SetupReadinessTests(unittest.TestCase):
    def test_first_user_permissions_do_not_depend_on_pre_repair_database_state(self):
        from models.user import User

        for setup in (True, False):
            with self.subTest(setup=setup):
                connection = Mock()
                cursor = connection.cursor.return_value
                cursor.fetchone.side_effect = (
                    [{"acquired": 1}, None, {"id": 7}] if setup else [{"id": 7}]
                )
                with (
                    patch("models.user.Database.get_connection", return_value=connection),
                    patch("models.user.Passhasher.hasher", return_value="hashed"),
                    patch("models.user.new_user", False),
                ):
                    User.new("admin", "admin@example.test", "password", "127.0.0.1", 1, setup=setup)
                permissions = [
                    call.args[0] for call in cursor.execute.call_args_list
                    if "INSERT INTO user_permissions" in call.args[0]
                ]
                self.assertEqual(len(permissions), 1)
                self.assertEqual("solder_full" in permissions[0], setup)
                connection.commit.assert_called_once()
                queries = [call.args[0] for call in cursor.execute.call_args_list]
                if setup:
                    self.assertIn("GET_LOCK", queries[0])
                    self.assertEqual(queries[1], "SELECT 1 FROM users LIMIT 1")
                else:
                    self.assertNotIn("GET_LOCK", " ".join(queries))

    def test_second_setup_cannot_create_an_administrator_after_waiting_for_lock(self):
        from models.user import SetupAlreadyComplete, User

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.side_effect = [{"acquired": 1}, {"1": 1}]
        with (
            patch("models.user.Database.get_connection", return_value=connection),
            patch("models.user.Passhasher.hasher") as hasher,
            patch("models.user.new_user", False),
        ):
            with self.assertRaises(SetupAlreadyComplete):
                User.new("late", "late@example.test", "password", "127.0.0.1", 1, setup=True)
        self.assertEqual(len(cursor.execute.call_args_list), 2)
        hasher.assert_not_called()
        connection.commit.assert_not_called()
        connection.rollback.assert_called_once()
        connection.close.assert_called_once()

    def test_setup_lock_failure_does_not_insert_an_account(self):
        from models.user import User

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {"acquired": 0}
        with (
            patch("models.user.Database.get_connection", return_value=connection),
            patch("models.user.new_user", False),
        ):
            with self.assertRaises(TimeoutError):
                User.new("late", "late@example.test", "password", "127.0.0.1", 1, setup=True)
        self.assertEqual(len(cursor.execute.call_args_list), 1)
        connection.commit.assert_not_called()
        connection.close.assert_called_once()

    def test_explicit_new_user_mode_retains_additional_administrator_creation(self):
        from models.user import User

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {"id": 7}
        with (
            patch("models.user.Database.get_connection", return_value=connection),
            patch("models.user.Passhasher.hasher", return_value="hashed"),
            patch("models.user.new_user", True),
        ):
            User.new("recovery", "recovery@example.test", "password", "127.0.0.1", 1, setup=True)
        queries = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertNotIn("GET_LOCK", " ".join(queries))
        self.assertTrue(any("solder_full" in query for query in queries))
        connection.commit.assert_called_once()

    def test_losing_setup_race_redirects_to_login(self):
        from flask import Flask
        from asetup import asetup
        from alogin import alogin
        from models.user import SetupAlreadyComplete

        app = Flask(__name__)
        app.config.update(TESTING=True, DATABASE_READY=True)
        app.register_blueprint(asetup)
        app.register_blueprint(alogin)
        with (
            patch("asetup.Database.is_setup", return_value=1),
            patch("asetup.User.any_user_exists", return_value=False),
            patch("asetup.User.new", side_effect=SetupAlreadyComplete),
        ):
            response = app.test_client().post("/setup", data={
                "setupemail": "late@example.test", "setuppassword": "password",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")

    def test_failed_startup_blocks_setup_reads_and_writes(self):
        from models.runtime import RuntimeSettings
        from models.startup import DatabaseState

        with patch("boto3.client"):
            from app import create_app

        with patch("app.initialize_database", return_value=DatabaseState(False)), patch("app.threading.Thread"):
            app = create_app(RuntimeSettings.from_environment({"MANAGEMENT_ONLY": "true"}))
        app.testing = True
        client = app.test_client()

        with (
            patch("asetup.Database.is_setup", return_value=1) as check,
            patch("asetup.User.any_user_exists", return_value=True) as exists,
            patch("asetup.User.new") as create,
        ):
            for method in ("GET", "POST"):
                with self.subTest(method=method):
                    response = client.open("/setup", method=method, data={
                        "setupemail": "new@example.test", "setuppassword": "test-password",
                    })
                    self.assertEqual(response.status_code, 503)
            check.assert_not_called()
            exists.assert_not_called()
            create.assert_not_called()
