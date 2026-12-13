import unittest
from unittest.mock import Mock, patch

from flask import Flask

from tests.environment import configure_test_environment

configure_test_environment()

from api_write import write_api_blueprint  # noqa: E402
from models.api_token import ApiPrincipal  # noqa: E402
from models.database import Database  # noqa: E402
from models.mod import Mod  # noqa: E402


class IntegrationUnlinkTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(write_api_blueprint)
        self.client = app.test_client()
        self.auth = self.enterContext(patch(
            "api_write.ApiToken.authenticate", return_value=ApiPrincipal(1, 7, {"mods_manage": True})
        ))
        self.mod = self.enterContext(patch("api_write.WriteApiStore.get_mod"))
        self.version = self.enterContext(patch("api_write.WriteApiStore.get_modversion"))
        self.enterContext(patch("api_write.ModDependency.get_by_mod_api", return_value=[]))
        self.cache = self.enterContext(patch("api_write.clear_api_caches"))
        self.conn = Mock()
        self.enterContext(patch.object(Database, "get_connection", return_value=self.conn))
        self.cursor = self.conn.cursor.return_value

    def set_link(self, provider, project):
        link = dict(integration_provider=provider, integration_project_id=project)
        self.mod.return_value = dict(id=5, name="local", **link)
        if provider == "MAVEN":
            self.mod.return_value["maven_artifact_ids"] = (int(project),)
            self.cursor.fetchone.return_value = dict(integration_provider=None, integration_project_id=None)
        else:
            self.cursor.fetchone.return_value = link

    def test_maven_project_detaches_only_its_catalog_and_provider_metadata(self):
        self.set_link("MAVEN", "17")
        self.cursor.fetchone.side_effect = [self.cursor.fetchone.return_value, dict(id=17)]
        self.mod.side_effect = [self.mod.return_value, dict(id=5, name="local")]
        response = self.client.delete("/api/integration/maven/mod/local")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json["integration_provider"])
        calls = self.cursor.execute.call_args_list
        self.assertIn("FOR UPDATE", calls[0].args[0])
        self.assertEqual(calls[1].args[1], (5, "17"))
        self.assertEqual(calls[2].args[1], ("MAVEN", "MAVEN", 5, None, None, "17"))
        sql = " ".join(call.args[0] for call in calls)
        self.assertIn("DELETE FROM maven_versions WHERE maven_artifact_id = %s", sql)
        self.assertIn("DELETE FROM maven_artifacts WHERE mod_id = %s AND id = %s", sql)
        for table in ("maven_repositories", "modversion_download_overrides", "build_modversion"):
            self.assertNotIn(table, sql)
        self.conn.commit.assert_called_once()
        self.cache.assert_called_once()

    def test_single_release_preserves_project_and_manual_override(self):
        self.set_link("MODRINTH", "PROJECT")
        version = dict(id=8, version="v1", mod_id=5, integration_version_id="RELEASE",
                       jar_url_override="https://example.invalid/manual.jar")
        self.version.side_effect = [version, dict(version, integration_version_id=None)]
        self.cursor.fetchone.side_effect = [self.cursor.fetchone.return_value, version]
        response = self.client.delete("/api/integration/modrinth/mod/local/version/v1")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json["integration_version_id"])
        self.assertEqual(response.json["jar_url_override"], version["jar_url_override"])
        calls = self.cursor.execute.call_args_list
        self.assertEqual(calls[1].args[1], (8, 5))
        self.assertEqual(calls[2].args[1], ("MODRINTH", "MODRINTH", 5, 8, 8))
        self.assertEqual(calls[3].args[1], (5, 8, 8))
        self.assertFalse(any("UPDATE mods" in call.args[0] for call in calls))
        self.conn.commit.assert_called_once()

    def test_repeated_unlink_clears_provider_metadata_without_altering_other_links(self):
        self.set_link(None, None)
        response = self.client.delete("/api/integration/modrinth/mod/local")
        self.assertEqual(response.status_code, 200)
        sql, args = self.cursor.execute.call_args.args
        self.assertIn("modversion_provider_ids", sql)
        self.assertIn("modversion_download_sources", sql)
        self.assertEqual(args, ("MODRINTH", "MODRINTH", 5, None, None))

    def test_unlink_rejects_wrong_provider_missing_version_and_unprivileged_tokens(self):
        self.set_link("MAVEN", "17")
        self.assertEqual(self.client.delete("/api/integration/modrinth/mod/local").status_code, 409)
        self.version.return_value = None
        path = "/api/integration/maven/mod/local/version/v1"
        self.assertEqual(self.client.delete(path).status_code, 404)
        self.auth.return_value = ApiPrincipal(1, 7, {"mods_delete": True})
        self.assertEqual(self.client.delete(path).status_code, 403)
        self.auth.return_value = None
        self.assertEqual(self.client.delete(path).status_code, 401)
        self.cursor.execute.assert_not_called()
        self.cache.assert_not_called()

    def test_concurrent_release_change_cannot_be_detached(self):
        self.set_link("MAVEN", "17")
        self.version.return_value = dict(id=8, version="old", integration_version_id="FIRST")
        self.cursor.fetchone.side_effect = [
            self.cursor.fetchone.return_value,
            dict(id=17),
            dict(version="old", integration_version_id="SECOND"),
        ]
        response = self.client.delete("/api/integration/maven/mod/local/version/old")
        self.assertEqual(response.status_code, 409)
        self.assertTrue(all(call.args[0].startswith("SELECT") for call in self.cursor.execute.call_args_list))
        self.cache.assert_not_called()

    def test_metadata_cleanup_rolls_back_if_parent_write_fails(self):
        self.set_link("MODRINTH", "PROJECT")
        self.cursor.execute.side_effect = [None, None, None, RuntimeError("failed")]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            Mod.unlink_integration(5, "MODRINTH", "PROJECT")
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
