import hashlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from tests.environment import configure_test_environment


configure_test_environment()

from models.mcinstance import MCInstanceJar  # noqa: E402
from models.integration import ModrinthProvider  # noqa: E402


def md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def archive(**entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as package:
        for name, content in entries.items():
            package.writestr(name, content)
    return stream.getvalue()


class PluginUploadTests(unittest.TestCase):
    def setUp(self):
        with patch("models.session.Session.start_session_loop"), patch("boto3.client"):
            from app import app
        self.enterContext(patch.dict(app.config, TESTING=True))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["token"] = "test-token"
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.root / "example"
        self.raw = self.folder / "example-1.7.10-2.jar"
        self.zip = self.raw.with_suffix(".zip")
        self.jar = archive(**{"plugin.yml": "name: Example"})
        self.mod = SimpleNamespace(id=9, name="example", integration_provider=None, modtype="PLUGIN", side="SERVER")
        self.enterContext(patch("asite.Session.verify_session", return_value=True))
        self.enterContext(patch("asite.User.get_permission_token", return_value=1))
        self.enterContext(patch("asite.Mod.get_by_id", return_value=self.mod))
        self.enterContext(patch("asite.UPLOAD_FOLDER", str(self.root)))
        self.enterContext(patch("asite.R2_BUCKET", ""))
        self.new_version = self.enterContext(patch("asite.Modversion.new"))

    def upload(self, package, filename="upload.zip", **fields):
        data = {
            "form-submit": "1", "modid": "9", "mod": "example", "mcversion": "1.7.10",
            "version": "2", "md5": md5(package), "jarmd5": md5(self.jar), "modloader": "FORGE",
            "file": (io.BytesIO(package), filename),
        }
        result = self.client.post("/modlibrary", data={**data, **fields})
        self.assertEqual(result.status_code, 302)

    def assert_plugin(self, expected_name):
        self.new_version.assert_called_once_with(
            "9", "1.7.10-2", "1.7.10", md5(self.zip.read_bytes()), self.zip.stat().st_size,
            "0", "0", md5(self.jar), modloader=[], jarfilesize=len(self.jar),
            archive_jar_path=expected_name,
        )
        with zipfile.ZipFile(self.zip) as package:
            self.assertEqual([name for name in package.namelist() if not name.endswith("/")],
                             [f"plugins/{expected_name}"])
            self.assertEqual(package.read(f"plugins/{expected_name}"), self.jar)
        self.assertEqual(self.raw.read_bytes(), self.jar)

    def test_browser_plugin_zip_is_verified_and_preserved(self):
        package = archive(**{"plugins/": b"", "plugins/Example.jar": self.jar})
        self.upload(package)
        self.assert_plugin("Example.jar")
        self.assertEqual(self.zip.read_bytes(), package)

    def test_new_plugin_uses_one_suffix_and_returns_to_plugin_listing(self):
        for name in ("example", "example-plugin"):
            with self.subTest(name=name), patch("asite.Mod.new") as create:
                result = self.client.post("/newmod", data={
                    "type": "PLUGIN", "name": name, "pretty_name": "Example",
                    "flexRadioDefault": "CLIENT", "description": "", "author": "", "link": "",
                })
                self.assertEqual(result.location, "/modlibrary?modtype=PLUGIN")
                self.assertEqual(create.call_args.args[0], "example-plugin")
                self.assertEqual(create.call_args.args[5:7], ("SERVER", "PLUGIN"))

    def test_library_and_modrinth_have_separate_plugin_listings(self):
        for target in ("asite.Session.get_user_id", "asite.Build.get_marked_build", "asite.Modpack.get_by_pinned"):
            self.enterContext(patch(target, return_value=None))
        normal = SimpleNamespace(id=1, name="ordinary-mod", modtype="MOD", integration_provider=None, side=None)
        self.enterContext(patch("asite.Mod.get_all", return_value=[self.mod, normal]))
        normal_page = self.client.get("/modlibrary")
        self.assertIn(b"(ordinary-mod)", normal_page.data)
        self.assertIn(b'data-side="BOTH">BOTH</span>', normal_page.data)
        self.assertNotIn(b"(example)", normal_page.data)
        plugin_page = self.client.get("/modlibrary?modtype=PLUGIN")
        self.assertIn(b"(example)", plugin_page.data)
        self.assertNotIn(b"(ordinary-mod)", plugin_page.data)
        self.assertIn(b'data-modtype="PLUGIN"', plugin_page.data)
        self.assertIn(b'data-side="SERVER">SERVER</span>', plugin_page.data)
        self.assertIn(b"plugin.jar", plugin_page.data)
        self.assertNotIn(b'id="modloader_dropdown"', plugin_page.data)
        self.assertIn(b"/newmod?modtype=PLUGIN", plugin_page.data)
        with (
            patch("asite.DistributionSettings.get_all", return_value={}),
            patch("asite.Mod.get_integration_project_ids", return_value=set()) as imported,
            patch("asite.provider_for_user") as provider,
        ):
            provider.return_value.search.return_value = [
                ModrinthProvider._project({"project_id": "EX", "title": "Example"}, plugin=True)
            ]
            listing = self.client.get("/integrations?modtype=PLUGIN&q=example")
            provider.return_value.search.assert_called_once_with("example", modtype="PLUGIN")
            imported.assert_called_once_with("MODRINTH", plugin=True)
            self.assertIn(b"Add plugin", listing.data)
            self.assertIn(b'name="modtype" value="PLUGIN"', listing.data)

    def test_single_mod_jar_from_old_browser_is_repackaged_and_rehashed(self):
        package = archive(**{"mods/": b"", "mods/Example.jar": self.jar})
        self.upload(package)
        self.assert_plugin("Example.jar")
        self.assertNotEqual(md5(package), md5(self.zip.read_bytes()))

    def test_direct_jar_uses_the_solder_filename(self):
        self.upload(self.jar, "original.jar")
        self.assert_plugin(self.raw.name)

    def test_prebuilt_zip_with_extra_payload_is_kept_intact(self):
        package = archive(**{"mods/Example.jar": self.jar, "config/example.cfg": b"setting"})
        self.upload(package, jarmd5="0")
        self.assertEqual(self.zip.read_bytes(), package)
        self.assertFalse(self.raw.exists())

    def test_bad_client_hashes_leave_no_artifacts(self):
        for field in ("md5", "jarmd5"):
            with self.subTest(field=field):
                self.upload(archive(**{"mods/Example.jar": self.jar}), **{field: "0" * 32})
                self.new_version.assert_not_called()
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_create_and_link_jar_use_the_plugins_directory(self):
        self.folder.mkdir()
        data = archive(**{"plugins/Example.jar": self.jar})
        self.zip.write_bytes(data)
        version = SimpleNamespace(id=11, mod_id=9, version="1.7.10-2", md5=md5(data), jarmd5=None)
        with patch("models.mcinstance.Modversion.update_modversion_jarmd5") as update:
            MCInstanceJar.create(self.mod, version, None, self.root)
            update.assert_called_once_with(
                11, md5(self.jar), len(self.jar), archive_md5=md5(data), archive_jar_path="Example.jar",
            )
        with MCInstanceJar.prepare_link("example", vars(version), None, self.root, modtype="PLUGIN") as linked:
            self.assertEqual(linked.hashes["md5"], md5(self.jar))
            self.assertEqual(linked.archive_jar_path, "Example.jar")
