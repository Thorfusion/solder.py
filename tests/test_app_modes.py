"""Exercise mode-specific imports in fresh interpreters, with no live database."""

import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ApplicationModeTests(unittest.TestCase):
    def run_isolated(self, script, *arguments):
        result = subprocess.run(
            [sys.executable, "-c", script, *arguments],
            cwd=ROOT, text=True, capture_output=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_modes_only_import_and_register_enabled_route_modules(self):
        script = '''
import json, os, sys
from unittest.mock import patch
from tests.environment import configure_test_environment
configure_test_environment()
os.environ.update(json.loads(sys.argv[1]))
with patch("boto3.client"), patch("models.database.Database.get_connection", side_effect=AssertionError("unexpected database access")):
    from app import app
    app.testing = True
    client = app.test_client()
    print(json.dumps({
        "modules": [name for name in ("api", "distribution_api", "api_write", "asite", "asetup", "alogin") if name in sys.modules],
        "blueprints": sorted(app.blueprints),
        "health": client.get("/health").status_code,
        "login": client.get("/login").status_code,
        "api": client.get("/api/").status_code,
    }))
'''
        management = {"asite", "asetup", "alogin"}
        public = {"api", "distribution_api"}
        cases = (
            ({}, management | public),
            ({"API_ONLY": "true"}, public),
            ({"MANAGEMENT_ONLY": "true"}, management),
            ({"API_ONLY": "true", "WRITE_API": "true"}, public | {"api_write"}),
            ({"MANAGEMENT_ONLY": "true", "WRITE_API": "true"}, management | {"api_write"}),
        )
        for environ, expected in cases:
            with self.subTest(environ=environ):
                result = self.run_isolated(script, json.dumps(environ))
                self.assertEqual(set(result["modules"]), expected)
                expected_blueprints = (expected - {"api_write"}) | (
                    {"write_api"} if "api_write" in expected else set()
                )
                self.assertEqual(set(result["blueprints"]), expected_blueprints)
                self.assertEqual(result["health"], 200)
                self.assertEqual(result["login"], 200 if "alogin" in expected else 404)
                self.assertEqual(result["api"], 200 if "api" in expected else 404)

    def test_shared_and_route_module_imports_do_not_initialize_database_or_sessions(self):
        result = self.run_isolated('''
import json
from unittest.mock import patch
from tests.environment import configure_test_environment
configure_test_environment()
with patch("models.database.Database.get_connection", side_effect=AssertionError("import accessed database")), patch("models.database.Database.is_setup", side_effect=AssertionError("import checked database")), patch("models.session.Session.start_session_loop", side_effect=AssertionError("import started cleanup thread")), patch("boto3.client"):
    import models.common, asite, asetup, api, api_write, distribution_api
print(json.dumps({"ok": True}))
''')
        self.assertTrue(result["ok"])
