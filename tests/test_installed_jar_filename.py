import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from tests.environment import configure_test_environment

configure_test_environment()

from models.bootstrap_manifest import BootstrapManifest  # noqa: E402
from models.distribution import FileDirectorExport, PackwizExport  # noqa: E402
from models.integration import (  # noqa: E402
    MAVEN, MODRINTH, ExternalVersion, IntegrationError, ModIntegration,
)
from models.mcinstance import MCInstanceExport, MCInstancePackage  # noqa: E402
from models.modversion import Modversion  # noqa: E402
from models.platform_export import NativeModrinthFile, PlatformPackExport  # noqa: E402


class InstalledJarFilenameTests(unittest.TestCase):
    def test_provider_import_preserves_the_repository_key_and_changes_the_zip_entry(self):
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr("example.class", b"example")
        data = jar.getvalue()
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()

        def download(_release, path):
            Path(path).write_bytes(data)
            return len(data), md5

        for source in (MODRINTH, MAVEN):
            provider = Mock()
            provider.download.side_effect = download
            provider.get_version.return_value = ExternalVersion(
                source, "PROJECT", "RELEASE", "Release", "1.0", ("1.7.10",), ("FORGE",),
                "release", None, "upstream.jar", "https://example.test/upstream.jar",
                {"sha512": hashlib.sha512(data).hexdigest()}, len(data),
            )
            mod = SimpleNamespace(
                id=7, name="mixins", integration_provider=source, integration_project_id="PROJECT",
            )
            connection = Mock()
            cursor = connection.cursor.return_value
            cursor.lastrowid = 13
            bucket = Mock()
            with (
                self.subTest(source=source),
                tempfile.TemporaryDirectory() as directory,
                patch("models.integration.provider_for_user", return_value=provider),
                patch.object(Modversion, "get_by_integration", return_value=None),
                patch.object(Modversion, "version_exists", return_value=False),
                patch("models.modversion.Database.get_connection", return_value=connection),
            ):
                result = ModIntegration.materialize_for_management(
                    mod, "RELEASE", ["1.7.10"], ["FORGE"], 2, directory,
                    installed_jar_filename="+unimixins.jar",
                    r2_client=bucket, r2_bucket="test",
                )
                self.assertTrue(result.created)
                self.assertEqual(result.version.installed_jar_filename, "+unimixins.jar")
                self.assertEqual(result.version.jarmd5, md5)
                saved = [call.args[1] for call in cursor.execute.call_args_list
                         if "INSERT INTO modversion_download_overrides" in call.args[0]]
                self.assertEqual(saved, [(13, "+unimixins.jar", None)])
                root = Path(directory, "mixins")
                self.assertEqual((root / "mixins-1.7.10-1.0.jar").read_bytes(), data)
                with zipfile.ZipFile(root / "mixins-1.7.10-1.0.zip") as archive:
                    self.assertEqual(archive.namelist(), ["mods/+unimixins.jar"])
                    self.assertEqual(archive.read("mods/+unimixins.jar"), data)
                self.assertEqual(
                    [call.args[2] for call in bucket.upload_file.call_args_list],
                    ["mods/mixins/mixins-1.7.10-1.0.zip", "mods/mixins/mixins-1.7.10-1.0.jar"],
                )

    def test_unsafe_names_are_rejected_before_preview_or_import(self):
        mod = SimpleNamespace(id=7, name="mixins", integration_provider=MAVEN, integration_project_id="P")
        for filename in (
            "../other.jar", "mods/file.jar", "x\\file.jar", "file.jar\n", "..jar",
            "name.zip", "C:other.jar", "NUL.jar", "con.foo.jar", "a" * 252 + ".jar", 3,
        ):
            with self.subTest(filename=filename), self.assertRaisesRegex(IntegrationError, "filename"):
                ModIntegration.preview_for_management(
                    mod, "RELEASE", "1.7.10", "FORGE", 2, installed_jar_filename=filename,
                )

    def test_existing_versions_cannot_silently_change_the_zip_entry(self):
        mod = SimpleNamespace(id=7, name="mixins", integration_provider=MAVEN, integration_project_id="P")
        existing = SimpleNamespace(version="1.7.10-1.0", installed_jar_filename="+unimixins.jar")
        with patch.object(Modversion, "get_by_integration", return_value=existing):
            with self.assertRaisesRegex(IntegrationError, "already stored"):
                ModIntegration.materialize_for_management(
                    mod, "RELEASE", "1.7.10", "FORGE", 2, None, installed_jar_filename="other.jar",
                )
            result = ModIntegration.materialize_for_management(
                mod, "RELEASE", "1.7.10", "FORGE", 2, None, installed_jar_filename="+unimixins.jar",
            )
            self.assertFalse(result.created)

    def test_clearing_the_manual_url_preserves_the_name(self):
        cursor = Mock(rowcount=0)
        Modversion._store_jar_url_override(cursor, 13, None)
        guarded_delete, clear_url = cursor.execute.call_args_list
        self.assertIn("AND installed_jar_filename IS NULL", guarded_delete.args[0])
        self.assertIn("SET jar_url = NULL WHERE modversion_id = %s", clear_url.args[0])
        self.assertEqual(clear_url.args[1], (13,))

    def test_downloaders_keep_the_install_path_separate_from_the_download_url(self):
        package = MCInstancePackage(
            7, "mixins", "Mixins", "", "1.0", "0" * 32, "a" * 32, "BOTH", "MOD", False,
            integration_provider=MODRINTH, integration_project_id="P", integration_version_id="V",
            installed_jar_filename="+unimixins.jar",
        )
        base = "https://cdn.example.test/mods/"
        url = base + "mixins/mixins-1.0.jar"
        download = BootstrapManifest._download(
            SimpleNamespace(modname=package.name, **vars(package)), base, "MOD", {},
        )
        self.assertEqual(download["path"], "mods/+unimixins.jar")
        self.assertEqual(download["url"], url)
        mcil = MCInstanceExport._resource(package, "mixins", package.jarmd5, base)
        self.assertIn("destination = mods/+unimixins.jar\n", mcil)
        self.assertIn(f"url = {url}\n", mcil)
        packwiz = PackwizExport.mod_toml(package, base).decode()
        self.assertIn('filename = "+unimixins.jar"', packwiz)
        self.assertIn(f'url = "{url}"', packwiz)
        entry = json.loads(FileDirectorExport.bundle([package], base))["url"][0]
        self.assertEqual(entry["fileName"], "+unimixins.jar")
        self.assertEqual(entry["url"], url)
        native = NativeModrinthFile(
            "P", "V", "upstream.jar", "https://cdn.modrinth.com/upstream.jar",
            "a" * 40, "b" * 128, 80,
        )
        entry = PlatformPackExport._mrpack_file_entry(native, package)
        self.assertEqual(entry["path"], "mods/+unimixins.jar")
        self.assertEqual(entry["downloads"], [native.download_url])
        override = SimpleNamespace(modrinth_project_id="P")
        self.assertEqual(
            PlatformPackExport._active_export_overrides(
                [override], "hybrid", [package], launcher_handles_filenames=False,
            ),
            (),
        )
