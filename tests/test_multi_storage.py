"""Storage and concurrency checks for Minecraft-specific Maven links."""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment

configure_test_environment()

from models.database import Database  # noqa: E402
from models.maven import (  # noqa: E402
    MavenArtifact, MavenConflict, MavenLinkPermissionError, MavenRepository, MavenVersion,
)
from models.mod import Mod  # noqa: E402
from models.mod_integration_settings import IntegrationChangedError, ModIntegrationSettings  # noqa: E402
from tests.test_maven import artifact  # noqa: E402


class MultiStorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = Mock()
        self.cur = self.conn.cursor.return_value
        self.enterContext(patch.object(Database, "get_connection", return_value=self.conn))
        self.artifact = MavenArtifact(**vars(artifact()))
        self.owner = dict(
            id=12, name=self.artifact.slug, modtype="MOD", integration_provider="MODRINTH",
            integration_project_id="PROJECT",
        )

    def test_migration_replaces_only_the_unique_mod_index_and_guards_old_links(self):
        ddl = Database.MAVEN_ARTIFACTS_TABLE_SQL
        self.assertIn("UNIQUE KEY uq_maven_artifact_coordinates", ddl)
        self.assertIn("INDEX idx_maven_artifact_mod (mod_id)", ddl)
        self.assertNotIn("uq_maven_artifact_mod", ddl)
        self.cur.fetchall.return_value = [("uq_maven_artifact_mod",)]
        Database.repair_maven_associations(self.cur)
        statements = [call.args[0] for call in self.cur.execute.call_args_list]
        self.assertIn("ADD INDEX idx_maven_artifact_mod (mod_id)", statements[1])
        self.assertIn("DROP INDEX uq_maven_artifact_mod", statements[2])
        self.assertIn("a.mod_id IS NULL AND other.id IS NULL", statements[3])
        self.assertIn("CAST(m.name AS BINARY) = CAST(a.slug AS BINARY)", statements[3])
        self.assertIn("a.mod_id = m.id", statements[4])
        self.assertIn("CAST(m.integration_project_id AS BINARY) = CAST(a.id AS BINARY)", statements[4])
        self.assertIn("m.integration_provider = 'MAVEN'", statements[4])
        self.cur.reset_mock()
        self.cur.fetchall.return_value = [("idx_maven_artifact_mod",)]
        Database.repair_maven_associations(self.cur)
        self.assertFalse(any("ALTER TABLE" in call.args[0] for call in self.cur.execute.call_args_list))

    def test_same_slug_modrinth_target_still_requires_mod_management(self):
        self.cur.fetchall.return_value = [self.owner]
        fields = {
            key: getattr(self.artifact, key)
            for key in ("repository_id", "group_id", "artifact_id", "classifier", "extension",
                        "version_mode", "version_pattern", "fixed_minecraft", "modloader",
                        "title", "description", "author", "link", "side")
        }
        with patch.object(MavenRepository, "get"), patch.object(MavenArtifact, "get"):
            with self.assertRaises(MavenLinkPermissionError):
                MavenArtifact.new(**fields, target_mod=self.owner)
            self.conn.commit.assert_not_called()
            MavenArtifact.new(**fields, target_mod=self.owner, can_link_existing=True)
        self.assertEqual(self.cur.execute.call_args.args[1][9], self.owner["name"])
        self.conn.commit.assert_called_once()

    def test_modrinth_and_multiple_maven_sources_have_independent_identities(self):
        row = dict(
            self.owner, description="", author="", link="", pretty_name="Example", side="BOTH",
            created_at=None, updated_at=None, maven_artifact_ids="[19,7]",
        )
        self.cur.fetchone.return_value = row
        mod = Mod.get_by_name_api(self.owner["name"])
        self.assertEqual(mod.maven_artifact_ids, (7, 19))
        self.assertEqual(mod.for_maven("19").integration_project_id, "19")
        self.assertEqual(Mod.get_by_integration("MAVEN", 7).integration_provider, "MAVEN")
        self.assertEqual((mod.integration_provider, mod.integration_project_id), ("MODRINTH", "PROJECT"))
        with self.assertRaises(MavenConflict):
            mod.for_maven(1)
        row.update(integration_provider=None, integration_project_id=None)
        maven_only = Mod.get_by_id(12)
        self.assertEqual((maven_only.integration_provider, maven_only.integration_project_id), ("MAVEN", "7"))

    def test_lock_project_validates_selected_artifact_and_modrinth_snapshot(self):
        mod = Mock(id=12, integration_provider="MODRINTH", integration_project_id="PROJECT",
                   maven_artifact_ids=(7, 19))
        mod.name = self.owner["name"]
        raw = dict(name=mod.name, integration_provider="MODRINTH", integration_project_id="PROJECT")
        self.cur.fetchone.side_effect = [raw, raw, dict(id=19), raw, None]
        self.cur.fetchall.return_value = [dict(id=7)]
        with self.assertRaises(IntegrationChangedError):
            ModIntegrationSettings.lock_project(self.cur, mod)
        mod.integration_provider, mod.integration_project_id = "MAVEN", "19"
        ModIntegrationSettings.lock_project(self.cur, mod)
        self.assertEqual(self.cur.execute.call_args.args[1], (12, "19"))
        with self.assertRaises(IntegrationChangedError):
            ModIntegrationSettings.lock_project(self.cur, mod)

    def test_preview_preserves_unavailable_manual_reservations_but_not_disabled_or_old_rules(self):
        manual = MavenVersion(1, 7, "other", "id1", "1.7.10", "1", "FORGE", "MANUAL", True, True, 1)
        old = replace(manual, id=2, upstream_version="old", minecraft="1.8", mapping_source="RULE")
        disabled = replace(manual, id=3, upstream_version="off", minecraft="1.9", enabled=False)
        with patch.object(MavenVersion, "get_all", return_value=[manual, old, disabled]):
            rows = MavenVersion.preview_versions(self.artifact, ["1.12.2-2", "off", "1.12.2-3"])
        self.assertEqual(rows[0].upstream_version, "1.12.2-3")
        self.assertEqual(MavenVersion.covered_minecraft(self.artifact, rows), {"1.7.10", "1.12.2"})
        fixed = replace(self.artifact, version_mode="FIXED", fixed_minecraft="1.7.10")
        self.assertEqual(MavenVersion.covered_minecraft(fixed, []), {"1.7.10"})

    def test_attach_rejects_conflicting_fixed_rules_before_commit(self):
        self.cur.fetchone.return_value = dict(id=12)
        self.cur.rowcount = 1
        self.cur.fetchall.return_value = [
            dict(id=id, version_mode="FIXED", fixed_minecraft="1.7.10") for id in (7, 19)
        ]
        with self.assertRaisesRegex(MavenConflict, "1.7.10"):
            Mod.link_integration(12, "MAVEN", "19")
        self.assertIn("FROM mods", self.cur.execute.call_args_list[0].args[0])
        self.assertIn("FOR UPDATE", self.cur.execute.call_args_list[0].args[0])
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()

    def test_all_catalog_writes_rollback_when_a_sibling_owns_the_minecraft_version(self):
        rules = {key: getattr(self.artifact, key) for key in
                 ("mod_id", "version_mode", "version_pattern", "fixed_minecraft", "modloader")}
        owners = [dict(id=7, version_mode="EMBEDDED"), dict(id=19, version_mode="FIXED", fixed_minecraft="1.7.10")]
        overlap = [dict(maven_artifact_id=7, minecraft="1.7.10")]
        for operation in ("sync", "manual", "rule"):
            with self.subTest(operation=operation), patch.object(MavenArtifact, "get", return_value=self.artifact):
                self.conn.reset_mock()
                self.cur.rowcount = 1
                self.cur.fetchone.side_effect = [dict(id=12), dict(rules)]
                self.cur.fetchall.side_effect = ([[]] if operation == "rule" else []) + [owners, overlap]
                with self.assertRaisesRegex(MavenConflict, "1.7.10"):
                    if operation == "sync":
                        MavenVersion.sync(self.artifact, ["1.7.10-3"])
                    elif operation == "manual":
                        MavenVersion.update_manual(1, 7, "1.7.10", "3", "FABRIC", True)
                    else:
                        MavenArtifact.update_rule(7, "EMBEDDED", "{minecraft}-{version}", None, "FORGE")
                self.conn.rollback.assert_called_once()
                self.conn.commit.assert_not_called()

    def test_unlink_preserves_other_artifacts_and_settings(self):
        self.cur.fetchone.side_effect = [self.owner, dict(id=7)]
        self.assertTrue(Mod.unlink_integration(12, "MAVEN", "7"))
        statements = self.cur.execute.call_args_list
        self.assertFalse(any("UPDATE mods" in call.args[0] for call in statements))
        self.assertEqual(statements[2].args[1], ("MAVEN", "MAVEN", 12, None, None, "7"))
        self.assertIn("m.integration_provider IS NULL AND a.id IS NULL", statements[-1].args[0])
        self.cur.reset_mock()
        self.cur.fetchone.side_effect = [self.owner]
        self.assertTrue(Mod.unlink_integration(12, "MODRINTH", "PROJECT"))
        statements = self.cur.execute.call_args_list
        self.assertIn("NOT EXISTS", statements[2].args[0])
        self.assertFalse(any("DELETE FROM maven_artifacts" in call.args[0] for call in statements))
