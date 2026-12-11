import hashlib
import json
import unittest
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_platform_export import (
    APPLICATION, REPOSITORY, FakeHTTP, FakeResponse, build, curseforge_file,
    downloader_version, package, SIGNING_CONFIG,
)
from models.maven_loader import MavenLoaderFile
from models.platform_export import PlatformPackExport


class MavenLoaderExportTests(unittest.TestCase):
    def test_prism_and_server_default_to_hosted_with_universal_maven_jar(self):
        loader_body, relauncher_body = b"universal Maven Loader", b"Relauncher"
        loader = MavenLoaderFile("0.3.2", False, hashlib.sha512(loader_body).hexdigest())
        relauncher = replace(
            downloader_version("zCFNaupz", "relauncher-version"),
            hashes={"sha1": hashlib.sha1(relauncher_body, usedforsecurity=False).hexdigest(),
                    "sha512": hashlib.sha512(relauncher_body).hexdigest()},
            size=len(relauncher_body),
        )
        selected = "solderpyloader:maven:latest"
        for platform in ("prism", "server"):
            http = FakeHTTP([FakeResponse({}, body=loader_body), FakeResponse({}, body=relauncher_body)])
            with (
                self.subTest(platform=platform),
                patch("models.platform_export.resolve_loader_file", return_value=loader) as resolve,
                patch("models.platform_export.ModrinthProvider.list_versions", return_value=[relauncher]),
                patch("models.platform_export.BootstrapSigning.public_config", return_value=SIGNING_CONFIG),
                patch.object(PlatformPackExport, "_write_server_launcher"),
            ):
                if platform == "prism":
                    archive = PlatformPackExport.render_prism(
                        build(), [], REPOSITORY, "./mods/", downloader=selected,
                        application_url=APPLICATION, http=http,
                    )
                    root, jar_name = ".minecraft/", loader.filename
                else:
                    archive = PlatformPackExport.render_server(
                        build(), [package(side="SERVER", modtype="LAUNCHER")], selected,
                        REPOSITORY, "./mods/", APPLICATION, http=http,
                    )
                    root, jar_name = "", "!solderpy-loader.jar"
                resolve.assert_called_once_with("maven:latest", file_only=False, local_manifest=False, http=http)
                self.assertEqual([url for url, _ in http.calls], [loader.download_url, relauncher.download_url])
                with archive, zipfile.ZipFile(archive) as result:
                    self.assertEqual(result.read(root + "mods/" + jar_name), loader_body)
                    config = json.loads(result.read(root + "config/solderpy-loader.json"))
                    self.assertEqual(config["api"], APPLICATION + "api/")
                    self.assertEqual(config["manifestVerification"], SIGNING_CONFIG)

    def test_native_archives_bundle_verified_maven_loader_and_native_relauncher(self):
        body = b"file-only loader"
        artifact = MavenLoaderFile("1.0.0", True, hashlib.sha512(body).hexdigest())
        selected = "solderpyloader:maven:latest"
        mapping = SimpleNamespace(modrinth_project_id="5LpwENAj", curseforge_project_id=1702825)
        for platform, renderer in (
            ("modrinth", PlatformPackExport.render_mrpack),
            ("curseforge", PlatformPackExport.render_curseforge),
        ):
            http = FakeHTTP([FakeResponse({}, body=body)])
            with (
                self.subTest(platform=platform),
                patch("models.platform_export.resolve_loader_file", return_value=artifact) as resolve,
                patch("models.platform_export.ModrinthProvider.get_version", side_effect=AssertionError),
                patch("models.platform_export.ModrinthProvider.list_versions",
                      return_value=[downloader_version("zCFNaupz", "relauncher-version")]) as mr_deps,
                patch.object(PlatformPackExport, "_manual_curseforge_files",
                             return_value=(curseforge_file(1491728, 7100000),)) as cf_deps,
                patch("models.platform_export.Build.get_by_id", return_value=SimpleNamespace(modpack_id=3)),
                patch("models.platform_export.Modpack.get_by_id", return_value=SimpleNamespace(id=3)),
                patch("models.platform_export.BootstrapManifest.for_build",
                      return_value={"packages": [], "target": "client"}),
            ):
                archive = renderer(
                    build(), [], selected, REPOSITORY, "./mods/", APPLICATION,
                    http=http, delivery="hosted", export_overrides=[mapping],
                )
                resolve.assert_called_once_with(
                    "maven:latest", file_only=True, local_manifest=True, http=http
                )
                self.assertEqual([url for url, _ in http.calls], [artifact.download_url])
                with archive, zipfile.ZipFile(archive) as result:
                    self.assertEqual(result.read("overrides/mods/!solderpy-loader.jar"), body)
                    config = json.loads(result.read("overrides/config/solderpy-loader.json"))
                    self.assertNotIn("api", config)
                    self.assertIn("overrides/" + config["manifestFile"].replace("{target}", "client"), result.namelist())
                    if platform == "modrinth":
                        files = json.loads(result.read("modrinth.index.json"))["files"]
                        self.assertEqual([f["path"] for f in files], ["mods/relauncher-universal-1.1.1.jar"])
                        mr_deps.assert_called_once_with("zCFNaupz", "1.7.10", "FORGE")
                    else:
                        files = json.loads(result.read("manifest.json"))["files"]
                        self.assertEqual(files, [{"projectID": 1491728, "fileID": 7100000, "required": True}])
                        cf_deps.assert_called_once_with("zCFNaupz", 1491728, build())
