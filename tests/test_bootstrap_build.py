"""Shared bootstrap assembly used by API responses and local pack exports."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment

configure_test_environment()

from models.bootstrap_manifest import BootstrapManifest, BootstrapManifestError
from models.advanced_optional import AdvancedOptionalItem
from tests.test_bootstrap_manifest import build, group, modpack, package


class BootstrapBuildTests(unittest.TestCase):
    def setUp(self):
        self.groups = patch(
            "models.advanced_optional.AdvancedOptional.get_active_groups",
            return_value=[],
        ).start()
        self.dependencies = patch(
            "models.mod_dependency.ModDependency.get_for_build_api",
            return_value={},
        ).start()
        self.overrides = patch(
            "models.platform_export_override.PlatformExportOverride.get_enabled",
            return_value=[],
        ).start()
        self.technic = patch(
            "models.technic_solderpy_loader.TechnicSolderPyLoader.get_active",
            return_value=None,
        ).start()
        patch(
            "models.database.Database.get_connection",
            side_effect=AssertionError("Unexpected database access"),
        ).start()
        self.addCleanup(patch.stopall)

    def render(self, packages, **options):
        selected_build = build(5, "2.0")
        selected_build.get_modversions_api = Mock(return_value=packages)
        manifest = BootstrapManifest.for_build(
            modpack(), selected_build, "https://cdn.example.test/mods/",
            **options,
        )
        selected_build.get_modversions_api.assert_called_once_with(
            target=options.get("target", "client"),
            include_optional=True,
            include_excluded=True,
            include_download_overrides=True,
            include_download_sources=True,
        )
        self.groups.assert_called_once_with(5)
        self.dependencies.assert_called_once_with(5)
        return manifest

    @staticmethod
    def native(identifier, membership_id, slug, state=0):
        result = package(identifier, membership_id, slug, state)
        result.integration_provider = "MODRINTH"
        result.integration_project_id = "project-" + slug
        result.integration_version_id = "version-" + slug
        return result

    def test_exact_export_ownership_keeps_complete_graph_and_group_rules(self):
        dependent = package(1, 11, "dependent")
        native = self.native(2, 12, "native")
        grouped = self.native(3, 13, "graphics", state=2)
        loader = package(4, 14, "loader")
        loader.modtype = "BOOTSTRAP"
        forge = package(5, 15, "forge")
        forge.modtype = "LAUNCHER"
        self.groups.return_value = [group(6, 13)]
        self.dependencies.return_value = {1: [{"id": 2, "name": "native"}]}

        manifest = self.render(
            [dependent, native, grouped, loader, forge],
            platform="curseforge", target="server",
            launcher_memberships=[12, 13, 14, 15],
        )

        entries = {item["name"]: item for item in manifest["packages"]}
        self.assertEqual(
            {name: item["install_owner"] for name, item in entries.items()},
            {"dependent": "loader", "native": "launcher", "graphics": "loader",
             "loader": "ignored", "forge": "ignored"},
        )
        dependency = entries["dependent"]["dependencies"][0]
        self.assertTrue(dependency["present"])
        self.assertEqual(dependency["membership_id"], 12)
        self.assertEqual(manifest["target"], "server")
        self.assertEqual(manifest["groups"][0]["key"], "Graphics")
        self.assertNotIn("signature", manifest)
        self.overrides.assert_not_called()
        self.technic.assert_not_called()

    def test_empty_export_ownership_does_not_infer_native_modrinth_files(self):
        manifest = self.render(
            [self.native(1, 11, "missing-native")],
            platform="modrinth", launcher_memberships=[],
        )

        self.assertEqual(manifest["packages"][0]["install_owner"], "loader")
        self.assertEqual(manifest["selection_policy"]["required_memberships"], [11])

    def test_first_technic_zip_uses_optional_state_before_configuration_is_committed(self):
        choices = group(1, 11)
        choices.items = [
            AdvancedOptionalItem(1, 1, 11, True, 0, 0),
            AdvancedOptionalItem(2, 1, 12, False, 1, 2),
        ]
        self.groups.return_value = [choices]
        manifest = self.render(
            [package(1, 11, "grouped"), package(2, 12, "excluded", 2),
             package(3, 13, "listed"), package(4, 14, "required")],
            platform="technic", technic_native=True, technic_choices={11, 12, 13},
        )
        self.assertEqual([p["selection"]["state"] for p in manifest["packages"]], [1, 2, 1, 0])
        self.assertEqual([item["state"] for item in manifest["groups"][0]["choices"]], [1, 2])
        self.assertEqual([p["install_owner"] for p in manifest["packages"]],
                         ["loader", "loader", "loader", "launcher"])
        self.assertEqual(manifest["selection_policy"]["required_memberships"], [])

    def test_launcher_owned_mod_needs_raw_jar_hash_for_loader_verification(self):
        native = self.native(1, 11, "unverified")
        native.jarmd5 = None
        with self.assertRaisesRegex(BootstrapManifestError, "raw JAR MD5"):
            self.render([native], platform="modrinth", launcher_memberships=[11])

    def test_technic_zip_fallback_needs_valid_archive_metadata(self):
        bundle = package(1, 11, "bundle")
        bundle.jarmd5 = None
        bundle.md5 = "0"
        with self.assertRaisesRegex(BootstrapManifestError, "Solder ZIP MD5"):
            self.render([bundle], platform="technic", technic_native=True)

    def test_technic_zip_fallback_keeps_known_archive_collision_checks(self):
        native = package(1, 11, "native")
        native.archive_jar_path = "shared.jar"
        bundle = package(2, 12, "bundle")
        bundle.jarmd5 = None
        bundle.archive_jar_path = "SHARED.jar"
        with self.assertRaisesRegex(BootstrapManifestError, "installed JAR filename"):
            self.render([native, bundle], platform="technic", technic_native=True)

    def test_api_keeps_existing_modrinth_ownership_inference(self):
        manifest = self.render(
            [self.native(1, 11, "required"), self.native(2, 12, "optional", 1),
             self.native(3, 13, "excluded", 2)],
            platform="modrinth",
        )

        self.assertEqual(
            [item["install_owner"] for item in manifest["packages"]],
            ["launcher", "launcher", "loader"],
        )

    def test_curseforge_sync_keeps_an_unlinked_version_with_the_loader(self):
        self.overrides.return_value = [SimpleNamespace(modrinth_project_id="project-mapped")]
        selected = self.native(1, 11, "mapped")
        selected.integration_version_id = None
        manifest = self.render([selected], platform="curseforge")
        self.assertEqual(manifest["packages"][0]["install_owner"], "loader")

    def test_loader_rejects_collisions_with_another_jar_and_its_own_runtime(self):
        selected = package(1, 11, "helper")
        selected.installed_jar_filename = "MOD-1.0.jar"
        with self.assertRaisesRegex(BootstrapManifestError, "installed JAR filename"):
            self.render([selected, package(2, 12, "mod")])
        selected.installed_jar_filename = "!SolderPy-Loader.jar"
        with self.assertRaisesRegex(BootstrapManifestError, "installed JAR filename"):
            self.render([selected])

    def test_exactly_one_choices_can_share_an_install_path(self):
        selected = package(1, 11, "helper", 2)
        selected.installed_jar_filename = "MOD-1.0.jar"
        options = group(1, 11)
        options.items.append(group(1, 12).items[0])
        self.groups.return_value = [options]
        manifest = self.render([selected, package(2, 12, "mod", 2)])
        self.assertEqual(len(manifest["packages"]), 2)

    def test_technic_client_configuration_does_not_own_server_packages(self):
        self.technic.return_value = SimpleNamespace(delivery_mode="TECHNIC")
        manifest = self.render([package(1, 11, "server-mod")], platform="technic", target="server")
        self.technic.assert_not_called()
        self.assertEqual(manifest["packages"][0]["install_owner"], "loader")
        self.assertEqual(manifest["selection_policy"]["required_memberships"], [11])

    def test_explicit_ownership_bypasses_technic_inference(self):
        self.technic.return_value = SimpleNamespace(delivery_mode="TECHNIC")
        manifest = self.render([package(1, 11, "mod")], platform="technic", ownership_mode="explicit")
        self.technic.assert_not_called()
        self.assertEqual(manifest["selection_policy"]["default_memberships"], [11])

    def test_technic_native_and_loader_installs_share_the_same_directory(self):
        optional = package(1, 11, "helper", 1)
        optional.installed_jar_filename = "ORIGINAL.jar"
        native = package(2, 12, "mod")
        native.archive_jar_path = "original.jar"
        with self.assertRaisesRegex(BootstrapManifestError, "installed JAR filename"):
            self.render([optional, native], platform="technic", technic_native=True)

    def test_technic_native_unknown_zip_path_does_not_reserve_raw_jar_name(self):
        optional = package(1, 11, "helper", 1)
        optional.installed_jar_filename = "MOD-1.0.jar"
        self.render([optional, package(2, 12, "mod")], platform="technic", technic_native=True)

    def test_api_keeps_existing_curseforge_mapping_inference(self):
        self.overrides.return_value = [
            SimpleNamespace(modrinth_project_id="project-mapped")
        ]
        manifest = self.render(
            [self.native(1, 11, "mapped", 2), self.native(2, 12, "unmapped")],
            platform="curseforge",
        )

        self.assertEqual(
            [item["install_owner"] for item in manifest["packages"]],
            ["launcher", "loader"],
        )
        self.overrides.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
