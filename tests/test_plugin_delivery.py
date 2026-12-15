"""Plugins keep their plugins/ install path even when a raw JAR is available."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from flask import Flask
from tests.environment import configure_test_environment

configure_test_environment()

import api
import distribution_api
from models.bootstrap_manifest import BootstrapManifest, BootstrapManifestError
from models.mcinstance import MCInstanceExport
from models.platform_export import PlatformPackExport
from tests.test_bootstrap_manifest import build, modpack
from tests.test_distribution import build as distribution_build
from tests.test_platform_export import REPOSITORY, build as forge_build, manifest_package, package


def plugin():
    return package(
        "server-plugin", modtype="PLUGIN", side="SERVER", modloader=None,
        integration_provider="MODRINTH", integration_project_id="project",
        integration_version_id="release", installed_jar_filename="helper.jar",
    )


class PluginDeliveryTests(unittest.TestCase):
    def test_technic_and_bootstrap_use_the_zip_even_with_native_project_mappings(self):
        selected = manifest_package(plugin(), 44)
        selected_build = build(7, "2.0")
        selected_build.minecraft = selected.mcversion
        selected_build.get_modversions_api = Mock(return_value=[selected])
        with patch.object(api, "public_repo_url", REPOSITORY):
            entry = api._mod_manifest_entry(selected, extended=True)
        self.assertEqual((entry["type"], entry["side"]), ("PLUGIN", "SERVER"))
        self.assertTrue(entry["url"].endswith("/server-plugin/server-plugin-1.0.zip"))
        with (
            patch("models.advanced_optional.AdvancedOptional.get_active_groups", return_value=[]),
            patch("models.mod_dependency.ModDependency.get_for_build_api", return_value={}),
            patch("models.platform_export_override.PlatformExportOverride.get_enabled",
                  return_value=[SimpleNamespace(modrinth_project_id="project")]),
        ):
            for platform in (None, "modrinth", "curseforge"):
                with self.subTest(platform=platform):
                    manifest = BootstrapManifest.for_build(
                        modpack(), selected_build, REPOSITORY, target="server", platform=platform,
                    )
                    item = manifest["packages"][0]
                    self.assertEqual(item["install_owner"], "loader")
                    self.assertEqual(item["download"], {
                        "format": "solder_zip", "extract_to": ".", "url": entry["url"],
                        "filesize": selected.filesize, "md5": selected.md5,
                    })

    def test_duplicate_install_names_are_checked_per_folder(self):
        first = manifest_package(plugin(), 44)
        same_name = manifest_package(package("helper", mod_id=12, installed_jar_filename="helper.jar"), 45)
        selected_build = build(7, "2.0")
        BootstrapManifest.render(modpack(), selected_build, [first, same_name], [], REPOSITORY, {}, target="server")
        same_name.modtype = "PLUGIN"
        with self.assertRaisesRegex(BootstrapManifestError, "plugins/helper.jar"):
            BootstrapManifest.render(modpack(), selected_build, [first, same_name], [], REPOSITORY, {}, target="server")

    def test_bundled_forge_server_manifest_installs_the_plugin_zip(self):
        server = forge_build()
        packages = [plugin(), package("crucible", mod_id=12, modtype="LAUNCHER", side="SERVER")]
        stored = SimpleNamespace(**vars(server), java_runtime=None, min_memory=2048)
        stored.get_modversions_api = Mock(return_value=[manifest_package(p, p.membership_id) for p in packages])
        pack = modpack()
        pack.id = server.modpack_id
        with (
            patch("models.build.Build.get_by_id", return_value=stored),
            patch("models.modpack.Modpack.get_by_id", return_value=pack),
            patch("models.advanced_optional.AdvancedOptional.get_active_groups", return_value=[]),
            patch("models.mod_dependency.ModDependency.get_for_build_api", return_value={}),
            patch.object(PlatformPackExport, "resolve_downloader", return_value=SimpleNamespace(key="solderpyloader")),
            patch.object(PlatformPackExport, "_write_solderpy_loader_jars"),
            patch.object(PlatformPackExport, "_write_server_launcher"),
            PlatformPackExport.render_server(
                server, packages, "solderpyloader", REPOSITORY, "./mods/", None, delivery="bundled",
            ) as archive,
            zipfile.ZipFile(archive) as result,
        ):
            manifest = json.loads(result.read("config/solderpy-loader/manifest.json"))
        self.assertEqual(manifest["target"], "server")
        selected = next(p for p in manifest["packages"] if p["type"] == "PLUGIN")
        self.assertEqual(selected["download"]["format"], "solder_zip")
        self.assertTrue(selected["bootstrap_managed"])

    def test_native_exports_leave_the_plugin_for_the_downloader(self):
        selected = plugin()
        override = SimpleNamespace(modrinth_project_id="project", override_solder_only=True)
        for source in ("hybrid", "solder"):
            with self.subTest(source=source):
                self.assertEqual(PlatformPackExport._active_export_overrides([override], source, [selected]), ())
                plan = PlatformPackExport._package_plan(
                    forge_build(), [selected], source, launcher_handles_modrinth=True,
                )
                self.assertFalse(plan.native_entries)
                self.assertEqual(plan.downloader_packages, (selected,))
        self.assertFalse(PlatformPackExport._prism_packages(forge_build(), [selected], ()))

    def test_filedirector_keeps_server_zip_when_a_launcher_project_is_supplied(self):
        application = Flask(__name__)
        application.register_blueprint(distribution_api.distribution_api)
        with (
            patch.object(distribution_api.DistributionSettings, "is_enabled", return_value=True),
            patch.object(distribution_api.DistributionExport, "load_build", return_value=distribution_build()),
            patch.object(distribution_api.DistributionExport, "load_packages", return_value=[plugin()]),
            patch.object(distribution_api.AdvancedOptional, "get_active_groups_for_packages", return_value=[]),
            patch.object(distribution_api, "public_repo_url", REPOSITORY),
        ):
            response = application.test_client().get(
                "/filedirector/example-pack/1.0/modrinth-fallback.bundle.json?launcher_project=project"
            )
        self.assertEqual(response.status_code, 200)
        entry, = response.json["url"]
        self.assertTrue(entry["url"].endswith("/server-plugin-1.0.zip"))
        self.assertEqual(entry["metadata"]["side"], "SERVER")
        self.assertTrue(entry["installationPolicy"]["extract"])

    def test_mcil_keeps_the_plugins_path_inside_server_overrides(self):
        selected = plugin()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, selected.name, selected.zip_filename)
            path.parent.mkdir()
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("plugins/helper.jar", b"plugin bytes")
            selected = replace(selected, md5=hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest())
            with MCInstanceExport.render(forge_build(), [selected], REPOSITORY, root) as output:
                with zipfile.ZipFile(output) as archive:
                    self.assertEqual(archive.read("server-overrides/plugins/helper.jar"), b"plugin bytes")
                    self.assertNotIn(b"helper.jar", archive.read("resources.packconfig"))
