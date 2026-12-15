"""Administrator setup rejects empty credentials and never echoes passwords."""

from pathlib import Path
import unittest
from unittest.mock import patch

from flask import Flask

from tests.environment import configure_test_environment


configure_test_environment()


class SetupValidationTests(unittest.TestCase):
    def setUp(self):
        from asetup import asetup
        from alogin import alogin

        self.app = Flask(__name__, template_folder=str(
            Path(__file__).resolve().parents[1] / "templates",
        ))
        self.app.config.update(
            TESTING=True, DATABASE_READY=True, SECRET_KEY="setup-validation-test",
        )
        self.app.register_blueprint(asetup)
        self.app.register_blueprint(alogin)
        self.client = self.app.test_client()

    def test_empty_missing_and_whitespace_credentials_do_not_create_user(self):
        cases = (
            {},
            {"setupemail": "admin@example.test"},
            {"setuppassword": "do-not-echo-this-password"},
            {"setupemail": "", "setuppassword": "do-not-echo-this-password"},
            {"setupemail": " \t ", "setuppassword": "do-not-echo-this-password"},
            {"setupemail": "admin@example.test", "setuppassword": ""},
            {"setupemail": "admin@example.test", "setuppassword": " \t "},
        )
        with (
            patch("asetup.Database.is_setup", return_value=1),
            patch("asetup.User.any_user_exists", return_value=False),
            patch("asetup.User.new") as create,
            patch("asetup.new_user", False),
        ):
            for data in cases:
                with self.subTest(data=data):
                    response = self.client.post("/setup", data=data)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(b"Enter an email address and password", response.data)
                    self.assertNotIn(b"do-not-echo-this-password", response.data)
            create.assert_not_called()

    def test_valid_setup_trims_email_but_preserves_password_exactly(self):
        with (
            patch("asetup.Database.is_setup", return_value=1),
            patch("asetup.User.any_user_exists", return_value=False),
            patch("asetup.User.new") as create,
            patch("asetup.new_user", False),
        ):
            response = self.client.post("/setup", data={
                "setupemail": " admin@example.test ", "setuppassword": " password with spaces ",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        create.assert_called_once_with(
            "admin@example.test", "admin@example.test", " password with spaces ",
            "127.0.0.1", "1", True,
        )

    def test_completed_setup_redirects_before_validating_credentials(self):
        with (
            patch("asetup.Database.is_setup", return_value=1),
            patch("asetup.User.any_user_exists", return_value=True),
            patch("asetup.User.new") as create,
            patch("asetup.new_user", False),
        ):
            response = self.client.post("/setup", data={})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        create.assert_not_called()

    def test_database_error_does_not_echo_submitted_password(self):
        with patch("asetup.Database.is_setup", return_value=2), patch("asetup.User.new") as create:
            response = self.client.post("/setup", data={
                "setupemail": "admin@example.test", "setuppassword": "never-return-this-password",
            })
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"never-return-this-password", response.data)
        create.assert_not_called()

    def test_setup_timeout_is_logged_but_never_returned_to_the_browser(self):
        with (
            patch("asetup.Database.is_setup", return_value=1),
            patch("asetup.User.any_user_exists", return_value=False),
            patch("asetup.User.new", side_effect=TimeoutError("private database host")),
            self.assertLogs(self.app.logger, level="ERROR") as logs,
        ):
            response = self.client.post("/setup", data={
                "setupemail": "admin@example.test", "setuppassword": "password",
            })
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"private database host", response.data)
        self.assertIn("private database host", logs.output[0])
