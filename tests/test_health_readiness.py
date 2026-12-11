"""Live readiness failures must remain bounded and independent of sessions."""

import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment


configure_test_environment()


class HealthReadinessTests(unittest.TestCase):
    def test_api_only_modpacks_during_live_connection_failure(self):
        from models.runtime import RuntimeSettings
        from app import create_app

        application = create_app(RuntimeSettings.from_environment({"API_ONLY": "true"}))
        with (
            patch("models.database.connector.connect", side_effect=ConnectionError("offline")),
            patch("models.database.ErrorPrinter.message"),
            patch("models.database.flash") as flash,
        ):
            response = application.test_client().get("/api/modpack")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "Database unavailable"})
        self.assertNotIn("Set-Cookie", response.headers)
        flash.assert_not_called()

    def test_write_capability_becomes_available_only_after_schema_recovery(self):
        from models.runtime import RuntimeSettings
        from models.startup import DatabaseState
        from app import create_app

        with (
            patch("app.initialize_database", side_effect=(DatabaseState(False), DatabaseState(True))),
            patch("app.threading.Thread") as thread,
            patch("time.sleep"),
        ):
            app = create_app(RuntimeSettings.from_environment({"API_ONLY": "true", "WRITE_API": "true"}))
            client = app.test_client()
            self.assertFalse(client.get("/api/").json["capabilities"]["write_api"])
            self.assertEqual(client.get("/api/token").status_code, 503)
            thread.call_args.kwargs["target"]()
            self.assertTrue(client.get("/api/").json["capabilities"]["write_api"])
            self.assertEqual(client.get("/api/token").status_code, 401)

    def test_api_only_database_loss_returns_503_without_creating_a_session(self):
        from models.runtime import RuntimeSettings

        with patch("boto3.client"):
            from app import create_app
        application = create_app(RuntimeSettings.from_environment({"API_ONLY": "true"}))
        application.testing = True
        self.assertIsNone(application.secret_key)
        with (
            patch("models.database.DISABLE_is_setup", False),
            patch("models.database.connector.connect", side_effect=RuntimeError("offline")) as connect,
            patch("models.database.ErrorPrinter.message"),
            patch("models.database.flash") as flash,
        ):
            response = application.test_client().get("/health")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"status": "unavailable"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Set-Cookie", response.headers)
        flash.assert_not_called()
        for name in ("connection_timeout", "read_timeout", "write_timeout"):
            self.assertEqual(connect.call_args.kwargs[name], 2)

    def test_health_catches_unexpected_connection_acquisition_failures(self):
        from models.startup import database_available

        with patch("models.database.DISABLE_is_setup", False), patch(
            "models.startup.Database.get_connection", side_effect=RuntimeError("acquisition failed"),
        ) as connect:
            self.assertFalse(database_available())
        connect.assert_called_once_with(notify=False, timeout=2)

    def test_health_closes_resources_after_query_timeout(self):
        from models.startup import database_available

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.execute.side_effect = TimeoutError("query timed out")
        with patch("models.database.DISABLE_is_setup", False), patch(
            "models.startup.Database.get_connection", return_value=connection,
        ):
            self.assertFalse(database_available())
        cursor.close.assert_called_once()
        connection.close.assert_called_once()

    def test_regular_connections_bound_the_handshake_but_allow_long_repairs(self):
        from models.database import Database

        with patch("models.database.connector.connect") as connect:
            Database.get_connection()
        self.assertEqual(connect.call_args.kwargs["connection_timeout"], 5)
        for name in ("read_timeout", "write_timeout"):
            self.assertNotIn(name, connect.call_args.kwargs)
