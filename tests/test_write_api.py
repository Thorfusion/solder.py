from dataclasses import replace
import hashlib
import tempfile
from types import SimpleNamespace
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
import zipfile

from flask import Flask

from tests.environment import configure_test_environment


configure_test_environment()

from api_write import write_api_blueprint  # noqa: E402
from models.api_token import ApiPrincipal, ApiToken, TOKENABLE_TYPE  # noqa: E402
from models.integration import MAVEN, MODRINTH, ExternalVersion, ModrinthProvider  # noqa: E402
from models.maven import MavenArtifact, MavenRepository, MavenVersion  # noqa: E402
from models.modversion import Modversion  # noqa: E402
from models.write_api import WriteApiStore  # noqa: E402


FULL_PRINCIPAL = ApiPrincipal(1, 7, {"solder_full": True})


def modpack_row(**changes):
    row = {
        "id": 2,
        "name": "Example Pack",
        "slug": "example-pack",
        "recommended": None,
        "latest": None,
        "order": 0,
        "hidden": 1,
        "private": 0,
        "pinned": 0,
        "enable_optionals": 0,
        "enable_server": 0,
        "remove_unlisted_mod_files": False,
        "always_hash_files": False,
        "created_at": None,
        "updated_at": None,
    }
    row.update(changes)
    return row


def build_row(**changes):
    row = {
        "id": 3,
        "modpack_id": 2,
        "version": "1.0",
        "minecraft": "1.20.1",
        "forge": "47.2.0",
        "modloader": "FORGE",
        "is_published": 0,
        "private": 0,
        "min_java": None,
        "java_runtime": None,
        "min_memory": None,
        "created_at": None,
        "updated_at": None,
    }
    row.update(changes)
    return row


def mod_row(**changes):
    row = {
        "id": 4,
        "name": "example-mod",
        "pretty_name": "Example Mod",
        "author": "Author",
        "description": "Description",
        "link": "https://example.invalid/mod",
        "notes": None,
        "side": "BOTH",
        "modtype": "MOD",
        "integration_provider": None,
        "integration_project_id": None,
        "enforce": True,
        "created_at": None,
        "updated_at": None,
    }
    row.update(changes)
    return row


def version_row(**changes):
    row = {
        "id": 5,
        "mod_id": 4,
        "version": "1.0",
        "mcversion": "1.20.1",
        "modloader": "FORGE",
        "md5": "a" * 32,
        "jarmd5": None,
        "jarfilesize": None,
        "jar_url_override": None,
        "filesize": 123,
        "integration_version_id": None,
        "created_at": None,
        "updated_at": None,
    }
    row.update(changes)
    return row


class WriteApiRouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.json.sort_keys = False
        app.register_blueprint(write_api_blueprint)
        app.config.update(TESTING=True)
        self.client = app.test_client()
        self.auth = patch(
            "api_write.ApiToken.authenticate", return_value=FULL_PRINCIPAL
        )
        self.auth.start()
        self.addCleanup(self.auth.stop)
        self.headers = {"Authorization": "Bearer 1|secret"}

    def test_every_write_route_requires_a_bearer_token(self):
        with patch("api_write.ApiToken.authenticate", return_value=None):
            response = self.client.post(
                "/api/modpack", json={"name": "Pack", "slug": "pack"}
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"error": "Unauthenticated."})

    def test_create_modpack_includes_solderpy_capabilities(self):
        created = modpack_row(
            hidden=0,
            pinned=1,
            enable_optionals=1,
            enable_server=1,
            remove_unlisted_mod_files=True,
            always_hash_files=True,
        )
        with patch(
            "api_write.WriteApiStore.create_modpack", return_value=created
        ) as create:
            response = self.client.post(
                "/api/modpack",
                headers=self.headers,
                json={
                    "name": "Example Pack",
                    "slug": "example-pack",
                    "hidden": False,
                    "pinned": True,
                    "enable_optionals": True,
                    "enable_server": True,
                    "remove_unlisted_mod_files": True,
                    "always_hash_files": True,
                },
            )

        self.assertEqual(response.status_code, 201)
        values, user_id = create.call_args.args
        self.assertEqual(user_id, 7)
        self.assertTrue(values["pinned"])
        self.assertTrue(values["enable_optionals"])
        self.assertTrue(values["enable_server"])
        self.assertTrue(values["remove_unlisted_mod_files"])
        self.assertTrue(values["always_hash_files"])
        self.assertTrue(response.get_json()["enable_server"])
        self.assertTrue(
            response.get_json()["remove_unlisted_mod_files"]
        )
        self.assertTrue(response.get_json()["always_hash_files"])

    def test_create_build_preserves_java_version_and_runtime_override(self):
        created = build_row(
            min_java="1.8.0_51", java_runtime="java-runtime-delta"
        )
        with (
            patch(
                "api_write.WriteApiStore.get_modpack",
                return_value=modpack_row(),
            ),
            patch(
                "api_write.WriteApiStore.create_build", return_value=created
            ) as create,
        ):
            response = self.client.post(
                "/api/modpack/example-pack/build",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "minecraft": "1.20.1",
                    "min_java": "1.8.0_51",
                    "java_runtime": "java-runtime-delta",
                },
            )

        self.assertEqual(response.status_code, 201)
        values = create.call_args.args[1]
        self.assertEqual(values["min_java"], "1.8.0_51")
        self.assertEqual(values["java_runtime"], "java-runtime-delta")
        self.assertEqual(response.get_json()["min_java"], "1.8.0_51")
        self.assertEqual(
            response.get_json()["java_runtime"], "java-runtime-delta"
        )

    def test_build_rejects_an_unknown_java_runtime_component(self):
        with (
            patch(
                "api_write.WriteApiStore.get_modpack",
                return_value=modpack_row(),
            ),
            patch("api_write.WriteApiStore.create_build") as create,
        ):
            response = self.client.post(
                "/api/modpack/example-pack/build",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "minecraft": "1.20.1",
                    "java_runtime": "1.8.0_401",
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("java_runtime", response.get_json()["error"])
        create.assert_not_called()

    def test_build_update_can_clear_the_runtime_override(self):
        existing = build_row(java_runtime="java-runtime-delta")
        updated = build_row(java_runtime=None)
        with (
            patch(
                "api_write.WriteApiStore.get_modpack",
                return_value=modpack_row(),
            ),
            patch(
                "api_write.WriteApiStore.get_build", return_value=existing
            ),
            patch(
                "api_write.WriteApiStore.update_build", return_value=updated
            ) as update,
        ):
            response = self.client.put(
                "/api/modpack/example-pack/1.0",
                headers=self.headers,
                json={"java_runtime": ""},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(update.call_args.args[1]["java_runtime"])
        self.assertIsNone(response.get_json()["java_runtime"])

    def test_permission_is_enforced_before_mod_creation(self):
        restricted = ApiPrincipal(2, 8, {})
        with patch("api_write.ApiToken.authenticate", return_value=restricted):
            response = self.client.post(
                "/api/mod",
                headers=self.headers,
                json={"name": "example", "pretty_name": "Example"},
            )

        self.assertEqual(response.status_code, 403)

    def test_create_mod_accepts_side_type_notes_and_dependencies(self):
        created = mod_row(
            side="SERVER",
            modtype="CONFIG",
            notes="private",
            enforce=False,
        )
        with (
            patch("api_write.WriteApiStore.create_mod", return_value=created) as create,
            patch("api_write.ModDependency.get_by_mod_api", return_value=[]),
        ):
            response = self.client.post(
                "/api/mod",
                headers=self.headers,
                json={
                    "name": "example-mod",
                    "pretty_name": "Example Mod",
                    "side": "server",
                    "modtype": "config",
                    "notes": "private",
                    "enforce": False,
                    "dependencies": [9, "library-mod"],
                },
            )

        self.assertEqual(response.status_code, 201)
        values, dependencies = create.call_args.args
        self.assertEqual(values["side"], "SERVER")
        self.assertEqual(values["modtype"], "CONFIG")
        self.assertFalse(values["enforce"])
        self.assertEqual(dependencies, [9, "library-mod"])
        self.assertFalse(response.get_json()["enforce"])

    def test_create_modversion_accepts_compatibility_and_jar_hash(self):
        created = version_row(jarmd5="b" * 32, jarfilesize=456)
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch(
                "api_write.WriteApiStore.create_modversion", return_value=created
            ) as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "md5": "A" * 32,
                    "jarmd5": "B" * 32,
                    "jarfilesize": 456,
                    "filesize": 123,
                    "mcversion": "1.20.1",
                    "modloader": "forge",
                },
            )

        self.assertEqual(response.status_code, 201)
        values = create.call_args.args[1]
        self.assertEqual(values["md5"], "a" * 32)
        self.assertEqual(values["jarmd5"], "b" * 32)
        self.assertEqual(values["jarfilesize"], 456)
        self.assertEqual(response.get_json()["jarfilesize"], 456)
        self.assertEqual(values["modloader"], "FORGE")

    def test_file_deletion_requires_delete_permission_even_for_version_managers(self):
        manager = ApiPrincipal(1, 7, {"mods_manage": True})
        with (
            patch("api_write.ApiToken.authenticate", return_value=manager),
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.get_modversion", return_value=version_row()),
            patch("api_write.WriteApiStore.delete_modversion", return_value=None) as delete,
        ):
            url = "/api/mod/example-mod/1.0"
            for query in ("", "?delete_files=true"):
                response = self.client.delete(url + query, headers=self.headers)
                self.assertEqual(response.status_code, 403)
            delete.assert_not_called()
            response = self.client.delete(url + "?delete_files=false", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            delete.assert_called_once_with(5, files=None)

    def test_delete_mod_reports_storage_warning_after_database_success(self):
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.delete_mod", return_value="S3 cleanup failed.") as delete,
        ):
            response = self.client.delete("/api/mod/example-mod", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["warning"], "S3 cleanup failed.")
        self.assertIsNotNone(delete.call_args.kwargs["files"])

    def test_modversion_rejects_an_invalid_md5(self):
        with patch("api_write.WriteApiStore.get_mod", return_value=mod_row()):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={"version": "1.0", "md5": "not-a-hash"},
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("md5", response.get_json()["error"])

    def test_changing_a_verified_jar_hash_requires_unlinking_first(self):
        current = version_row(jarmd5="a" * 32, jarfilesize=123, integration_version_id="RELEASE")
        for digest in ("b" * 32, None):
            connection = Mock()
            cursor = connection.cursor.return_value
            cursor.fetchone.return_value = dict(current, verified_release=True)
            with (
                self.subTest(digest=digest),
                patch.object(WriteApiStore, "get_mod", return_value=mod_row(integration_provider=MODRINTH)),
                patch.object(WriteApiStore, "get_modversion", return_value=current),
                patch("models.write_api.Database.get_connection", return_value=connection),
            ):
                response = self.client.put(
                    "/api/mod/example-mod/1.0", json={"jarmd5": digest}, headers=self.headers
                )
            self.assertEqual(response.status_code, 409)
            self.assertIn("Unlink", response.json["error"])
            self.assertIn("FOR UPDATE", cursor.execute.call_args.args[0])
            connection.rollback.assert_called_once()
            connection.commit.assert_not_called()

    def test_repeating_verified_jar_hash_preserves_size_and_manual_changes_clear_it(self):
        for verified, digest in ((True, "A" * 32), (False, "b" * 32)):
            current = version_row(jarmd5="a" * 32, jarfilesize=123)
            connection = Mock()
            cursor = connection.cursor.return_value
            cursor.fetchone.return_value = dict(current, verified_release=verified)
            cursor.fetchall.return_value = []
            with (
                self.subTest(verified=verified),
                patch.object(WriteApiStore, "get_mod", return_value=mod_row()),
                patch.object(WriteApiStore, "get_modversion", return_value=current),
                patch("models.write_api.Database.get_connection", return_value=connection),
                patch.object(WriteApiStore, "_update") as update,
            ):
                response = self.client.put(
                    "/api/mod/example-mod/1.0", json={"jarmd5": digest}, headers=self.headers
                )
            self.assertEqual(response.status_code, 200)
            changes = {"jarmd5": digest.lower()}
            if not verified:
                changes["jarfilesize"] = None
            update.assert_called_once_with(cursor, "modversions", current["id"], changes)

    def test_modversion_rejects_jar_filesize_without_jar_hash(self):
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.create_modversion") as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "md5": "a" * 32,
                    "jarfilesize": 456,
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("jarfilesize", response.get_json()["error"])
        create.assert_not_called()

    def test_modversion_accepts_verified_https_jar_override(self):
        created = version_row(
            jarmd5="b" * 32,
            jar_url_override="https://downloads.example/mod.jar",
        )
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch(
                "api_write.WriteApiStore.create_modversion",
                return_value=created,
            ) as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "md5": "a" * 32,
                    "jarmd5": "b" * 32,
                    "jar_url_override": "https://downloads.example/mod.jar",
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            create.call_args.args[1]["jar_url_override"],
            "https://downloads.example/mod.jar",
        )
        self.assertEqual(
            response.get_json()["jar_url_override"],
            "https://downloads.example/mod.jar",
        )

    def test_modversion_rejects_override_without_verified_jar(self):
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.create_modversion") as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "md5": "a" * 32,
                    "jar_url_override": "https://downloads.example/mod.jar",
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("override", str(response.get_json()["error"]))
        create.assert_not_called()

    def test_integer_fields_reject_json_floats(self):
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.WriteApiStore.create_modversion") as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/version",
                headers=self.headers,
                json={
                    "version": "1.0",
                    "md5": "a" * 32,
                    "filesize": 123.0,
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("filesize", response.get_json()["error"])
        create.assert_not_called()

    def test_boolean_fields_reject_json_floats(self):
        with patch("api_write.WriteApiStore.create_modpack") as create:
            response = self.client.post(
                "/api/modpack",
                headers=self.headers,
                json={
                    "name": "Example Pack",
                    "slug": "example-pack",
                    "hidden": 1.0,
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("hidden", response.get_json()["error"])
        create.assert_not_called()

    def test_add_build_mod_persists_optional_and_reports_dependencies(self):
        with (
            patch("api_write.WriteApiStore.get_modpack", return_value=modpack_row()),
            patch("api_write.WriteApiStore.get_build", return_value=build_row()),
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch(
                "api_write.WriteApiStore.get_modversion", return_value=version_row()
            ),
            patch(
                "api_write.WriteApiStore.add_build_mod", return_value=["Library"]
            ) as add,
        ):
            response = self.client.post(
                "/api/modpack/example-pack/1.0/mod",
                headers=self.headers,
                json={
                    "mod_slug": "example-mod",
                    "mod_version": "1.0",
                    "optional": True,
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertIs(add.call_args.args[3], True)
        self.assertEqual(response.get_json()["dependencies_added"], ["Library"])

    def test_integrated_build_mod_is_materialized_on_demand(self):
        integrated = mod_row(
            integration_provider=MODRINTH,
            integration_project_id="PROJECT",
        )
        materialized = SimpleNamespace(version=SimpleNamespace(version="2.0"))
        with (
            patch("api_write.WriteApiStore.get_modpack", return_value=modpack_row()),
            patch("api_write.WriteApiStore.get_build", return_value=build_row()),
            patch("api_write.WriteApiStore.get_mod", return_value=integrated),
            patch("api_write.Mod.get_by_id", return_value=SimpleNamespace(id=4)),
            patch("api_write.Build.get_by_id", return_value=SimpleNamespace(id=3)),
            patch("api_write.ModIntegration.materialize", return_value=materialized) as materialize,
            patch(
                "api_write.WriteApiStore.get_modversion",
                return_value=version_row(version="2.0"),
            ),
            patch("api_write.WriteApiStore.add_build_mod", return_value=[]),
        ):
            response = self.client.post(
                "/api/modpack/example-pack/1.0/mod",
                headers=self.headers,
                json={
                    "mod_slug": "example-mod",
                    "integration_version_id": "VERSION_2",
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(materialize.call_args.args[2], "VERSION_2")

    def test_client_modpack_assignment_is_a_validated_sync(self):
        client = {
            "id": 12,
            "name": "Client",
            "uuid": "client-uuid",
            "created_at": None,
            "updated_at": None,
        }
        with (
            patch("api_write.WriteApiStore.get_client", return_value=client),
            patch("api_write.WriteApiStore.update_client", return_value=client) as update,
        ):
            response = self.client.put(
                "/api/client/client-uuid",
                headers=self.headers,
                json={"modpacks": [1, "2"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(update.call_args.args[2], [1, 2])

    def test_client_modpack_assignment_rejects_fractional_ids(self):
        client = {
            "id": 12,
            "name": "Client",
            "uuid": "client-uuid",
            "created_at": None,
            "updated_at": None,
        }
        with (
            patch("api_write.WriteApiStore.get_client", return_value=client),
            patch("api_write.WriteApiStore.update_client") as update,
        ):
            response = self.client.put(
                "/api/client/client-uuid",
                headers=self.headers,
                json={"modpacks": [1.5]},
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn("modpacks.0", response.get_json()["error"])
        update.assert_not_called()

    def test_tokens_are_scoped_to_the_authenticated_user(self):
        with patch("api_write.ApiToken.get_all", return_value=[]) as get_all:
            response = self.client.get("/api/token", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        get_all.assert_called_once_with(7)

        with patch("api_write.ApiToken.delete", return_value=False) as delete:
            response = self.client.delete("/api/token/42", headers=self.headers)
        self.assertEqual(response.status_code, 404)
        delete.assert_called_once_with(42, 7)

    def test_modrinth_import_uses_authenticated_user(self):
        imported = SimpleNamespace(name="example-mod")
        with (
            patch(
                "api_write.ModIntegration.import_project",
                return_value=(imported, True),
            ) as import_project,
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch("api_write.ModDependency.get_by_mod_api", return_value=[]),
        ):
            response = self.client.post(
                "/api/integration/modrinth/mod",
                headers=self.headers,
                json={"project_id": "PROJECT"},
            )

        self.assertEqual(response.status_code, 201)
        import_project.assert_called_once_with(MODRINTH, "PROJECT", 7, metadata={"modtype": "MOD"}, can_link_existing=True)

    def test_modrinth_import_does_not_reassign_an_unmanageable_slug(self):
        local = SimpleNamespace(
            id=4, name="example-mod", side="SERVER", modtype="MOD",
            integration_provider=None, integration_project_id=None,
        )
        project = ModrinthProvider._project({
            "id": "PROJECT", "slug": "example-mod",
            "client_side": "required", "server_side": "unsupported",
        })
        with (
            patch("models.integration.provider_for_user") as provider,
            patch("models.integration.Mod.get_by_integration", return_value=None),
            patch("models.integration.Mod.get_by_name_api", return_value=local),
            patch("models.integration.Mod.link_integration") as link,
            patch("api_write.ApiToken.authenticate") as authenticate,
        ):
            provider.return_value.get_project.return_value = project
            authenticate.return_value = ApiPrincipal(1, 7, {"mods_create": True})
            path = "/api/integration/modrinth/mod"
            self.assertEqual(self.client.post(path, json={"project_id": "PROJECT"}).status_code, 403)
            authenticate.return_value = FULL_PRINCIPAL
            local.modtype = "CONFIG"
            self.assertEqual(self.client.post(path, json={"project_id": "PROJECT"}).status_code, 422)
        link.assert_not_called()

    def test_project_link_uses_local_slug_and_manual_link_rules(self):
        path = "/api/integration/modrinth/mod/example-mod"
        local = SimpleNamespace(id=4, name="example-mod")
        linked = mod_row(integration_provider=MODRINTH, integration_project_id="PROJECT", side="CLIENT")
        reference = "https://modrinth.com/mod/different-name"
        with (
            patch("api_write.WriteApiStore.get_mod", side_effect=[mod_row(), linked, linked]),
            patch("api_write.Mod.get_by_id", return_value=local),
            patch("api_write.ModIntegration.link_existing") as link,
            patch("api_write.ModDependency.get_by_mod_api", return_value=[]),
        ):
            response = self.client.put(path, json={"project_id": reference})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["side"], "CLIENT")
            self.assertEqual(response.json["name"], "example-mod")
            repeated = self.client.put(path, json={"project_id": "PROJECT"})
            self.assertEqual(repeated.json, response.json)
            link.assert_called_once_with(local, MODRINTH, reference, 7)

    def test_manual_links_require_manage_permission_before_lookups(self):
        path = "/api/integration/modrinth/mod/example-mod"
        with (
            patch("api_write.ApiToken.authenticate", return_value=ApiPrincipal(1, 7, {"mods_create": True})),
            patch("api_write.WriteApiStore.get_mod") as lookup,
        ):
            for suffix in ("", "/version/1.0"):
                self.assertEqual(self.client.put(path + suffix, json={}).status_code, 403)
            lookup.assert_not_called()

    def test_link_rejects_malformed_urls_and_conflicting_release_requests(self):
        path = "/api/integration/modrinth/mod/example-mod"
        linked = mod_row(integration_provider=MODRINTH, integration_project_id="PROJECT")
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=linked),
            patch("api_write.WriteApiStore.get_modversion", return_value=version_row(integration_version_id="OLD")),
            patch("api_write.ModIntegration.verify_version_link") as verify,
        ):
            self.assertEqual(self.client.put(path, json={"project_id": "https://["}).status_code, 422)
            for payload, expected in (
                ({}, 422), ({"version_id": "bad/../id"}, 422),
                ({"version_id": "OLD", "match_by_hash": True}, 422),
                ({"match_by_hash": True, "force": True}, 422),
                ({"version_id": "OLD", "force": "sometimes"}, 422),
                ({"version_id": "NEW"}, 409),
                ({"version_id": "NEW", "force": True}, 409),
            ):
                response = self.client.put(path + "/version/1.0", json=payload)
                self.assertEqual(response.status_code, expected, response.json)
            verify.assert_not_called()

    def test_modrinth_link_does_not_return_invalid_provider_metadata(self):
        path = "/api/integration/modrinth/mod/example-mod/version/1.0"
        mod = mod_row(integration_provider=MODRINTH, integration_project_id="PROJECT")
        release = {"id": "RELEASE", "files": [{"filename": "mod.jar", "size": "private provider value"}]}
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod),
            patch("api_write.WriteApiStore.get_modversion", return_value=version_row()),
            patch("api_write.MCInstanceJar.prepare_link"),
            patch.object(ModrinthProvider, "_request_json", return_value=release),
            patch("api_write.WriteApiStore.link_provider_version") as save,
            self.assertLogs("models.integration") as logs,
        ):
            response = self.client.put(path, json={"version_id": "RELEASE"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("invalid metadata", response.json["error"])
        self.assertNotIn(b"private provider value", response.data)
        self.assertIn("private provider value", logs.output[0])
        save.assert_not_called()

    def test_modrinth_link_verifies_legacy_zip_before_saving(self):
        slug = "example-mod"
        path = f"/api/integration/modrinth/mod/{slug}/version/old+1"
        jar = b"existing file"
        hashes = {
            "sha1": hashlib.sha1(jar, usedforsecurity=False).hexdigest(),
            "sha512": hashlib.sha512(jar).hexdigest(),
        }
        file = dict(filename="file.jar", url="https://cdn.modrinth.com/file.jar", size=len(jar), hashes=hashes)
        release = dict(id="RELEASE", project_id="PROJECT", files=[file],
                       game_versions=["1.20", "1.20.1"], loaders=["forge", "fabric"])
        mod = mod_row(integration_provider=MODRINTH, integration_project_id="PROJECT")
        with (
            tempfile.TemporaryDirectory() as local,
            tempfile.TemporaryDirectory() as repo,
            patch("api_write.UPLOAD_FOLDER", local),
            patch("api_write.md5_repo_url", repo),
            patch("api_write.WriteApiStore.get_mod", return_value=mod),
            patch("api_write.WriteApiStore.get_modversion") as get_version,
            patch.object(ModrinthProvider, "_request_json", return_value=release) as lookup,
            patch("api_write.WriteApiStore.link_provider_version") as save,
        ):
            archive = Path(repo, slug, f"{slug}-old+1.zip")
            archive.parent.mkdir()
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("mods/old name.jar", jar)
            row = version_row(
                version="old+1", md5=hashlib.md5(archive.read_bytes(), usedforsecurity=False).hexdigest(),
                mcversion="MULTI", minecraft_versions_csv="1.20,1.20.1", modloader="FORGE,FABRIC",
            )
            get_version.return_value = row
            save.return_value = dict(
                row, integration_version_id="RELEASE", jarfilesize=len(jar),
                jarmd5=hashlib.md5(jar, usedforsecurity=False).hexdigest(),
            )
            response = self.client.put(path, json={"match_by_hash": True})
            self.assertEqual(response.status_code, 200, response.json)
            lookup.assert_called_once_with("/version_file/" + hashes["sha512"], params={"algorithm": "sha512"})
            self.assertEqual(save.call_args.args[:3], (mod, row, "RELEASE"))
            self.assertEqual(save.call_args.args[3]["url"], file["url"])
            self.assertTrue(response.json["jar_created"])
            self.assertFalse(response.json["tracking_only"])
            self.assertEqual(save.call_args.kwargs["jar"].hashes["md5"], response.json["jarmd5"])
            self.assertFalse(list(Path(local, slug).iterdir()))
            save.reset_mock()
            for changes in (
                {"project_id": "OTHER"}, {"id": "OTHER"}, {"loaders": ["forge"]},
                {"game_versions": ["1.20"]}, {"files": [dict(file, size=99)]},
                {"files": [dict(file, hashes=dict(hashes, sha512="0" * 128))]},
                {"files": [dict(file, url="https://example.invalid/file.jar")]},
            ):
                with self.subTest(changes=changes):
                    lookup.return_value = dict(release, **changes)
                    response = self.client.put(path, json={"version_id": "RELEASE"})
                    self.assertEqual(response.status_code, 422, response.json)
            save.assert_not_called()
            for changes, status in (
                ({"project_id": "OTHER"}, 422), ({"id": "OTHER"}, 422),
                ({"files": [dict(file, url="https://example.invalid/file.jar")]}, 422),
                ({"game_versions": ["1.20"]}, 200), ({"files": [dict(file, size=99)]}, 200),
            ):
                lookup.return_value = dict(release, **changes)
                response = self.client.put(path, json={"version_id": "RELEASE", "force": True})
                self.assertEqual(response.status_code, status, response.json)
                if status == 200:
                    self.assertTrue(response.json["tracking_only"])
                    self.assertIsNone(save.call_args.args[3])
                else:
                    save.assert_not_called()
                save.reset_mock()
            lookup.reset_mock()
            with zipfile.ZipFile(archive, "a") as package:
                package.writestr("config/custom.cfg", "keep this")
            row["md5"] = hashlib.md5(archive.read_bytes(), usedforsecurity=False).hexdigest()
            response = self.client.put(path, json={"match_by_hash": True})
            self.assertEqual(response.status_code, 422)
            self.assertIn("other than", response.json["error"])
            mod.update(integration_provider=MAVEN)
            self.assertEqual(self.client.put(path, json={"match_by_hash": True}).status_code, 422)
            lookup.assert_not_called()
            save.assert_not_called()

    def test_maven_repository_can_be_created_through_write_api(self):
        repository = MavenRepository(
            8, "Example Maven", "https://maven.example.test/releases/"
        )
        with patch(
            "api_write.MavenRepository.new", return_value=repository
        ) as create:
            response = self.client.post(
                "/api/integration/maven/repository",
                headers=self.headers,
                json={
                    "name": "Example Maven",
                    "base_url": "https://maven.example.test/releases/",
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["repository"]["id"], 8)
        create.assert_called_once_with(
            "Example Maven", "https://maven.example.test/releases/"
        )

    def test_maven_artifact_creation_refreshes_metadata_and_links_mod(self):
        configured = MavenArtifact(
            9, 8, "Example Maven", "https://maven.example.test/releases/",
            "example.group", "example-mod", "all", "jar", "EMBEDDED",
            "{minecraft}-{version}", None, "FORGE", "example-mod",
            "Example Mod", "Description", "Author",
            "https://example.test/mod", "BOTH", None,
        )
        attached = replace(configured, mod_id=4)
        mapping = MavenVersion(
            1, 9, "1.20.1-2.0", "f" * 64, "1.20.1", "2.0",
            "FORGE", "RULE", True, True, 1,
        )
        with (
            patch("api_write.MavenArtifact.new", return_value=configured) as new,
            patch("api_write.MavenCatalog.refresh", return_value=[mapping]) as refresh,
            patch(
                "api_write.ModIntegration.import_project",
                return_value=(SimpleNamespace(id=4), True),
            ) as import_project,
            patch("api_write.MavenArtifact.get", return_value=attached),
        ):
            response = self.client.post(
                "/api/integration/maven/artifact",
                headers=self.headers,
                json={
                    "repository_id": 8,
                    "group_id": "example.group",
                    "artifact_id": "example-mod",
                    "classifier": "all",
                    "slug": "ignored-by-server",
                    "append_repository_to_slug": True,
                    "title": "Example Mod",
                    "description": "Description",
                    "author": "Author",
                    "link": "https://example.test/mod",
                    "side": "BOTH",
                    "modloader": "FORGE",
                    "version_mode": "EMBEDDED",
                    "version_pattern": "{minecraft}-{version}",
                    "redistribution_confirmed": True,
                },
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["artifact"]["mod_id"], 4)
        self.assertEqual(response.get_json()["versions"][0]["minecraft"], "1.20.1")
        refresh.assert_called_once_with(configured)
        import_project.assert_called_once_with(
            MAVEN, "9", 7, target_mod_id=None, can_link_existing=True
        )
        self.assertTrue(new.call_args.kwargs["append_repository_to_slug"])
        self.assertNotIn("slug", new.call_args.kwargs)

    def test_manual_maven_link_uses_selected_mod_and_requires_management(self):
        path = "/api/integration/maven/mod/local_name"
        payload = {
            "repository_id": 8, "group_id": "example.group", "artifact_id": "upstream",
            "redistribution_confirmed": True,
        }
        local = mod_row(name="local_name", side="CLIENT")
        attached = MavenArtifact(
            9, 8, "Repo", "https://maven.example.test/", "example.group", "upstream",
            "", "jar", "MANUAL", "{version}", None, None, "local_name", local["pretty_name"],
            "", "", "", "CLIENT", local["id"],
        )
        with (
            patch("api_write.ApiToken.authenticate", return_value=ApiPrincipal(1, 7, {"mods_manage": True})),
            patch("api_write.WriteApiStore.get_mod", return_value=local),
            patch("api_write.ModIntegration.configure_maven", return_value=(attached, [], False)) as configure,
        ):
            response = self.client.put(path, json=payload)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["artifact"]["slug"], "local_name")
            self.assertEqual(configure.call_args.kwargs["target_mod"], local)
            self.assertTrue(configure.call_args.kwargs["can_link_existing"])
            self.assertEqual(configure.call_args.kwargs["title"], local["pretty_name"])
            self.assertEqual(configure.call_args.kwargs["side"], "CLIENT")
            self.assertEqual(self.client.put(path, json=dict(payload, append_repository_to_slug=True)).status_code, 422)
            local.update(integration_provider=MODRINTH, integration_project_id="EXISTING")
            self.assertEqual(self.client.put(path, json=payload).status_code, 200)
            self.assertEqual(configure.call_args.kwargs["target_mod"], local)
            self.assertEqual(configure.call_count, 2)
            local.update(integration_provider="GITHUB")
            self.assertEqual(self.client.put(path, json=payload).status_code, 409)
            self.assertEqual(configure.call_count, 2)
        with patch("api_write.ApiToken.authenticate", return_value=ApiPrincipal(1, 7, {"mods_create": True})):
            self.assertEqual(self.client.put(path, json=payload).status_code, 403)
            with (
                patch("api_write.MavenRepository.get", return_value=SimpleNamespace(name="CI")),
                patch("models.maven.Database.get_connection") as connect,
                patch("api_write.MavenCatalog.refresh") as refresh,
            ):
                connect.return_value.cursor.return_value.fetchall.return_value = [mod_row()]
                response = self.client.post(
                    "/api/integration/maven/artifact", json=dict(payload, title="Example Mod"),
                )
                self.assertEqual(response.status_code, 403, response.json)
                refresh.assert_not_called()

    def test_maven_versions_use_the_generic_integration_listing_route(self):
        external = ExternalVersion(
            MAVEN, "9", "f" * 64, "1.20.1-2.0", "2.0",
            ("1.20.1",), ("FORGE",), "release", None,
            "example.jar", "https://maven.example.test/example.jar", {}, 0,
        )
        with (
            patch("api_write.WriteApiStore.get_modpack", return_value=modpack_row()),
            patch("api_write.WriteApiStore.get_build", return_value=build_row()),
            patch(
                "api_write.WriteApiStore.get_mod",
                return_value=mod_row(
                    integration_provider=MAVEN,
                    integration_project_id="9",
                ),
            ),
            patch("api_write.Mod.get_by_id", return_value=SimpleNamespace(id=4)),
            patch("api_write.Build.get_by_id", return_value=SimpleNamespace(id=3)),
            patch("api_write.ModIntegration.list_versions", return_value=[external]),
            patch("api_write.Modversion.get_integration_version_ids", return_value=set()),
        ):
            response = self.client.get(
                "/api/modpack/example-pack/1.0/mod/example-mod/integration-versions",
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["versions"][0]["id"], "f" * 64)

    def test_maven_artifact_update_can_enable_loader_direct_downloads(self):
        configured = MavenArtifact(
            9, 8, "Example Maven", "https://maven.example.test/releases/",
            "example.group", "example-mod", "", "jar", "EMBEDDED",
            "{minecraft}-{version}", None, "FORGE", "example-mod",
            "Example Mod", "", "", "", "BOTH", 4,
        )
        enabled = replace(configured, solderpy_loader_direct=True)
        with (
            patch("api_write.MavenArtifact.get", return_value=configured),
            patch(
                "api_write.MavenArtifact.update_rule",
                return_value=configured,
            ) as update_rule,
            patch(
                "api_write.MavenArtifact.update_solderpy_loader_direct",
                return_value=enabled,
            ) as update_direct,
        ):
            response = self.client.put(
                "/api/integration/maven/artifact/9",
                headers=self.headers,
                json={"solderpy_loader_direct": True},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.get_json()["artifact"]["solderpy_loader_direct"]
        )
        update_direct.assert_called_once_with(9, True)
        update_rule.assert_not_called()

    def test_mcil_jar_generation_uses_configured_repository(self):
        with (
            patch("api_write.WriteApiStore.get_mod", return_value=mod_row()),
            patch(
                "api_write.WriteApiStore.get_modversion", return_value=version_row()
            ),
            patch("api_write.Mod.get_by_id", return_value=SimpleNamespace(id=4)),
            patch(
                "api_write.Modversion.get_by_id", return_value=SimpleNamespace(id=5)
            ),
            patch("api_write.MCInstanceJar.create", return_value="b" * 32) as create,
        ):
            response = self.client.post(
                "/api/mod/example-mod/1.0/mcil-jar", headers=self.headers
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["jarmd5"], "b" * 32)
        self.assertEqual(create.call_args.args[2], "https://cdn.example.test/mods/")


class ApiTokenTests(unittest.TestCase):
    def test_authenticate_accepts_sanctum_token_format_and_hashes_secret(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "token_id": 3,
            "token": ApiToken._digest("secret"),
            "user_id": 7,
            "solder_full": 1,
        }
        with patch(
            "models.api_token.Database.get_connection", return_value=connection
        ):
            principal = ApiToken.authenticate("bearer 3|secret")

        self.assertEqual(principal.user_id, 7)
        self.assertTrue(principal.allows("mods_manage"))
        self.assertTrue(principal.can_access_modpack(12))
        self.assertEqual(cursor.execute.call_args_list[0].args[1], (3, TOKENABLE_TYPE))
        connection.commit.assert_called_once_with()

    def test_read_authentication_does_not_write_last_used_timestamp(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "token_id": 3,
            "token": ApiToken._digest("secret"),
            "user_id": 7,
            "solder_full": 0,
            "modpacks": "4,9",
        }
        cursor.fetchall.return_value = []
        with patch(
            "models.api_token.Database.get_connection", return_value=connection
        ):
            principal = ApiToken.authenticate("Bearer 3|secret", touch=False)

        self.assertEqual(principal.accessible_modpack_ids, (4, 9))
        self.assertEqual(len(cursor.execute.call_args_list), 2)
        connection.commit.assert_not_called()

    def test_authenticate_rejects_a_wrong_secret(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "token_id": 3,
            "token": ApiToken._digest("correct"),
            "user_id": 7,
        }
        with patch(
            "models.api_token.Database.get_connection", return_value=connection
        ):
            principal = ApiToken.authenticate("Bearer 3|wrong")

        self.assertIsNone(principal)
        connection.commit.assert_not_called()


class WriteApiPackagingTests(unittest.TestCase):
    def test_production_image_copies_the_write_api_module(self):
        dockerfile = Path(__file__).resolve().parents[1].joinpath("Dockerfile")
        self.assertIn("COPY /api_write.py /app/", dockerfile.read_text())


class WriteApiStoreTests(unittest.TestCase):
    def test_delete_build_cleans_loader_metadata(self):
        connection = Mock()
        cursor = connection.cursor.return_value

        with (
            patch(
                "models.write_api.Database.get_connection",
                return_value=connection,
            ),
            patch("models.write_api.Build.delete_related_rows") as cleanup,
        ):
            WriteApiStore.delete_build(12)

        cleanup.assert_called_once_with(cursor, 12)
        connection.commit.assert_called_once_with()

    def test_delete_modpack_cleans_loader_and_publication_metadata(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = [{"id": 12}]

        with (
            patch(
                "models.write_api.Database.get_connection",
                return_value=connection,
            ),
            patch("models.write_api.Build.delete_related_rows") as build_cleanup,
            patch("models.write_api.Modpack.delete_related_rows") as pack_cleanup,
        ):
            WriteApiStore.delete_modpack(3)

        build_cleanup.assert_called_once_with(cursor, 12)
        pack_cleanup.assert_called_once_with(cursor, 3)
        connection.commit.assert_called_once_with()

    def test_create_modpack_stores_loader_policies_outside_core_table(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.lastrowid = 2
        cursor.fetchone.return_value = modpack_row(
            remove_unlisted_mod_files=True,
            always_hash_files=True,
        )

        with patch(
            "models.write_api.Database.get_connection",
            return_value=connection,
        ):
            row = WriteApiStore.create_modpack(
                {
                    "name": "Example Pack",
                    "slug": "example-pack",
                    "remove_unlisted_mod_files": True,
                    "always_hash_files": True,
                },
                7,
            )

        statements = [call.args[0] for call in cursor.execute.call_args_list]
        core_insert = next(
            statement
            for statement in statements
            if statement.startswith("INSERT INTO modpacks")
        )
        self.assertNotIn("remove_unlisted_mod_files", core_insert)
        self.assertNotIn("always_hash_files", core_insert)
        self.assertTrue(
            any(
                "INSERT INTO modpack_bootstrap_settings" in statement
                for statement in statements
            )
        )
        self.assertTrue(row["remove_unlisted_mod_files"])
        self.assertTrue(row["always_hash_files"])
        connection.commit.assert_called_once_with()

    def test_modpack_policy_update_preserves_an_omitted_policy(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = modpack_row(
            remove_unlisted_mod_files=True,
            always_hash_files=True,
        )

        with patch(
            "models.write_api.Database.get_connection",
            return_value=connection,
        ):
            WriteApiStore.update_modpack(
                modpack_row(remove_unlisted_mod_files=True),
                {"always_hash_files": True},
            )

        settings_call = next(
            call
            for call in cursor.execute.call_args_list
            if "INSERT INTO modpack_bootstrap_settings" in call.args[0]
        )
        self.assertEqual(settings_call.args[1], (2, True, True))
        connection.commit.assert_called_once_with()

    def test_create_mod_stores_disabled_enforcement_policy_separately(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.lastrowid = 4
        cursor.fetchone.return_value = mod_row(
            enforce=False
        )

        with patch(
            "models.write_api.Database.get_connection",
            return_value=connection,
        ):
            row = WriteApiStore.create_mod(
                {
                    "name": "config-pack",
                    "pretty_name": "Config Pack",
                    "enforce": False,
                }
            )

        statements = [call.args[0] for call in cursor.execute.call_args_list]
        mods_insert = next(
            statement
            for statement in statements
            if statement.startswith("INSERT INTO mods")
        )
        self.assertNotIn("enforce", mods_insert)
        self.assertTrue(
            any(
                "INSERT INTO mod_bootstrap_settings" in statement
                for statement in statements
            )
        )
        self.assertFalse(row["enforce"])
        connection.commit.assert_called_once_with()

    def test_create_modversion_writes_override_to_sparse_table(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.lastrowid = 5
        cursor.fetchone.side_effect = [
            None,
            version_row(
                jarmd5="b" * 32,
                jar_url_override="https://downloads.example/mod.jar",
            ),
        ]

        with (
            patch(
                "models.write_api.Database.get_connection",
                return_value=connection,
            ),
            patch.object(
                Modversion, "verify_jar_url_override", return_value=456
            ) as verify,
        ):
            row = WriteApiStore.create_modversion(
                4,
                {
                    "version": "1.0",
                    "md5": "a" * 32,
                    "jarmd5": "b" * 32,
                    "jar_url_override": "https://downloads.example/mod.jar",
                },
            )

        statements = [call.args[0] for call in cursor.execute.call_args_list]
        modversion_insert = next(
            statement
            for statement in statements
            if statement.startswith("INSERT INTO modversions")
        )
        self.assertNotIn("jar_url_override", modversion_insert)
        self.assertTrue(
            any(
                "INSERT INTO modversion_download_overrides" in statement
                for statement in statements
            )
        )
        self.assertEqual(
            row["jar_url_override"], "https://downloads.example/mod.jar"
        )
        verify.assert_called_once_with(
            "https://downloads.example/mod.jar", "b" * 32
        )
        connection.commit.assert_called_once_with()

    def test_create_modversion_does_not_save_an_unverified_override(self):
        with (
            patch.object(
                Modversion,
                "verify_jar_url_override",
                side_effect=ValueError("The override JAR MD5 does not match."),
            ),
            patch("models.write_api.Database.get_connection") as connection,
            self.assertRaisesRegex(ValueError, "does not match"),
        ):
            WriteApiStore.create_modversion(
                4,
                {
                    "version": "1.0",
                    "md5": "a" * 32,
                    "jarmd5": "b" * 32,
                    "jar_url_override": "https://downloads.example/mod.jar",
                },
            )

        connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
