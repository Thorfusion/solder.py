import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from tests.environment import configure_test_environment


configure_test_environment()

from models.integration import (  # noqa: E402
    MODRINTH,
    IntegrationError,
    ModIntegration,
    ModrinthProvider,
)
from models.integration_manifest import IntegrationManifest, IntegrationManifestError  # noqa: E402


def release(project, loader):
    return {
        "project_id": project, "id": project + loader, "version_number": "1.0",
        "game_versions": ["1.21.1"], "loaders": [loader],
        "date_published": "2025-01-02T00:00:00Z" if loader == "forge" else "2025-01-01T00:00:00Z",
        "files": [{"filename": "upstream.jar", "url": "https://cdn.modrinth.com/data/upstream.jar"}],
    }


class PluginIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.responses = {}
        for project in ("ROOT", "LIB"):
            path = f"/project/{project}"
            self.responses[path] = {
                "id": project, "project_type": "mod", "slug": project.lower(),
                "title": project, "loaders": ["forge", "paper"],
            }
            self.responses[path + "/members"] = [{"user": {"username": "Owner"}}]
            releases = [release(project, loader) for loader in ("forge", "paper")]
            self.responses[path + "/version"] = releases
            for version in releases:
                self.responses["/version/" + version["id"]] = version

        self.provider = ModrinthProvider(http=Mock())
        self.provider._request_json = Mock(side_effect=lambda path, **kw: self.responses[path])
        self.provider.download = Mock()

        def stub(name, result=None):
            return self.enterContext(patch("models.integration." + name, return_value=result))

        stub("provider_for_user", self.provider)
        stub("Mod.get_by_name_api")
        self.linked = stub("Mod.get_by_integration")
        self.new_mod = stub("Mod.new", SimpleNamespace(id=3))
        stub("Modversion.get_by_integration")
        stub("Modversion.get_integration_version_ids", set())
        stub("Modversion.version_exists", False)
        self.new_version = stub("Modversion.new", SimpleNamespace(id=42))
        self.mod = SimpleNamespace(
            id=1, name="root", modtype="MOD", integration_provider=MODRINTH, integration_project_id="ROOT"
        )
        self.plugin = SimpleNamespace(
            id=2, name="root-plugin", modtype="PLUGIN", integration_provider=MODRINTH, integration_project_id="ROOT"
        )
        self.build = SimpleNamespace(minecraft="1.21.1", modloader="FORGE")

    def test_plugin_search_returns_server_variant_of_mixed_project(self):
        self.responses["/search"] = {"hits": [self.responses["/project/ROOT"]]}
        (result,) = self.provider.search("root", modtype="PLUGIN")
        params = self.provider._request_json.call_args.kwargs["params"]
        self.assertEqual(json.loads(params["facets"]), [["project_type:plugin"]])
        self.assertEqual((result.modtype, result.side), ("PLUGIN", "SERVER"))

    def test_modrinth_v2_plugin_only_project_imports_as_server_plugin(self):
        self.responses["/project/ROOT"]["loaders"] = ["bukkit", "paper", "spigot"]
        project = self.provider.get_project("https://modrinth.com/plugin/ROOT")
        self.assertEqual((project.modtype, project.side), ("PLUGIN", "SERVER"))
        self.assertEqual(project.link, "https://modrinth.com/plugin/root")
        ModIntegration.import_project(MODRINTH, "ROOT", 7)
        self.assertEqual(self.new_mod.call_args.args[5:7], ("SERVER", "PLUGIN"))

    def test_mod_only_project_cannot_be_imported_as_plugin(self):
        self.responses["/project/ROOT"]["loaders"] = ["forge", "fabric"]
        with self.assertRaisesRegex(IntegrationError, "plugin"):
            ModIntegration.import_project(MODRINTH, "ROOT", 7, metadata={"modtype": "PLUGIN"})
        self.new_mod.assert_not_called()

    def test_mixed_project_can_add_plugin_when_mod_is_already_linked(self):
        self.linked.side_effect = lambda *args, plugin=False: None if plugin else self.mod
        _, created = ModIntegration.import_project(MODRINTH, "ROOT", 7, metadata={"modtype": "PLUGIN"})
        self.assertTrue(created)
        self.assertEqual(self.new_mod.call_args.args[0], "root-plugin")
        self.assertEqual(self.new_mod.call_args.args[5:7], ("SERVER", "PLUGIN"))

    def test_manual_plugin_link_keeps_existing_entry_and_uses_server_variant(self):
        local = SimpleNamespace(id=7, modtype="PLUGIN", integration_provider=None, integration_project_id=None)
        with (
            patch.object(ModrinthProvider, "_request_json", self.provider._request_json),
            patch("models.integration.Mod.link_integration", return_value=local) as link,
        ):
            linked, project = ModIntegration.link_existing(local, MODRINTH, "https://modrinth.com/plugin/ROOT", 7)
        self.assertIs(linked, local)
        self.assertEqual(project.modtype, "PLUGIN")
        link.assert_called_once_with(7, MODRINTH, "ROOT", side="SERVER", expected_modtype="PLUGIN")
        self.new_mod.assert_not_called()

    def test_mixed_project_filters_library_and_forge_build_versions_by_package_type(self):
        for entry, expected in ((self.mod, "ROOTforge"), (self.plugin, "ROOTpaper")):
            with self.subTest(entry=entry.modtype):
                library = ModIntegration.list_unimported_versions(entry, 7)
                build = ModIntegration.list_versions(entry, self.build, 7)
                self.assertEqual([v.version_id for v in library], [expected])
                self.assertEqual([v.version_id for v in build], [expected])

    def test_direct_release_id_cannot_bypass_package_type_check(self):
        for entry, version_id in ((self.mod, "ROOTpaper"), (self.plugin, "ROOTforge")):
            with self.subTest(entry=entry.modtype), self.assertRaisesRegex(IntegrationError, "package type"):
                ModIntegration.materialize_for_management(entry, version_id, ["1.21.1"], [], 7, None)
        self.provider.download.assert_not_called()
        self.new_version.assert_not_called()

    def test_force_link_cannot_bind_plugin_to_forge_release(self):
        forge = self.provider.get_version("ROOT", "ROOTforge", "1.21.1")
        with (
            patch.object(ModrinthProvider, "match_existing_jar", return_value=(forge, True)),
            self.assertRaisesRegex(IntegrationError, "package type"),
        ):
            ModIntegration.verify_version_link(vars(self.plugin), {}, "ROOTforge", Mock(), force=True)

    def test_paper_plugin_on_forge_build_keeps_installed_name_without_filtering_build_loader(self):
        def download(version, path):
            path.write_bytes(b"jar")
            return 3, hashlib.md5(b"jar", usedforsecurity=False).hexdigest()

        self.provider.download.side_effect = download
        with tempfile.TemporaryDirectory() as folder:
            ModIntegration.materialize(
                self.plugin, self.build, "ROOTpaper", 7, folder, installed_jar_filename="Root.jar"
            )
            package = Path(folder, "root-plugin", "root-plugin-1.21.1-1.0.zip")
            with zipfile.ZipFile(package) as archive:
                self.assertEqual(archive.namelist(), ["plugins/Root.jar"])
                self.assertEqual(archive.read("plugins/Root.jar"), package.with_suffix(".jar").read_bytes())
        self.assertIsNone(self.new_version.call_args.kwargs["modloader"])
        self.assertEqual(self.new_version.call_args.kwargs["archive_jar_path"], "Root.jar")

    def test_preview_chooses_plugin_dependency_from_mixed_project_without_writes(self):
        self.responses["/version/ROOTpaper"]["dependencies"] = [
            {"dependency_type": "required", "project_id": "LIB"}
        ]
        plan = ModIntegration.preview_for_management(self.plugin, "ROOTpaper", ["1.21.1"], [], 7)
        self.assertEqual(plan["conflicts"], [])
        self.assertEqual(plan["dependencies"], [
            {"parent_project_id": "ROOT", "project_id": "LIB", "version_id": "LIBpaper",
             "action": "import", "mod_slug": "lib-plugin"},
        ])
        self.new_mod.assert_not_called()
        self.new_version.assert_not_called()
        self.provider.download.assert_not_called()

    def test_preview_reports_pinned_mod_release_as_plugin_dependency_conflict(self):
        for project in ("LIB", None):
            with self.subTest(project=project):
                self.responses["/version/ROOTpaper"]["dependencies"] = [
                    {"dependency_type": "required", "project_id": project, "version_id": "LIBforge"}
                ]
                plan = ModIntegration.preview_for_management(self.plugin, "ROOTpaper", ["1.21.1"], [], 7)
                self.assertEqual(plan["dependencies"][0]["action"], "conflict")
                self.assertIn("LIB", plan["conflicts"][0])
        self.provider.download.assert_not_called()

    def test_manifest_round_trip_keeps_both_variants_and_custom_plugin_slug(self):
        connection = Mock()
        row = dict(integration_provider=MODRINTH, integration_project_id="ROOT")
        connection.cursor.return_value.fetchall.return_value = [
            dict(row, name="root", modtype="MOD", side="BOTH"),
            dict(row, name="local-plugin", modtype="PLUGIN", side="SERVER", integration_provider="MODRINTH_PLUGIN"),
        ]
        with patch("models.integration_manifest.Database.get_connection", return_value=connection):
            manifest = IntegrationManifest.parse(IntegrationManifest.from_database().render())
        result = manifest.import_all(7)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.created, 2)
        self.assertEqual(
            [(c.args[0], c.args[6]) for c in self.new_mod.call_args_list],
            [("root", "MOD"), ("local-plugin", "PLUGIN")],
        )

    def test_manifest_disallows_maven_plugins(self):
        with self.assertRaisesRegex(IntegrationManifestError, "Modrinth"):
            IntegrationManifest.from_payload({
                "format": "solder.py-integration-manifest", "version": 1,
                "mods": [{"provider": "MAVEN", "modtype": "PLUGIN"}],
            })
