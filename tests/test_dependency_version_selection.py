from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment


configure_test_environment()

from models.integration import ModIntegration  # noqa: E402
from models.maven import MavenVersion  # noqa: E402
from models.modversion import Modversion  # noqa: E402
from tests.test_dependency_controls import release  # noqa: E402
from tests.test_maven import artifact  # noqa: E402


class DependencyVersionSelectionTests(unittest.TestCase):
    def setUp(self):
        self.build = SimpleNamespace(minecraft="1.7.10", modloader="FORGE")
        self.mod = SimpleNamespace(name="lib", pretty_name="Library", modtype="MOD")
        self.provider = Mock()

    def test_unpinned_modrinth_dependency_ignores_late_upload_of_older_version(self):
        older = replace(release("LIB"), version_number="1.9")
        newer = replace(older, version_number="1.10", version_id="NEW")
        self.provider.list_versions.return_value = [
            older, newer, replace(older, version_number="2.0", release_type="beta"),
        ]
        selected = ModIntegration._dependency_release(self.provider, "LIB", None, self.build, self.mod)
        self.assertIs(selected, newer)
        self.provider.list_versions.assert_called_once_with("LIB", "1.7.10", "FORGE")
        self.provider.get_version.assert_not_called()

    def test_pinned_modrinth_dependency_uses_only_the_requested_release(self):
        selected = ModIntegration._dependency_release(self.provider, "LIB", "PIN", self.build, self.mod)
        self.assertIs(selected, self.provider.get_version.return_value)
        self.provider.get_version.assert_called_once_with("LIB", "PIN", "1.7.10", "FORGE")
        self.provider.list_versions.assert_not_called()

    def test_maven_dependency_compares_mapped_versions_for_the_build_loader(self):
        rows = [
            MavenVersion(3, 7, "build-3", "OLD", "1.7.10", "1.9", "FORGE", "MANUAL", True, True, 3),
            MavenVersion(2, 7, "build-2", "ALT", "1.7.10", "3.0", "FABRIC", "MANUAL", True, True, 2),
            MavenVersion(1, 7, "build-1", "NEW", "1.7.10", "1.10", "FORGE", "MANUAL", True, True, 1),
        ]
        sources = {"1.7.10": (artifact(), rows)}
        with patch.object(ModIntegration, "_maven_sources", return_value=sources) as resolve:
            selected = ModIntegration._maven_dependency(self.mod, self.build, "1.7.10", http=None, read_only=True)
        self.assertEqual(selected.version_id, "NEW")
        resolve.assert_called_once_with(self.mod, minecraft="1.7.10", http=None, read_only=True)

    def test_new_local_dependency_prefers_newer_version_in_best_compatibility_group(self):
        cursor = Mock()
        cursor.fetchall.return_value = [
            dict(id=5, version="1.7.10-1.9", mcversion="1.7.10", fallback_rank=0),
            dict(id=4, version="MULTI-1.10", mcversion="MULTI", fallback_rank=0),
            dict(id=3, version="1.7.10-1.8", mcversion="1.7.10", fallback_rank=0),
            dict(id=2, version="1.7.10-2.0", mcversion="1.7.10", fallback_rank=1),
            dict(id=1, version="3.0", mcversion=None, fallback_rank=2),
        ]
        graph = {1: [dict(dependency_mod_id=2, dependency_name="Library")]}
        state = graph, {1}
        self.assertEqual(
            Modversion._add_required_dependencies(cursor, 10, "1.7.10", 1, "FORGE", build_state=state),
            ["Library"],
        )
        self.assertEqual(cursor.execute.call_args.args[1], (4, 10))
        # Resolving the same graph again leaves an installed dependency alone.
        self.assertEqual(
            Modversion._add_required_dependencies(cursor, 10, "1.7.10", 1, "FORGE", build_state=state),
            [],
        )
        cursor.fetchall.assert_called_once_with()

    def test_incomparable_provider_versions_retain_original_order(self):
        first = replace(release("LIB"), version_number="custom-fork")
        self.provider.list_versions.return_value = [first, release("LIB")]
        self.assertIs(ModIntegration._dependency_release(self.provider, "LIB", None, self.build, self.mod), first)
