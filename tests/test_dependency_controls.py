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
        self.declared = stub("ModDependency.get_by_mod_api", return_value=[])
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
        self.linked.side_effect = lambda _, project: mod_row(2, "LIB") if project == "LIB" else None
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
        self.declared.return_value = [{"id": 2, "name": "lib"}]
        for mapping in (None, "gtnh"):
            options = {"dependency_overrides": {"LIB": mapping}}
            self.assertIn('still requires "lib"', self.preview(**options)["conflicts"][0])
            with self.assertRaisesRegex(IntegrationError, "still requires"):
                self.materialize(**options)
        self.assert_no_writes()

    def test_maven_and_github_previews_use_metadata_only(self):
        for provider in (MAVEN, GITHUB):
            self.mod.integration_provider = provider
            self.mod.modtype = "CONFIG" if provider == GITHUB else "MOD"
            self.releases["ROOT"] = replace(release("ROOT"), provider=provider)
            plan = self.preview()
            self.assertEqual(plan["version"]["id"], "ROOTVER")
            self.assertEqual(plan["dependencies"], [])
            self.assert_no_writes()
