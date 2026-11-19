import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from models.runtime import RuntimeSettings
from tests.environment import TEST_ENVIRONMENT


class RuntimeSettingsTests(unittest.TestCase):
    def test_management_workers_inherit_one_fallback_session_key(self):
        path = Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
        with patch.dict(os.environ, {**TEST_ENVIRONMENT, "SECRET_KEY": ""}, clear=True), \
                patch("dotenv.load_dotenv"), patch("models.startup.prepare_database"), \
                patch("secrets.token_hex", return_value="shared-startup-key") as generate:
            config = runpy.run_path(str(path))
            config["on_starting"](None)
            config["on_starting"](None)
            self.assertEqual(os.environ["SECRET_KEY"], "shared-startup-key")
            generate.assert_called_once_with(32)

    def test_configured_session_key_is_preserved_and_api_only_needs_none(self):
        path = Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
        for mode, key in (({}, "configured-key"), ({"API_ONLY": "true"}, "")):
            with self.subTest(mode=mode), patch.dict(
                os.environ, {**TEST_ENVIRONMENT, **mode, "SECRET_KEY": key}, clear=True,
            ), patch("dotenv.load_dotenv"), patch("models.startup.prepare_database"), \
                    patch("secrets.token_hex") as generate:
                config = runpy.run_path(str(path))
                config["on_starting"](None)
                self.assertEqual(os.environ["SECRET_KEY"], key)
                generate.assert_not_called()

    def test_gunicorn_hook_prepares_database_for_the_selected_role(self):
        config_path = Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
        for mode, writable in (({}, True), ({"API_ONLY": "true"}, False),
                               ({"API_ONLY": "true", "WRITE_API": "true"}, True)):
            with self.subTest(mode=mode), patch.dict(
                os.environ, {**TEST_ENVIRONMENT, **mode}, clear=True,
            ), patch("models.startup.prepare_database") as prepare, patch(
                "models.common.migratetechnic", True,
            ), patch("dotenv.load_dotenv"):
                config = runpy.run_path(str(config_path))
                prepare.assert_not_called()
                config["on_starting"](None)
                prepare.assert_called_once_with(writable=writable, migrate_technic=True)

    def test_gunicorn_config_uses_mode_and_network_settings(self):
        config_path = Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
        with patch.dict(os.environ, {
            "API_ONLY": "true", "APP_HOST": "127.0.0.1", "APP_PORT": "8080",
            "PROXY_IP": "172.30.50.2",
        }, clear=True), patch("dotenv.load_dotenv"):
            config = runpy.run_path(str(config_path))
        self.assertEqual(config["workers"], 2)
        self.assertEqual(config["threads"], 4)
        self.assertEqual(config["worker_class"], "gthread")
        self.assertEqual(config["bind"], "127.0.0.1:8080")
        self.assertEqual(config["forwarded_allow_ips"], "172.30.50.2")

    def test_mode_defaults(self):
        cases = (
            ({}, (1, 8, True, True)),
            ({"API_ONLY": "true"}, (2, 4, False, True)),
            ({"MANAGEMENT_ONLY": "true"}, (1, 8, True, False)),
            ({"API_ONLY": "true", "WRITE_API": "true"}, (2, 4, False, True)),
        )
        for environ, expected in cases:
            with self.subTest(environ=environ):
                settings = RuntimeSettings.from_environment(environ)
                self.assertEqual(
                    (settings.workers, settings.threads,
                     settings.management_enabled, settings.read_api_enabled),
                    expected,
                )

    def test_blank_settings_keep_defaults(self):
        settings = RuntimeSettings.from_environment({
            "API_ONLY": "yes", "GUNICORN_WORKERS": "", "GUNICORN_THREADS": " ",
        })
        self.assertEqual((settings.workers, settings.threads), (2, 4))

    def test_worker_and_thread_overrides_are_independent(self):
        for mode in ({}, {"API_ONLY": "1"}, {"MANAGEMENT_ONLY": "t"}):
            defaults = RuntimeSettings.from_environment(mode)
            with self.subTest(mode=mode):
                workers = RuntimeSettings.from_environment({**mode, "GUNICORN_WORKERS": "3"})
                threads = RuntimeSettings.from_environment({**mode, "GUNICORN_THREADS": "6"})
                self.assertEqual((workers.workers, workers.threads), (3, defaults.threads))
                self.assertEqual((threads.workers, threads.threads), (defaults.workers, 6))

    def test_worker_counts_must_be_positive_integers(self):
        for name in ("GUNICORN_WORKERS", "GUNICORN_THREADS"):
            for value in ("0", "-1", "1.5", "many"):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, name):
                        RuntimeSettings.from_environment({name: value})

    def test_conflicting_modes_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "cannot both be enabled"):
            RuntimeSettings.from_environment({"API_ONLY": "true", "MANAGEMENT_ONLY": "yes"})

    def test_write_api_is_independent_and_preserves_legacy_alias(self):
        self.assertFalse(RuntimeSettings.from_environment({"API_ONLY": "true"}).write_api)
        self.assertTrue(RuntimeSettings.from_environment({
            "MANAGEMENT_ONLY": "true", "WRITE_API": "true",
        }).write_api)
        self.assertTrue(RuntimeSettings.from_environment({"WRITABLE_API": "true"}).write_api)
        self.assertFalse(RuntimeSettings.from_environment({
            "WRITE_API": "false", "WRITABLE_API": "true",
        }).write_api)
