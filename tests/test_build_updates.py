from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask

from tests.test_write_api import (
    ApiPrincipal, FULL_PRINCIPAL, build_row, modpack_row, write_api_blueprint,
)
from models.build_modversion import BuildUpdateConflict
from models.integration import IntegrationError
from models.mod_dependency import DependencyError
from models.modversion import MissingDependencyVersionError
from models.version_selection import is_upgrade


PATH = "/api/modpack/example-pack/1.0/updates"


def member(mod_id, slug, provider=None):
    return {
        "modid": mod_id, "name": slug, "modverid": mod_id * 10, "version": "1.0", "mcversion": "1.20.1",
        "integration_provider": provider, "integration_project_id": slug if provider else None,
        "integration_version_id": "old" if provider else None,
        "versions": [{"id": mod_id * 10 + 1, "version": "2.0", "mcversion": "1.20.1"}],
    }


class BuildUpdateTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(write_api_blueprint)
        self.client = app.test_client()
        self.auth = self.enterContext(patch("api_write.ApiToken.authenticate", return_value=FULL_PRINCIPAL))
        self.touch = self.enterContext(patch("api_write.ApiToken.mark_used"))
        self.bump = self.enterContext(patch("api_write.CacheRevision.bump"))
        self.enterContext(patch("api_write.clear_api_caches"))
        self.enterContext(patch("api_write.WriteApiStore.get_modpack", return_value=modpack_row()))
        self.enterContext(patch("api_write.WriteApiStore.get_build", return_value=build_row(marked=0)))
        self.entries = [member(1, "local"), member(2, "remote", "MODRINTH")]
        self.candidates = self.enterContext(patch(
            "api_write.Build_modversion.get_update_candidates", return_value=self.entries
        ))
        self.apply = self.enterContext(patch("api_write.Build_modversion.update_all_compatible", return_value=1))
        self.mod = SimpleNamespace(name="remote", id=2, integration_provider="MODRINTH",
                                   integration_project_id="remote")
        self.lookup = self.enterContext(patch("api_write.Mod.get_by_id", return_value=self.mod))
        self.latest = SimpleNamespace(version_id="new", version_number="3.0")
        self.versions = self.enterContext(patch("api_write.ModIntegration.list_versions", return_value=[self.latest]))
        self.stored = self.enterContext(patch("api_write.Modversion.get_by_integration", return_value=None))
        self.rules = self.enterContext(patch("api_write.ModDependency.inherited_for_build", return_value={2: {}}))
        self.materialize = self.enterContext(patch("api_write.ModIntegration.materialize"))

    def test_requires_both_permissions_and_pack_access_before_lookups(self):
        for principal, code in (
            (None, 401),
            (ApiPrincipal(1, 7, {"modpacks_manage": True, "modpacks": "2"}), 403),
            (ApiPrincipal(1, 7, {"mods_manage": True, "modpacks": "2"}), 403),
            (ApiPrincipal(1, 7, {"mods_manage": True, "modpacks_manage": True}), 403),
        ):
            self.auth.return_value = principal
            for method in ("GET", "POST"):
                response = self.client.open(PATH, method=method, json={"dry_run": False})
                self.assertEqual(response.status_code, code)
                self.assertTrue(response.cache_control.no_store)
        self.candidates.assert_not_called()
        self.lookup.assert_not_called()
        self.apply.assert_not_called()

    def test_get_uses_authoritative_release_and_never_imports(self):
        response = self.client.get(PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["checked"], 2)
        self.assertEqual([m["available_version"] for m in response.json["updates"]], ["2.0", "3.0"])
        self.assertTrue(self.versions.call_args.kwargs["read_only"])
        self.latest.version_id = "old"
        self.assertEqual([m["mod_slug"] for m in self.client.get(PATH).json["updates"]], ["local"])
        self.materialize.assert_not_called()
        self.apply.assert_not_called()
        self.touch.assert_not_called()
        self.bump.assert_not_called()
        self.assertTrue(response.cache_control.no_store)

    def test_later_publication_of_an_older_release_never_updates_the_build(self):
        for provider in ("MAVEN", "MODRINTH"):
            self.entries[1]["integration_provider"] = self.mod.integration_provider = provider
            for current, older in (
                ("2.8.24", "2.7.229"), ("0.12.18", "0.11.60"), ("1.15.8", "1.14.126"),
                ("4.12.3", "4.11.42"), ("7.2.2", "7.1.66"), ("2.7.2", "2.6.54"),
                ("1.6.8", "1.6.7"), ("2.8.24", "2.8.24"), ("2.8.24", "2.9.0-fork"),
            ):
                with self.subTest(provider=provider, current=current, candidate=older):
                    self.entries[1]["version"] = "1.20.1-" + current
                    self.latest.version_number = older
                    for preview in (True, False):
                        result = self.client.post(PATH, json={"mods": ["remote"], "dry_run": preview})
                        self.assertEqual(result.status_code, 200)
                        self.assertEqual(result.json["errors"], [])
                        self.assertEqual(result.json["updates"], [])
        self.materialize.assert_not_called()
        self.apply.assert_not_called()

    def test_update_skips_backfills_without_reordering_provider_releases(self):
        self.entries[1]["version"] = "1.20.1-2.8.24-1a2b3c"
        self.versions.return_value = [
            SimpleNamespace(version_id=key, version_number=version)
            for key, version in [("backfill", "2.7.229"), ("old", "2.8.24"),
                                 ("next", "2.8.25"), ("other", "2.9.0")]
        ]
        result = self.client.get(PATH)
        self.assertEqual(result.json["updates"][1]["integration_version_id"], "next")

    def test_unavailable_provider_and_local_backfill_do_not_trigger_fallbacks(self):
        self.versions.return_value = []
        self.entries[0]["versions"][0]["version"] = "0.9"
        result = self.client.post(PATH, json={"dry_run": False})
        self.assertEqual(result.json["errors"], [])
        self.assertEqual(result.json["updates"], [])
        self.materialize.assert_not_called()
        self.apply.assert_not_called()

    def test_version_comparisons_are_conservative(self):
        for current, candidate in (
            ("1.9", "1.10"), ("v1.2.3.9", "1.2.3.10"), ("1.7.10-1.9", "1.10"),
            ("2.0-alpha.5", "2.0-beta1"), ("2.0-rc.2", "2.0-rc.10"), ("2.0-rc1", "2.0"),
        ):
            with self.subTest(current=current, candidate=candidate):
                self.assertTrue(is_upgrade(current, candidate, "1.7.10"))
                self.assertFalse(is_upgrade(candidate, current, "1.7.10"))
        self.assertTrue(is_upgrade("MULTI-1.9", "1.10", "1.7.10", current_mc="MULTI"))
        for value in ("1.0.0", "2.0-beta", "2.0+other", "1.12.2-3.0", "nightly", None):
            self.assertFalse(is_upgrade("1.0", value, "1.7.10"))
        self.assertFalse(is_upgrade("1.0", "2.0", candidate_channel="beta"))
        self.assertFalse(is_upgrade("custom", "2.0"))

    def test_preview_and_apply_use_the_same_build_dependency_rules(self):
        data = {"mods": ["remote"], "dependency_overrides": {"remote": {"lib": "fork", "omit": None}}}
        self.materialize.return_value = {"dependencies": [], "conflicts": []}
        response = self.client.post(PATH, json=data)
        self.assertTrue(response.json["dry_run"])
        self.assertEqual(response.json["updates"][0]["dependency_preview"], self.materialize.return_value)
        call = self.materialize.call_args
        self.assertTrue(call.kwargs["_preview"])
        self.assertIsNone(call.args[4])
        self.assertFalse(self.auth.call_args.kwargs["touch"])
        self.touch.assert_not_called()
        self.bump.assert_not_called()
        self.apply.assert_not_called()
        self.materialize.return_value = SimpleNamespace(version=SimpleNamespace(id=25, version="1.20.1-3.0"))
        applied = self.client.post(PATH, json=dict(data, dry_run=False))
        self.assertEqual(applied.json["updated"], 1)
        for call in self.materialize.call_args_list:
            self.assertEqual(call.args[1].id, 3)
            self.assertEqual(call.args[2:4], ("new", 7))
            self.assertEqual(call.kwargs["dependency_overrides"], data["dependency_overrides"]["remote"])
            self.assertEqual(call.kwargs["_build_rules"], self.rules.return_value)
        self.assertFalse(self.materialize.call_args.kwargs["_preview"])
        self.apply.assert_called_once_with(3, {2: 25}, expected_versions={2: 20}, resolve_dependencies=True)
        self.touch.assert_called_once_with(FULL_PRINCIPAL.token_id)
        self.bump.assert_called_once()

    def test_invalid_selection_cannot_turn_into_update_all(self):
        for data in (
            {"mods": []}, {"mods": "local"}, {"mods": ["missing"]}, {"mods": ["local", "local"]},
            {"mod": "local"}, {"mods": ["local"], "dependency_overrides": {"remote": {}}},
            {"dependency_overrides": {"local": {}}}, {"dependency_overrides": {"remote": {"lib": 1}}},
            {"resolve_dependencies": False, "dependency_overrides": {"remote": {"a": None}}},
        ):
            self.assertEqual(self.client.post(PATH, json=dict(data, dry_run=False)).status_code, 422, data)
        self.assertEqual(self.client.post(PATH + "?mods=local", json={"dry_run": False}).status_code, 422)
        self.assertEqual(self.client.post(PATH + "?dry_run=false", json={"dry_run": True}).status_code, 422)
        self.lookup.assert_not_called()
        self.apply.assert_not_called()
        self.bump.assert_not_called()

    def test_assigned_user_can_preview_and_apply_a_github_config_tag(self):
        self.auth.return_value = ApiPrincipal(
            1, 7, {"mods_manage": True, "modpacks_manage": True}, frozenset({2})
        )
        self.entries[1]["integration_provider"] = self.mod.integration_provider = "GITHUB"
        self.latest.version_number = "v3.0"
        data = {"mods": ["remote"]}
        preview = self.client.post(PATH, json=data)
        self.assertEqual(preview.json["updates"][0]["available_version"], "v3.0")
        self.materialize.assert_not_called()
        self.materialize.return_value = SimpleNamespace(version=SimpleNamespace(id=22, version="v3.0"))
        applied = self.client.post(PATH, json=dict(data, dry_run=False))
        self.assertEqual(applied.json["updated"], 1)
        self.assertEqual(self.materialize.call_args.args[2:4], ("new", 7))
        self.rules.assert_not_called()
        self.apply.assert_called_once_with(3, {2: 22}, expected_versions={2: 20}, resolve_dependencies=True)

    def test_provider_error_never_falls_back_to_an_unrelated_stored_release(self):
        self.versions.side_effect = IntegrationError("Provider unavailable at /private/provider")
        with self.assertLogs("models.build_updates", level="WARNING") as logs:
            preview = self.client.get(PATH)
            result = self.client.post(PATH, json={"dry_run": False, "resolve_dependencies": False})
        self.assertIn("/private/provider", logs.output[0])
        for response in (preview, result):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"/private/provider", response.data)
            self.assertEqual([item["mod_slug"] for item in response.json["errors"]], ["remote"])
            self.assertIn("provider", response.json["errors"][0]["error"])
        self.apply.assert_called_once_with(3, {1: 11}, expected_versions={1: 10}, resolve_dependencies=False)
        self.materialize.assert_not_called()

    def test_failed_import_and_incompatible_release_are_skipped(self):
        data = {"mods": ["remote"], "dry_run": False}
        self.stored.return_value = SimpleNamespace(id=33)
        self.assertTrue(self.client.post(PATH, json=data).json["errors"])
        self.materialize.assert_not_called()
        self.stored.return_value = None
        self.materialize.side_effect = OSError("/private/file")
        with self.assertLogs("models.build_updates", level="ERROR"):
            result = self.client.post(PATH, json=data)
        self.assertNotIn(b"/private/file", result.data)
        self.assertEqual(result.json["updated"], 0)
        self.assertTrue(result.json["errors"])
        self.apply.assert_not_called()

    def test_apply_errors_keep_status_and_log_details_privately(self):
        for error, status, hint in (
            (BuildUpdateConflict("private detail"), 409, "Check for updates"),
            (DependencyError("private detail"), 422, "dependencies"),
            (MissingDependencyVersionError("private detail", "1.20.1"), 422, "dependencies"),
        ):
            with self.subTest(error=type(error)), self.assertLogs(self.client.application.logger) as logs:
                self.apply.side_effect = error
                result = self.client.post(PATH, json={"dry_run": False, "mods": ["local"]})
                self.assertEqual(result.status_code, status)
                self.assertEqual(result.json["updated"], 0)
                self.assertIn(hint, result.json["error"])
                self.assertNotIn(b"private detail", result.data)
                self.assertIn("private detail", logs.output[0])
        self.lookup.assert_not_called()
