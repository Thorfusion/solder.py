from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from tests.environment import configure_test_environment


configure_test_environment()

from models.integration import (  # noqa: E402
    GITHUB,
    MAVEN,
    MODRINTH,
    ExternalDependency,
    ExternalProject,
    ExternalVersion,
    IntegrationError,
    ModIntegration,
)
from models.mod_dependency import DependencyError, ModDependency  # noqa: E402
from models.build_modversion import Build_modversion  # noqa: E402
from models.mod_integration_settings import ModIntegrationSettings  # noqa: E402
from models.modversion import MissingDependencyVersionError, Modversion  # noqa: E402


def release(project, *dependencies):
    return ExternalVersion(
        MODRINTH, project, project + "VER", project, "1.0", ("1.7.10",),
        ("FORGE",), "release", None, "mod.jar",
        "https://cdn.modrinth.com/data/mod.jar", {}, 3, dependencies,
    )


def mod_row(mod_id, project):
    return SimpleNamespace(
        id=mod_id, name=project.lower(), pretty_name=project,
        integration_provider=MODRINTH, integration_project_id=project,
    )


class DependencyControlsTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.mod = mod_row(1, "ROOT")
        self.fork = mod_row(3, "GTNH")
        self.fork.integration_provider = MAVEN
        self.fork.get_versions = Mock(return_value=[
            {"mcversion": "1.7.10", "modloader": "FORGE"}
        ])
        self.releases = {
            "ROOT": release("ROOT", ExternalDependency("LIB")),
            "LIB": release("LIB"),
        }

        def download(version, destination):
            Path(destination).write_bytes(b"jar")
            return 3, hashlib.md5(b"jar", usedforsecurity=False).hexdigest()

        def stub(name, **kwargs):
            return self.enterContext(patch("models.integration." + name, **kwargs))

        self.provider = stub("provider_for_user").return_value
        self.provider.get_project.side_effect = lambda project: ExternalProject(
            self.mod.integration_provider, project, project.lower(), project, "", "owner", ""
        )
        self.provider.get_version.side_effect = lambda project, *_: self.releases[project]
        self.provider.list_versions.side_effect = lambda project, *_: [self.releases[project]]
        self.provider.download.side_effect = download
        self.linked = stub("Mod.get_by_integration", return_value=None)
        stub("Mod.get_by_name_api", side_effect=lambda slug: self.fork if slug == "gtnh" else None)
        self.graph = stub("ModDependency.graph", return_value={})
        self.edge = stub("ModDependency.ensure")
        self.stored = stub("Modversion.get_by_integration", return_value=None)
        stub("Modversion.version_exists", return_value=False)
        self.create = stub("Modversion.new", side_effect=lambda mod_id, *args, **kw: SimpleNamespace(id=mod_id))
        self.import_project = stub("ModIntegration.import_project", return_value=(mod_row(2, "LIB"), True))

    def preview(self, **kwargs):
        return ModIntegration.preview_for_management(
            self.mod, "ROOTVER", ["1.7.10"], ["FORGE"], 7, **kwargs
        )

    def materialize(self, **kwargs):
        return ModIntegration.materialize_for_management(
            self.mod, "ROOTVER", ["1.7.10"], ["FORGE"], 7, self.folder, **kwargs
        )

    def assert_no_writes(self):
        self.assertEqual(list(Path(self.folder).iterdir()), [])
        self.create.assert_not_called()
        self.import_project.assert_not_called()
        self.provider.download.assert_not_called()
        self.edge.assert_not_called()

    def test_disabled_resolution_downloads_only_selected_release(self):
        self.materialize(resolve_dependencies=False)
        self.provider.get_project.assert_called_once_with("ROOT")
        self.provider.list_versions.assert_not_called()
        self.import_project.assert_not_called()
        self.edge.assert_not_called()
        self.assertEqual(self.create.call_args.kwargs["integration_version_id"], "ROOTVER")
        self.assertEqual(self.provider.download.call_count, 1)

    def test_preview_follows_nested_dependencies_and_identifies_stored_versions(self):
        self.releases["LIB"] = release("LIB", ExternalDependency("CHILD", "CHILDVER"))
        self.releases["CHILD"] = release("CHILD")
        self.linked.side_effect = lambda _, project, *, plugin: mod_row(2, "LIB") if project == "LIB" and not plugin else None
        self.stored.side_effect = lambda mod_id, _: mod_id == 2
        plan = self.preview()
        self.assertEqual(plan["dependencies"], [
            {"parent_project_id": "ROOT", "project_id": "LIB", "version_id": "LIBVER",
             "action": "reuse", "mod_slug": "lib"},
            {"parent_project_id": "LIB", "project_id": "CHILD", "version_id": "CHILDVER",
             "action": "import", "mod_slug": "child"},
        ])
        self.assertFalse(plan["already_imported"])
        self.assert_no_writes()

    def test_replacement_and_skip_apply_recursively_without_importing_originals(self):
        self.releases["LIB"] = release(
            "LIB", ExternalDependency("ORIGINAL"), ExternalDependency("MIXIN")
        )
        options = {"dependency_overrides": {"ORIGINAL": "gtnh", "MIXIN": None}}
        self.assertEqual(
            [item["action"] for item in self.preview(**options)["dependencies"]],
            ["import", "replace", "skip"],
        )
        self.assert_no_writes()
        self.materialize(**options)
        self.assertEqual(self.edge.call_args_list, [call(2, 3), call(1, 2)])
        self.assertEqual([c.args[1] for c in self.import_project.call_args_list], ["LIB"])
        self.assertEqual(
            [c.args[0].project_id for c in self.provider.download.call_args_list],
            ["LIB", "ROOT"],
        )

    def test_projectless_pinned_dependency_can_be_replaced_despite_loader_mismatch(self):
        self.releases["ROOT"] = release("ROOT", ExternalDependency(None, "LIBVER"))
        self.provider._exact_version.return_value = replace(self.releases["LIB"], loaders=("FABRIC",))
        plan = self.preview()
        self.assertEqual(plan["dependencies"][0]["action"], "conflict")
        self.assertEqual(plan["dependencies"][0]["project_id"], "LIB")
        self.assertIn("modloader", plan["conflicts"][0])
        self.assert_no_writes()
        self.provider._exact_version.reset_mock()
        self.materialize(dependency_overrides={"LIB": "gtnh"})
        self.edge.assert_called_once_with(1, 3)
        self.provider._exact_version.assert_called_once_with("LIBVER")
        self.import_project.assert_not_called()

    def test_unresolvable_branch_is_reported_before_other_imports(self):
        self.releases["ROOT"] = release(
            "ROOT", ExternalDependency("MIXIN"), ExternalDependency("LIB")
        )
        self.provider.list_versions.side_effect = None
        self.provider.list_versions.return_value = []
        options = {"dependency_overrides": {"MIXIN": None}}
        plan = self.preview(**options)
        self.assertIn("LIB", plan["conflicts"][0])
        with self.assertRaisesRegex(IntegrationError, "no compatible Modrinth version"):
            self.materialize(**options)
        self.assert_no_writes()

    def test_replacement_cannot_refer_to_parent(self):
        self.fork.id = self.mod.id
        with self.assertRaisesRegex(IntegrationError, "dependency cycle"):
            self.materialize(dependency_overrides={"LIB": "gtnh"})
        self.assert_no_writes()

    def test_preview_identifies_project_even_when_local_slug_belongs_to_maven(self):
        self.provider.get_project.side_effect = lambda project: ExternalProject(
            MODRINTH, project, "gtnh" if project == "LIB" else "root",
            project, "", "owner", ""
        )
        plan = self.preview()
        self.assertEqual(plan["dependencies"][0]["project_id"], "LIB")
        self.assertEqual(plan["dependencies"][0]["action"], "conflict")
        self.assertIn("gtnh", plan["conflicts"][0])
        self.assert_no_writes()

    def test_rejects_bad_overrides_before_writes(self):
        for overrides, error in [
            ({"LIBRARY": None}, "Unknown dependency project"),
            ({"LIB": "unknown"}, "Unknown local dependency"),
            ({"LIB": ""}, "local mod slugs"),
        ]:
            with self.subTest(overrides=overrides), self.assertRaisesRegex(IntegrationError, error):
                self.materialize(dependency_overrides=overrides)
        self.fork.get_versions.return_value = [{"mcversion": "1.7.10", "modloader": "FABRIC"}]
        with self.assertRaisesRegex(IntegrationError, "No compatible local version"):
            self.materialize(dependency_overrides={"LIB": "gtnh"})
        self.assert_no_writes()

    def test_saved_original_is_reported_and_never_silently_overridden(self):
        self.linked.return_value = mod_row(2, "LIB")
        self.graph.return_value = {1: [dict(dependency_mod_id=2, name="lib",
            integration_provider=MODRINTH, integration_project_id="LIB")]}
        for mapping in (None, "gtnh"):
            options = {"dependency_overrides": {"LIB": mapping}}
            self.assertIn('still requires "lib"', self.preview(**options)["conflicts"][0])
            with self.assertRaisesRegex(IntegrationError, "still requires"):
                self.materialize(**options)
        self.assert_no_writes()

    def test_transitive_original_is_blocked_for_preview_apply_and_assignment(self):
        # A -> B -> original is just as dangerous as A -> original.
        self.graph.return_value = {
            1: [dict(dependency_mod_id=3, name="gtnh", dependency_overrides='{"LIB": null}')],
            3: [dict(dependency_mod_id=2, name="lib", integration_provider=MODRINTH,
                     integration_project_id="LIB")],
        }
        for replacement in (None, "gtnh"):
            options = {"dependency_overrides": {"LIB": replacement}}
            self.assertIn('still requires "lib"', self.preview(**options)["conflicts"][0])
            with self.assertRaisesRegex(IntegrationError, 'still requires "lib"'):
                self.materialize(**options)
        cursor = Mock()
        cursor.fetchall.return_value = [{"mod_id": 1}]
        with self.assertRaisesRegex(DependencyError, 'still requires "lib"'):
            Modversion._add_required_dependencies(cursor, 11, "1.7.10", 1, "FORGE")
        self.assert_no_writes()

    def test_replacement_with_a_saved_dependency_on_the_original_is_blocked(self):
        self.graph.return_value = {3: [dict(dependency_mod_id=2, name="lib",
            integration_provider=MODRINTH, integration_project_id="LIB")]}
        with self.assertRaisesRegex(IntegrationError, 'still requires "lib"'):
            self.materialize(dependency_overrides={"LIB": "gtnh"})
        self.assert_no_writes()

    def test_preview_warns_if_changing_an_override_keeps_a_required_fork(self):
        self.mod.integration_settings = ModIntegrationSettings(dependency_overrides={"LIB": "gtnh"})
        self.graph.return_value = {
            1: [dict(dependency_mod_id=4, name="middle")],
            4: [dict(dependency_mod_id=3, name="gtnh", integration_provider=MAVEN)],
        }
        for overrides in ({"LIB": None}, {}):
            plan = self.preview(dependency_overrides=overrides)
            self.assertEqual(plan["conflicts"], [])
            self.assertIn('"gtnh" is still required', plan["warnings"][0])
        self.assertFalse(self.preview(dependency_overrides={"LIB": "gtnh"}).get("warnings"))
        self.graph.return_value = {}
        self.assertFalse(self.preview(dependency_overrides={"LIB": None}).get("warnings"))
        self.assert_no_writes()

    def test_independent_build_update_uses_only_active_ancestors_rules(self):
        self.releases["ROOT"] = release("ROOT", ExternalDependency("LIB"), ExternalDependency("MIXIN"))
        self.graph.return_value = {
            6: [dict(dependency_mod_id=5, dependency_overrides='{"LIB":"gtnh", "MIXIN":null}')],
            5: [dict(dependency_mod_id=1)],
            9: [dict(dependency_mod_id=1, dependency_overrides='{"LIB":"other"}')],
        }
        with patch("models.mod_dependency.transaction") as transaction:
            cursor = transaction.return_value.__enter__.return_value
            cursor.fetchall.return_value = [{"mod_id": 6}]
            ModIntegration.materialize(
                self.mod, SimpleNamespace(id=22, minecraft="1.7.10", modloader="FORGE"),
                "ROOTVER", 7, self.folder,
            )
            self.assertEqual(cursor.execute.call_args.args[1], (22,))
            cursor.fetchall.return_value = []
            self.assertEqual(ModDependency.inherited_for_build(23), {})
        self.edge.assert_called_once_with(1, 3)
        self.import_project.assert_not_called()
        self.assertIsNone(self.create.call_args.kwargs["integration_settings"])
        self.graph.assert_called_once()

    def test_conflicting_active_parents_are_rejected_before_installing_a_fork(self):
        with self.assertRaisesRegex(IntegrationError, "Conflicting dependency overrides"):
            ModIntegration.materialize(
                self.mod, SimpleNamespace(id=22, minecraft="1.7.10", modloader="FORGE"),
                "ROOTVER", 7, self.folder, _build_rules={1: {"LIB": {"gtnh", None}}},
            )
        self.assert_no_writes()

    def test_unchanged_parent_protects_against_a_newly_saved_original(self):
        self.graph.return_value = {
            6: [dict(dependency_mod_id=1, dependency_overrides='{"LIB":"gtnh"}')],
            1: [dict(dependency_mod_id=2, name="lib", integration_provider=MODRINTH,
                     integration_project_id="LIB", dependency_name="Library")],
        }
        cursor = Mock()
        cursor.fetchall.return_value = [{"mod_id": 6}, {"mod_id": 1}]
        with self.assertRaisesRegex(DependencyError, 'still requires "lib"'):
            Modversion._add_required_dependencies(cursor, 22, "1.7.10", 1, "FORGE")
        self.assertFalse(any("INSERT INTO" in item.args[0] for item in cursor.execute.call_args_list))

    def test_update_all_resolves_shared_library_once(self):
        conn = Mock()
        cursor = conn.cursor.return_value
        cursor.fetchall.side_effect = [
            [dict(membership_id=i, mod_id=i, current_version_id=i, replacement_version_id=i+10,
                  build_minecraft="1.7.10", build_modloader="FORGE") for i in (1, 2)],
            [{"mod_id": 1}, {"mod_id": 2}],
            [{"id": 13}],
        ]
        self.graph.return_value = {
            i: [dict(dependency_mod_id=3, dependency_name="Shared")] for i in (1, 2)
        }
        with patch("models.build_modversion.Database.get_connection", return_value=conn):
            count = Build_modversion.update_all_compatible(22, {1: 11, 2: 12}, expected_versions={1: 1, 2: 2})
            self.assertEqual(count, 2)
        self.graph.assert_called_once_with(cursor)
        inserts = [c.args[1] for c in cursor.execute.call_args_list if "INSERT INTO" in c.args[0]]
        self.assertEqual(inserts, [(13, 22)])

    def test_dropdown_replacement_checks_membership_and_rolls_back_missing_dependency(self):
        conn = Mock()
        cursor = conn.cursor.return_value
        selected = dict(mod_id=1, current_mod_id=1, minecraft="1.7.10", build_modloader="FORGE",
                        version="1.7.10-2", mcversion="1.7.10", modloader="FORGE", modtype="MOD")
        self.graph.return_value = {1: [dict(dependency_mod_id=2, dependency_name="Library")]}
        cursor.fetchone.side_effect = [None, selected]
        cursor.fetchall.side_effect = [[{"mod_id": 1}], []]
        with patch("models.modversion.Database.get_connection", return_value=conn):
            with self.assertRaisesRegex(ValueError, "no longer exists"):
                Modversion.update_modversion_in_build(10, 11, 22)
            self.assertIn("JOIN build_modversion", cursor.execute.call_args.args[0])
            self.assertIn("FOR UPDATE", cursor.execute.call_args.args[0])
            with self.assertRaisesRegex(MissingDependencyVersionError, "Library"):
                Modversion.update_modversion_in_build(10, 11, 22)
        self.assertEqual(conn.rollback.call_count, 2)
        conn.commit.assert_not_called()

    def test_existing_release_preview_and_apply_both_reuse_without_fetching(self):
        self.stored.return_value = SimpleNamespace(id=7, version="1.7.10-1.0",
                                                    installed_jar_filename="+custom.jar")
        plan = self.preview()
        self.assertTrue(plan["already_imported"])
        self.assertEqual(plan["installed_jar_filename"], "+custom.jar")
        self.assertEqual(plan["dependencies"], [])
        self.assertFalse(self.materialize().created)
        self.provider.get_project.assert_not_called()
        self.assert_no_writes()

    def test_updated_release_inherits_the_saved_rules_and_filename(self):
        options = {"LIB": "gtnh", "MIXIN": None}
        self.releases["ROOT"] = release("ROOT", ExternalDependency("LIB"), ExternalDependency("MIXIN"))
        self.materialize(dependency_overrides=options, installed_jar_filename="+first.jar")
        settings = self.create.call_args.kwargs["integration_settings"]
        self.assertEqual(settings, ModIntegrationSettings("+first.jar", options))
        self.mod.integration_settings = settings
        self.releases["ROOT"] = replace(self.releases["ROOT"], version_number="2", version_id="SECOND")
        # Update All calls materialize with a build and no explicit settings.
        ModIntegration.materialize(
            self.mod, SimpleNamespace(minecraft="1.7.10", modloader="FORGE"), "SECOND", 7, self.folder
        )
        self.assertEqual(self.create.call_args.kwargs["installed_jar_filename"], "+first.jar")
        self.assertEqual(self.edge.call_args_list, [call(1, 3), call(1, 3)])
        self.import_project.assert_not_called()

    def test_saved_rules_tolerate_an_upstream_dependency_disappearing(self):
        self.mod.integration_settings = ModIntegrationSettings("+first.jar", {"LIB": None, "OLD": None})
        self.assertEqual(self.preview()["dependencies"][0]["action"], "skip")
        self.materialize()
        self.import_project.assert_not_called()

    def test_saved_rules_apply_when_a_mod_is_upgraded_as_a_dependency(self):
        child = mod_row(2, "LIB")
        child.integration_settings = ModIntegrationSettings("+lib.jar", {"ORIGINAL": None})
        self.linked.return_value = child
        self.import_project.return_value = (child, False)
        self.releases["LIB"] = release("LIB", ExternalDependency("ORIGINAL"))
        self.assertEqual([d["action"] for d in self.preview()["dependencies"]], ["import", "skip"])
        self.materialize()
        self.assertEqual(self.create.call_args_list[0].kwargs["installed_jar_filename"], "+lib.jar")
        self.import_project.assert_called_once()
        self.edge.assert_called_once_with(1, 2)

    def test_explicit_reset_uses_default_name_and_removes_saved_exclusions(self):
        self.mod.integration_settings = ModIntegrationSettings("+first.jar", {"LIB": None})
        self.materialize(installed_jar_filename="", dependency_overrides={})
        self.assertIsNone(self.create.call_args.kwargs["installed_jar_filename"])
        self.assertEqual(self.create.call_args.kwargs["integration_settings"], ModIntegrationSettings())
        self.import_project.assert_called_once()

    def test_maven_and_github_previews_use_metadata_only(self):
        for provider in (MAVEN, GITHUB):
            self.mod.integration_provider = provider
            self.mod.modtype = "CONFIG" if provider == GITHUB else "MOD"
            self.releases["ROOT"] = replace(release("ROOT"), provider=provider)
            plan = self.preview()
            self.assertEqual(plan["version"]["id"], "ROOTVER")
            self.assertEqual(plan["dependencies"], [])
            self.assert_no_writes()
