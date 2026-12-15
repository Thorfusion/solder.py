import unittest
from unittest.mock import MagicMock, patch

from tests.environment import configure_test_environment

configure_test_environment()

from models.dashboard import Dashboard  # noqa: E402


class DashboardUpdateTests(unittest.TestCase):
    def test_count_only_builds_with_a_newer_compatible_stored_release(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.side_effect = [{"modpacks_manage": 1}, {}, None, {}, {}]
        cursor.fetchall.return_value = []
        cursor.__iter__.return_value = [
            dict(build_id=build, minecraft="1.7.10", current_mc="1.7.10", candidate_mc="1.7.10",
                 installed_version=current, candidate_version=candidate)
            for build, current, candidate in (
                (1, "1.7.10-1.10", "1.7.10-1.9"),
                (2, "2.0", "2.0"),
                (9, "1.7.10-1.9", "1.7.10-1.10"),
                (9, "1.7.10-1.9", "1.7.10-1.11"),
                (5, "1.0", "2.0"),
            )
        ]

        with patch("models.dashboard.Database.get_connection", return_value=connection):
            data = Dashboard.load(14)

        self.assertEqual(data["attention"], [{
            "title": "Stored updates available",
            "detail": "2 build(s) contain older compatible mod versions",
            "target": "build",
            "target_id": 5,
        }])
        query, params = next(
            call.args for call in cursor.execute.call_args_list
            if "SELECT MAX(latest_build.id)" in call.args[0]
        )
        self.assertEqual(params, (0, 14))
        self.assertIn("dashboard_access.modpack_id = modpacks.id", query)
        self.assertNotIn("candidate.id > current_version.id", query)
        self.assertIn("candidate.mcversion IS NOT NULL", query)
        self.assertIn("candidate.mcversion <> ''", query)
        self.assertIn("current_version.mcversion IS NOT NULL", query)
