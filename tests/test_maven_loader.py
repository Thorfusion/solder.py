import hashlib
import io
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment

configure_test_environment()

from models.maven import MavenError
from models.maven_loader import MavenLoaderFile, resolve_loader_file
from models.platform_export import PlatformExportError, PlatformPackExport
from tests.test_maven import bytes_response


class MavenLoaderTests(unittest.TestCase):
    jar = b"verified-release-content"
    checksum = hashlib.sha512(jar).hexdigest()
    version = "1.0.0"
    directory = "https://mavenfiles.thorfusion.com/thorfusion/com/thorfusion/solderpy-loader/"

    @staticmethod
    def metadata(*versions, release=None, latest=None):
        entries = "".join(f"<version>{v}</version>" for v in versions)
        return bytes_response(
            f"<metadata><versioning><release>{release or ''}</release><latest>{latest or ''}</latest>"
            f"<versions>{entries}</versions></versioning></metadata>".encode()
        )

    def test_catalog_offers_only_latest_without_fetching_metadata(self):
        http = Mock()
        specs = PlatformPackExport.available_downloaders(SimpleNamespace(modloader="FORGE"), "maven", http=http)
        self.assertEqual([(s.key, r.selector) for s in specs for r in s.releases], [("solderpyloader", "maven:latest")])
        http.get.assert_not_called()

    def test_technic_catalog_lists_releases_and_resolves_the_selected_version(self):
        http = Mock()
        build = SimpleNamespace(minecraft="1.7.10", modloader="FORGE")
        versions = ("0.3.2", "0.3.4", "0.3.4", "0.3.5-SNAPSHOT", "../bad")
        http.get.side_effect = [self.metadata(*versions), self.metadata(*versions),
                                bytes_response(self.checksum.encode())]
        spec, = PlatformPackExport.available_downloaders(
            build, "maven", include_maven_versions=True, http=http,
        )
        self.assertEqual([r.selector for r in spec.releases], ["maven:latest", "maven:0.3.4", "maven:0.3.2"])
        self.assertEqual(http.get.call_count, 1)
        with patch.object(PlatformPackExport, "_modrinth_downloader_dependencies", return_value=("Relauncher",)):
            selected = PlatformPackExport.resolve_downloader(
                "solderpyloader:maven:0.3.2", build, "modrinth", http=http,
            )
        self.assertEqual(selected.release.selector, "maven:0.3.2")
        self.assertEqual(selected.release.version, "0.3.2")
        self.assertEqual(selected.maven.sha512, self.checksum)
        self.assertEqual(http.get.call_args.args[0], self.directory + "0.3.2/solderpy-loader-0.3.2.jar.sha512")

    def test_rejects_unpublished_and_snapshot_pins_before_jar_lookup(self):
        for version in ("0.3.1", "0.3.5-SNAPSHOT"):
            with self.subTest(version=version):
                http = Mock()
                http.get.return_value = self.metadata("0.3.4", "0.3.5-SNAPSHOT")
                with self.assertRaisesRegex(MavenError, "not published"):
                    resolve_loader_file("maven:" + version, http=http)
                self.assertEqual(http.get.call_count, 1)

    def test_resolve_selected_classifier_and_verify_jar(self):
        http = Mock()
        http.get.side_effect = [
            self.metadata(self.version, "3.0.0", release=self.version, latest="3.0.0"),
            bytes_response(self.checksum.encode()), bytes_response(self.jar),
        ]
        build = SimpleNamespace(minecraft="1.7.10", modloader="FORGE")
        with patch.object(PlatformPackExport, "_modrinth_downloader_dependencies", return_value=("Relauncher",)):
            selected = PlatformPackExport.resolve_downloader(
                "solderpyloader:maven:latest", build, "modrinth", http=http, platform_archive=True,
            )
        self.assertEqual(selected.modrinth_dependencies, ("Relauncher",))
        self.assertEqual((selected.release.selector, selected.release.version), ("maven:latest", self.version))
        maven_file = selected.release.maven
        self.assertEqual(maven_file.download_url, self.directory + self.version + "/solderpy-loader-1.0.0-file-only.jar")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            PlatformPackExport._write_native_file(target, maven_file, "mods/loader.jar", http=http)
        with zipfile.ZipFile(archive) as result:
            self.assertEqual(result.read("mods/loader.jar"), self.jar)
        self.assertEqual([call.args[0] for call in http.get.call_args_list], [
            self.directory + "maven-metadata.xml", maven_file.download_url + ".sha512", maven_file.download_url,
        ])

    def test_legacy_and_corrupt_classifiers_cannot_be_exported_as_local_manifests(self):
        for sidecar, message in [
            (bytes_response(status=404), "file-only distribution"),
            (bytes_response(b"invalid"), "invalid SHA-512"),
        ]:
            with self.subTest(message=message):
                http = Mock()
                http.get.side_effect = [self.metadata("0.3.2"), sidecar]
                with self.assertRaisesRegex(MavenError, message):
                    resolve_loader_file("maven:latest", local_manifest=True, http=http)
                self.assertEqual(http.get.call_count, 2)

    def test_rejects_changed_jar_and_invalid_coordinate(self):
        http = Mock()
        file = MavenLoaderFile("0.3.2", False, self.checksum)
        http.get.return_value = bytes_response(b"different-content")
        with zipfile.ZipFile(io.BytesIO(), "w") as archive, self.assertRaisesRegex(PlatformExportError, "metadata"):
            PlatformPackExport._write_native_file(archive, file, "mods/loader.jar", http=http)
        http.reset_mock()
        with self.assertRaises(MavenError):
            resolve_loader_file("maven:dev:../mods", http=http)
        http.get.assert_not_called()
        http.get.return_value = self.metadata(release="../bad")
        with self.assertRaisesRegex(MavenError, "invalid Loader release"):
            resolve_loader_file("maven:latest", http=http)
        http.get.return_value = self.metadata("1.0-SNAPSHOT", latest="1.0-SNAPSHOT")
        with self.assertRaisesRegex(MavenError, "No published release"):
            resolve_loader_file("maven:latest", http=http)
