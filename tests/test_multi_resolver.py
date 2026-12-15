from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from tests.environment import configure_test_environment

configure_test_environment()

from models.build_updates import prepare_build_updates  # noqa: E402
from models.integration import (  # noqa: E402
    MAVEN, MODRINTH, ExternalDependency, ExternalProject, IntegrationError, MavenProvider, ModIntegration,
)
from models.maven import MavenError, MavenVersion  # noqa: E402
from models.mod import Mod  # noqa: E402
from models.mod_integration_settings import ModIntegrationSettings  # noqa: E402
from tests.test_dependency_controls import mod_row, release  # noqa: E402
from tests.test_maven import artifact  # noqa: E402


class MultiSourceTests(unittest.TestCase):
    def stub(self, name, **kwargs):
        return self.enterContext(patch("models.integration." + name, **kwargs))

    def setUp(self):
        self.mod = Mod(
            12, "lib", "", "", "", None, None, "Library", "BOTH", "MOD", "",
            MODRINTH, "LIB", maven_artifact_ids=(7, 8),
        )
        self.artifacts = [
            artifact(id=key, version_mode="FIXED", fixed_minecraft=game, version_pattern="{version}")
            for key, game in ((7, "1.7.10"), (8, "1.12.2"))
        ]
        self.rows = {
            item.id: [MavenVersion(
                item.id, item.id, "2.0", f"maven-{item.id}", item.fixed_minecraft,
                "2.0", "FORGE", "RULE", True, True, 1,
            )] for item in self.artifacts
        }
        self.build = SimpleNamespace(id=2, minecraft="1.7.10", modloader="FORGE")
        self.stub("MavenArtifact.get_all_by_mod_id", return_value=self.artifacts)
        self.stub("MavenVersion.get_all", side_effect=self.rows.__getitem__)
        self.refresh = self.stub("MavenCatalog.refresh", side_effect=lambda a, **kw: self.rows[a.id])
        self.upstream = self.stub("MavenCatalog.upstream_versions", return_value=["2.0"])
        self.providers = self.stub("provider_for_user")
        self.provider = self.providers.return_value
        self.provider.get_project.side_effect = lambda project_id: ExternalProject(
            MODRINTH, project_id, "upstream-lib", "Library", "", "owner", ""
        )
        self.multi = replace(release("LIB"), game_versions=("1.7.10", "1.12.2", "1.20.1"))
        self.provider.list_versions.return_value = [self.multi]
        self.provider.list_all_versions.return_value = [
            replace(release("LIB"), version_id="only-legacy"), self.multi,
        ]
        self.imported = self.stub("Modversion.get_integration_version_ids", return_value=set())
        self.stub("Modversion.get_by_integration", return_value=None)

    def test_library_masks_each_covered_game_before_hiding_imported_releases(self):
        self.imported.return_value = {"maven-7"}
        versions = ModIntegration.list_unimported_versions(self.mod, 1)
        self.assertEqual(
            [(v.provider, v.project_id, v.game_versions) for v in versions],
            [(MAVEN, "8", ("1.12.2",)), (MODRINTH, "LIB", ("1.20.1",))],
        )
        data = versions[0].management_json()
        self.assertEqual((data["provider"], data["project_id"], data["integration_label"]),
                         (MAVEN, "8", "Thorfusion"))
        self.assertEqual(self.multi.game_versions, ("1.7.10", "1.12.2", "1.20.1"))

    def test_build_uses_only_the_matching_repository_and_never_falls_back_by_loader(self):
        self.build.minecraft = "1.12.2"
        selected, = ModIntegration.list_versions(self.mod, self.build, 1)
        self.assertEqual((selected.project_id, selected.version_id), ("8", "maven-8"))
        self.refresh.assert_called_once_with(self.artifacts[1], http=None)
        self.build.modloader = "FABRIC"
        self.assertEqual(ModIntegration.list_versions(self.mod, self.build, 1), [])
        self.rows[8].clear()
        self.assertEqual(ModIntegration.list_versions(self.mod, self.build, 1), [])
        self.providers.assert_not_called()

    def test_read_only_check_reports_maven_and_rejects_modrinth_overrides(self):
        entry = dict(
            name="lib", modid=12, version="1.0", modverid=1, mcversion="1.7.10", versions=[],
            integration_provider=MODRINTH, integration_project_id="LIB",
        )
        self.stub("Mod.get_by_id", return_value=self.mod)

        def check(overrides):
            return prepare_build_updates(
                [entry], self.build, 1, dry_run=True, preview_dependencies=True, resolve_dependencies=True,
                overrides=overrides, upload_folder=None, r2_client=None, r2_bucket=None,
            )

        updates, errors, _, _ = check({})
        self.assertEqual(errors, [])
        self.assertEqual(updates[0]["provider"], MAVEN)
        self.assertEqual(updates[0]["integration_version_id"], "maven-7")
        self.assertNotIn("dependency_preview", updates[0])
        self.upstream.assert_called_once_with(self.artifacts[0], http=None)
        updates, errors, _, _ = check({"lib": {"MOD": None}})
        self.assertFalse(updates)
        self.assertIn("require a Modrinth release", errors[0]["error"])
        entry["maven_artifact_ids"] = (7,)
        updates, errors, _, _ = check({})
        self.assertFalse(updates)
        self.assertIn("linked project changed", errors[0]["error"])
        self.refresh.assert_not_called()
        self.providers.assert_not_called()

    def test_unrelated_fixed_mappings_do_not_require_live_maven_access(self):
        self.build.minecraft = "1.20.1"
        version, = ModIntegration.list_versions(self.mod, self.build, 1)
        self.assertEqual((version.provider, version.game_versions), (MODRINTH, ("1.20.1",)))
        self.provider.get_version.return_value = self.multi
        preview = ModIntegration.preview_for_management(self.mod, "LIBVER", ["1.20.1"], ["FORGE"], 1)
        self.assertEqual(preview["version"]["minecraft"], ["1.20.1"])
        self.refresh.assert_not_called()
        self.upstream.assert_not_called()

    def test_manual_reservations_survive_missing_files_but_inactive_embedded_mappings_do_not(self):
        first = self.artifacts[0]
        first.version_mode = "EMBEDDED"
        first.fixed_minecraft = None
        self.rows[7][0] = replace(self.rows[7][0], mapping_source="MANUAL", available=False)
        self.assertEqual(ModIntegration.list_versions(self.mod, self.build, 1), [])
        self.providers.assert_not_called()
        self.rows[7][0] = replace(self.rows[7][0], mapping_source="RULE")
        version, = ModIntegration.list_versions(self.mod, self.build, 1)
        self.assertEqual(version.provider, MODRINTH)
        self.assertEqual(version.game_versions, ("1.7.10", "1.20.1"))

    def test_refresh_failure_and_mapping_conflicts_never_select_another_source(self):
        self.refresh.side_effect = MavenError("unavailable")
        with self.assertRaisesRegex(IntegrationError, "unavailable"):
            ModIntegration.list_versions(self.mod, self.build, 1)
        self.artifacts[1].fixed_minecraft = "1.7.10"
        with self.assertRaisesRegex(IntegrationError, "Multiple Maven artifacts"):
            ModIntegration.list_versions(self.mod, self.build, 1, read_only=True)
        self.providers.assert_not_called()

    def test_import_routes_to_second_artifact_and_rejects_cross_source_selections(self):
        materialize = self.stub("ModIntegration._materialize")

        def store(version, games, **kwargs):
            return ModIntegration.materialize_for_management(
                self.mod, version, games, ["FORGE"], 1, None, **kwargs
            )

        for version, games in (
            ("LIBVER", ["1.7.10"]), ("LIBVER", ["1.20.1", "1.12.2"]),
            ("maven-8", ["1.7.10"]), ("maven-8", ["1.20.1"]),
        ):
            with self.subTest(version=version, games=games), self.assertRaises(IntegrationError):
                store(version, games)
        with self.assertRaisesRegex(IntegrationError, "require Modrinth"):
            store("maven-8", ["1.12.2"], dependency_overrides={})
        materialize.assert_not_called()
        store("maven-8", ["1.12.2"])
        scoped = materialize.call_args.args[0]
        self.assertEqual((scoped.integration_provider, scoped.integration_project_id), (MAVEN, "8"))
        self.assertEqual((self.mod.integration_provider, self.mod.integration_project_id), (MODRINTH, "LIB"))
        store("LIBVER", ["1.20.1"])
        self.assertIs(materialize.call_args.args[0], self.mod)

    def test_dependency_preview_uses_linked_maven_source_without_writing_or_querying_mr_releases(self):
        self.provider.get_version.return_value = release("ROOT", ExternalDependency("LIB", "LIBVER"))
        self.stub("Mod.get_by_integration", return_value=self.mod)
        preview = ModIntegration.preview_for_management(mod_row(1, "ROOT"), "ROOTVER", "1.7.10", "FORGE", 1)
        self.assertEqual(preview["conflicts"], [])
        entry, = preview["dependencies"]
        self.assertEqual((entry["provider"], entry["maven_artifact_id"], entry["version_id"]),
                         (MAVEN, 7, "maven-7"))
        self.provider.get_version.assert_called_once()
        self.provider.list_versions.assert_not_called()
        self.provider.download.assert_not_called()
        self.refresh.assert_not_called()

    def test_dependency_import_resolves_and_downloads_through_the_linked_maven_provider(self):
        self.mod.integration_settings = ModIntegrationSettings("+lib.jar", {"other": None})
        self.provider.get_version.return_value = release("ROOT", ExternalDependency("LIB", "LIBVER"))
        maven = Mock()
        maven.get_version.return_value = MavenProvider._external_version(self.artifacts[0], self.rows[7][0])
        self.providers.side_effect = lambda name, *a, **kw: {MODRINTH: self.provider, MAVEN: maven}[name]
        self.stub("Mod.get_by_integration", return_value=self.mod)
        self.stub("Modversion.version_exists", return_value=False)
        create = self.stub("Modversion.new", side_effect=lambda mod_id, *a, **kw: SimpleNamespace(id=mod_id))
        edge = self.stub("ModDependency.ensure")

        def download(version, destination):
            Path(destination).write_bytes(b"jar")
            return 3, "a" * 32

        self.provider.download.side_effect = maven.download.side_effect = download
        with tempfile.TemporaryDirectory() as folder:
            ModIntegration.materialize_for_management(
                mod_row(1, "ROOT"), "ROOTVER", "1.7.10", "FORGE", 1, folder,
            )
            package, = Path(folder, "lib").glob("*.zip")
            with zipfile.ZipFile(package) as archive:
                self.assertEqual(archive.namelist(), ["mods/+lib.jar"])
        maven.get_version.assert_called_once_with("7", "maven-7", "1.7.10", "FORGE")
        maven.download.assert_called_once()
        self.provider.get_version.assert_called_once()
        self.provider.download.assert_called_once()
        edge.assert_called_once_with(1, 12)
        metadata = create.call_args_list[0].kwargs
        self.assertEqual(metadata["integration_version_id"], "maven-7")
        self.assertEqual(metadata["download_source"]["provider"], MAVEN)
        self.assertIsNone(metadata["integration_settings"])

    def test_manifest_can_bind_exact_maven_slug_but_not_move_a_linked_project(self):
        linked = self.stub("Mod.get_by_integration", return_value=None)
        existing = self.stub("Mod.get_by_name_api", return_value=self.mod.for_maven(7))
        link = self.stub("Mod.link_integration", return_value=self.mod)
        actual, created = ModIntegration.import_project(
            MODRINTH, "LIB", 1, solder_slug="lib", can_link_existing=True
        )
        self.assertIs(actual, self.mod)
        self.assertFalse(created)
        existing.assert_called_once_with("lib")
        link.assert_called_once()
        linked.return_value = self.mod
        with self.assertRaisesRegex(IntegrationError, "different Solder slug"):
            ModIntegration.import_project(MODRINTH, "LIB", 1, solder_slug="other")
