from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask
from mysql.connector import IntegrityError

from tests.test_write_api import (
    ApiPrincipal, FULL_PRINCIPAL, build_row, mod_row, modpack_row, version_row,
    write_api_blueprint,
)
from models.integration import IntegrationError
from models.integration_manifest import MANIFEST_FORMAT, MANIFEST_VERSION


RELEASES = "/api/mod/angelica/integration-versions"
BATCH = "/api/integration/versions/batch"
MANIFEST = "/api/integration/manifest"
RELEASE = {
    "integration_version_id": "U9vaK5TC",
    "minecraft": ["1.7.10"],
    "modloader": ["FORGE"],
    "resolve_dependencies": False,
}


class LibraryApiTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(write_api_blueprint)
        self.client = self.app.test_client()
        self.auth = self.enterContext(patch("api_write.ApiToken.authenticate", return_value=FULL_PRINCIPAL))
        self.managed = self.enterContext(patch("api_write._managed_mod", return_value=SimpleNamespace(id=4)))

    def test_authorization_precedes_parsing_and_provider_work(self):
        for principal, expected in ((None, 401), (ApiPrincipal(2, 6, {}), 403)):
            self.auth.return_value = principal
            for path, methods in (
                (RELEASES, ["GET", "POST"]), (BATCH, ["POST"]), (MANIFEST, ["GET", "POST"]),
                ("/api/mod/angelica/integration", ["GET"]),
                ("/api/mod/angelica/1.0/integration", ["GET"]),
            ):
                for method in methods:
                    with self.subTest(path=path, method=method, expected=expected):
                        response = self.client.open(path, method=method)
                        self.assertEqual(response.status_code, expected)
                        self.assertTrue(response.cache_control.no_store)
        self.managed.assert_not_called()

    def test_import_is_independent_of_build_and_forwards_release_options(self):
        result = SimpleNamespace(version=SimpleNamespace(version="1.0"), created=True)
        with (
            patch("api_write.ModIntegration.materialize_for_management", return_value=result) as materialize,
            patch("api_write.WriteApiStore.get_modversion", return_value=version_row()),
            patch("api_write.WriteApiStore.add_build_mod") as assign,
        ):
            response = self.client.post(RELEASES, json=dict(RELEASE, installed_jar_filename="+unimixins.jar"))
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json["created"])
        options = materialize.call_args.kwargs
        self.assertFalse(options["resolve_dependencies"])
        self.assertEqual(options["minecraft"], "1.7.10")
        self.assertEqual(options["modloader"], "FORGE")
        self.assertEqual(options["installed_jar_filename"], "+unimixins.jar")
        self.assertEqual(options["user_id"], FULL_PRINCIPAL.user_id)
        assign.assert_not_called()

    def test_preview_never_materializes_or_records_token_use(self):
        self.app.testing = False
        overrides = {"origLib": "gtnh-lib", "mixins": None}
        data = dict(RELEASE, resolve_dependencies=True, dependency_overrides=overrides)
        with (
            patch("api_write.ModIntegration.preview_for_management", return_value={"conflicts": []}) as preview,
            patch("api_write.ModIntegration.materialize_for_management") as apply,
            patch("api_write.ApiToken.mark_used") as mark,
            patch("api_write.CacheRevision.bump") as bump,
        ):
            response = self.client.post(RELEASES + "?dry_run=true", json=data)
            self.assertTrue(response.json["dry_run"])
            self.assertEqual(preview.call_args.kwargs["dependency_overrides"], overrides)
            batch = self.client.post(BATCH, json={"items": [dict(data, mod_slug="angelica")]})
            self.assertTrue(batch.json["dry_run"])
            self.assertEqual(batch.json["results"][0]["status"], 200)
        self.assertTrue(all(not call.kwargs["touch"] for call in self.auth.call_args_list))
        apply.assert_not_called()
        mark.assert_not_called()
        bump.assert_not_called()

    def test_malformed_items_fail_before_the_first_import(self):
        for invalid in (
            {"minecraft": []}, {"modloader": [1]}, {"dependency_overrides": {"lib": None}},
            {"resolve_dependencies": "sometimes"}, {"installed_jar_filename": "../escape.jar"},
            {"dry_run": True}, {"resolve_dependecies": False},
        ):
            item = dict(RELEASE, mod_slug="angelica")
            response = self.client.post(BATCH, json={"dry_run": False, "items": [item, {**item, **invalid}]})
            self.assertEqual(response.status_code, 422, invalid)
        self.managed.assert_not_called()

    def test_batch_apply_reports_independent_outcomes_in_order(self):
        items = [dict(RELEASE, mod_slug=slug) for slug in ("missing", "disk", "angelica")]
        with self.assertLogs(self.app.logger, level="ERROR"), patch("api_write._library_release", side_effect=[
            IntegrationError("Private provider error"), OSError("/private/path"), ({"created": False}, 200)
        ]) as release:
            response = self.client.post(BATCH, json={"items": items, "dry_run": False})
        self.assertFalse(release.call_args.kwargs["dry_run"])
        self.assertEqual([row["status"] for row in response.json["results"]], [422, 500, 200])
        self.assertNotIn(b"Private provider error", response.data)
        self.assertNotIn(b"/private/path", response.data)
        self.assertEqual(response.json["results"][0]["mod_slug"], "missing")

    def test_ambiguous_options_are_rejected_before_importing_anything(self):
        item = dict(RELEASE, mod_slug="angelica")
        self.assertEqual(self.client.post(
            BATCH, json={"items": [item], "dry_run": False, "resolve_dependencies": False}
        ).status_code, 422)
        self.assertEqual(self.client.post(
            RELEASES + "?dry_run=false&dry_run=true", json=RELEASE,
        ).status_code, 422)
        self.managed.assert_not_called()

    def test_local_metadata_includes_hashes_without_upstream_requests(self):
        mod = mod_row(integration_provider="MODRINTH", integration_project_id="project")
        version = version_row(source_sha512="f" * 128, integration_version_id="release")
        with (
            patch("api_write._mod", return_value=mod),
            patch("api_write.ModDependency.get_by_mod_api", return_value=[]),
            patch("api_write.WriteApiStore.integration_versions", return_value=[version]),
        ):
            response = self.client.get("/api/mod/angelica/1.0/integration")
        self.assertEqual(response.json["version"]["source_hashes"], {"sha512": "f" * 128})
        self.assertEqual(response.json["mod"]["integration_project_id"], "project")
        self.assertEqual(response.json["version"]["integration_version_id"], "release")
        self.managed.assert_not_called()

    def test_manifest_export_shortens_only_the_copy_of_a_long_technic_description(self):
        description = "AppleCore " + "ø" * 335
        with patch("models.integration_manifest.Database.get_connection") as connect:
            connect.return_value.cursor.return_value.fetchall.return_value = [{
                "name": "applecore", "pretty_name": "AppleCore",
                "integration_provider": "MODRINTH", "integration_project_id": "project",
                "description": description,
            }]
            response = self.client.get(MANIFEST)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json["mods"][0]["description"], description[:255])
        connect.return_value.cursor.return_value.execute.assert_called_once()
        connect.return_value.commit.assert_not_called()
        with patch("models.integration_manifest.ModIntegration.import_project", return_value=(None, True)) as add:
            imported = self.client.post(MANIFEST, json=response.json)
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(add.call_args.kwargs["metadata"]["description"], description[:255])

    def test_overlong_descriptions_are_rejected_before_import(self):
        data = {"format": MANIFEST_FORMAT, "version": MANIFEST_VERSION,
                "mods": [{"provider": "modrinth", "project_id": "applecore", "description": "ø" * 256}]}
        with patch("models.integration_manifest.ModIntegration.import_project") as add:
            for dry_run in (True, False):
                response = self.client.post(MANIFEST, json=dict(data, dry_run=dry_run))
                self.assertEqual(response.status_code, 422)
                self.assertIn("255 characters", response.json["error"])
            add.assert_not_called()
        with patch("api_write.ModIntegration.configure_maven") as configure:
            response = self.client.post("/api/integration/maven/artifact", json={
                "repository_id": 8, "group_id": "example.group", "artifact_id": "example",
                "title": "Example", "description": "a" * 256, "redistribution_confirmed": True,
            })
            self.assertEqual(response.status_code, 422)
            self.assertIn("description", response.json["error"])
            configure.assert_not_called()
        with patch("api_write.WriteApiStore.create_mod") as create:
            response = self.client.post("/api/mod", json={
                "name": "example", "pretty_name": "Example", "description": "a" * 256,
            })
            self.assertEqual(response.status_code, 422)
            self.assertIn("description", response.json["error"])
            create.assert_not_called()

    def test_manifest_keeps_importing_without_exposing_database_or_provider_errors(self):
        data = {"format": MANIFEST_FORMAT, "version": MANIFEST_VERSION,
                "mods": [{"provider": "modrinth", "project_id": name} for name in ("first", "second", "third")]}
        with self.assertLogs("models.integration_manifest") as logs, patch(
            "models.integration_manifest.ModIntegration.import_project",
            side_effect=[IntegrityError("private SQL key"), ValueError("private provider value"), (None, True)],
        ):
            response = self.client.post(MANIFEST, json=data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["created"], 1)
        self.assertEqual([msg.split(":")[0] for msg in response.json["errors"]], ["first", "second"])
        self.assertNotIn(b"private", response.data)
        self.assertIn("private SQL key", logs.output[0])
        self.assertIn("private provider value", logs.output[1])

    def test_manifest_validation_and_apply(self):
        data = {"format": MANIFEST_FORMAT, "version": MANIFEST_VERSION,
                "mods": [{"provider": "modrinth", "project_id": "project"}]}
        with patch("models.integration_manifest.ModIntegration.import_project", return_value=(None, True)) as add:
            validation = self.client.post(MANIFEST, json=dict(data, dry_run=True))
            self.assertEqual(validation.json["validated"], 1)
            add.assert_not_called()
            response = self.client.post(MANIFEST, json=data)
            self.assertEqual(response.json, {"created": 1, "existing": 0, "errors": []})
            add.assert_called_once()

    def test_build_add_and_update_can_skip_existing_dependency_edges(self):
        with (
            patch("api_write.WriteApiStore.get_modpack", return_value=modpack_row()),
            patch("api_write.WriteApiStore.get_build", return_value=build_row()),
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.get_modversion", return_value=version_row()),
            patch("models.write_api._transaction") as transaction,
            patch("models.write_api.Modversion._add_required_dependencies") as dependencies,
        ):
            cursor = transaction.return_value.__enter__.return_value
            cursor.fetchone.side_effect = [
                {"id": 1}, None,
                {"id": 1}, {"id": 10, "optional": 0},
            ]
            data = {"mod_slug": "angelica", "mod_version": "1.0", "resolve_dependencies": False}
            path = "/api/modpack/example-pack/1.0/mod"
            self.assertEqual(self.client.post(path, json=data).status_code, 201)
            self.assertEqual(self.client.put(path + "/angelica", json=data).status_code, 200)
        dependencies.assert_not_called()
