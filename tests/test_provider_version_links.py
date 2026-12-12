from dataclasses import replace
import errno
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from botocore.exceptions import ClientError

from tests.environment import configure_test_environment

configure_test_environment()

from models.integration import MAVEN, IntegrationError, MavenProvider, ModIntegration  # noqa: E402
from models.maven import MavenArtifact, MavenMetadataClient, MavenVersion, maven_version_id  # noqa: E402
from models.mcinstance import MCInstanceJar, MCInstanceJarError  # noqa: E402
from tests.test_maven import artifact  # noqa: E402


class ProviderVersionLinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "legacy"
        self.folder.mkdir()
        self.raw = self.folder / "legacy-1.0.jar"
        self.archive = self.folder / "legacy-1.0.zip"
        self.payload = b"legacy jar data"
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("mods/legacy.jar", self.payload)
        self.row = {
            "id": 11, "version": "1.0", "mod_id": 12, "mcversion": "1.7.10",
            "md5": hashlib.md5(self.archive.read_bytes(), usedforsecurity=False).hexdigest(),
        }

    def prepare(self):
        return MCInstanceJar.prepare_link("legacy", self.row, None, self.root)

    def test_missing_jar_is_published_once_with_existing_repository_name(self):
        bucket = Mock()
        uploaded = []
        def upload(**args):
            uploaded.append(args["Body"].read())
            return {"ETag": "created"}
        bucket.put_object.side_effect = upload
        with self.prepare() as jar:
            self.assertFalse(self.raw.exists())
            jar.publish(bucket, "files")
        self.assertEqual(self.raw.read_bytes(), self.payload)
        self.assertEqual(bucket.put_object.call_args.kwargs["Key"], "mods/legacy/legacy-1.0.jar")
        self.assertEqual(bucket.put_object.call_args.kwargs["IfNoneMatch"], "*")
        self.assertEqual(uploaded, [self.payload])
        with self.prepare() as existing:
            self.assertIsNone(existing.missing)
            existing.publish(bucket, "files")
        bucket.put_object.assert_called_once()
        bucket.delete_object.assert_not_called()

    def test_upload_or_commit_failure_leaves_no_new_local_jar(self):
        bucket = Mock()
        bucket.put_object.side_effect = OSError("storage unavailable")
        with self.assertRaisesRegex(MCInstanceJarError, "publish"), self.prepare() as jar:
            jar.publish(bucket, "files")
        self.assertFalse(self.raw.exists())
        bucket.put_object.side_effect = None
        bucket.put_object.return_value = {"ETag": "created"}
        with self.assertRaisesRegex(RuntimeError, "commit"), self.prepare() as jar:
            jar.publish(bucket, "files")
            raise RuntimeError("commit failed")
        self.assertEqual(list(self.folder.iterdir()), [self.archive])
        bucket.delete_object.assert_called_once_with(
            Bucket="files", Key="mods/legacy/legacy-1.0.jar", IfMatch="created"
        )

    def test_missing_jar_publishes_exclusively_without_hard_links(self):
        with patch("models.mod_files.os.link", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")):
            with self.prepare() as jar:
                jar.publish(None, None)
            self.assertEqual(self.raw.read_bytes(), self.payload)
            self.raw.unlink()
            with self.assertRaisesRegex(MCInstanceJarError, "publish"), self.prepare() as jar:
                self.raw.write_bytes(b"concurrent upload")
                jar.publish(None, None)
            self.assertEqual(self.raw.read_bytes(), b"concurrent upload")

    def test_copy_fallback_rolls_back_partial_files_and_keeps_replacements(self):
        with patch("models.mod_files.os.link", side_effect=NotImplementedError):
            with self.assertRaisesRegex(MCInstanceJarError, "publish"), self.prepare() as jar:
                with patch("models.mod_files.shutil.copyfileobj", side_effect=OSError("disk full")):
                    jar.publish(None, None)
            self.assertFalse(self.raw.exists())
            with self.assertRaisesRegex(RuntimeError, "commit"), self.prepare() as jar:
                jar.publish(None, None)
                raise RuntimeError("commit failed")
            self.assertFalse(self.raw.exists())
            with self.assertRaisesRegex(RuntimeError, "commit"), self.prepare() as jar:
                jar.publish(None, None)
                other = self.folder / "replacement.jar"
                other.write_bytes(b"new version")
                other.replace(self.raw)
                raise RuntimeError("commit failed")
            self.assertEqual(self.raw.read_bytes(), b"new version")

    def test_existing_remote_jar_is_replaced_without_deleting_its_key_on_rollback(self):
        bucket = Mock()
        def upload(**args):
            self.assertEqual(args["Body"].read(), self.payload)
            if "IfNoneMatch" in args:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
            return {"ETag": "replaced"}
        bucket.put_object.side_effect = upload
        with self.assertRaises(RuntimeError), self.prepare() as jar:
            jar.publish(bucket, "files")
            raise RuntimeError("commit failed")
        self.assertEqual(bucket.put_object.call_count, 2)
        self.assertNotIn("IfNoneMatch", bucket.put_object.call_args.kwargs)
        self.assertFalse(self.raw.exists())
        bucket.delete_object.assert_not_called()

    def test_never_overwrite_a_different_existing_jar_or_ignore_bad_local_md5(self):
        self.raw.write_bytes(b"custom build")
        with self.assertRaises(MCInstanceJarError), self.prepare():
            self.fail("The local JAR must agree with the ZIP")
        self.assertEqual(self.raw.read_bytes(), b"custom build")
        self.row["md5"] = "0" * 32
        with self.assertRaisesRegex(MCInstanceJarError, "MD5"), self.prepare():
            self.fail("The stored ZIP must verify")

    def test_maven_sidecars_and_unverified_tracking_links(self):
        mod = dict(id=12, integration_provider=MAVEN, integration_project_id="7")
        release = maven_version_id(7, "1.0")
        mapping = MavenVersion(8, 7, "1.0", release, "1.7.10", "1.0", "FORGE", "RULE", True, True, 1)
        with (
            self.prepare() as jar,
            patch.object(MavenArtifact, "get", return_value=artifact()),
            patch.object(MavenVersion, "get_by_integration_id", return_value=mapping) as get_mapping,
            patch.object(MavenMetadataClient, "checksums") as checksums,
            patch.object(MavenProvider, "download") as download,
        ):
            def verify(force=False):
                return ModIntegration.verify_version_link(mod, self.row, release, jar, force=force)

            for algorithm in ("sha512", "sha256", "sha1", "md5"):
                checksums.return_value = {algorithm: jar.hashes[algorithm]}
                linked, source, tracking = verify()
                self.assertEqual(linked, release)
                self.assertFalse(tracking)
                self.assertEqual(source["md5"], jar.hashes["md5"])
                self.assertEqual(source["filesize"], len(self.payload))
            checksums.return_value = {"sha256": "0" * 64}
            with self.assertRaisesRegex(IntegrationError, "does not match"):
                verify()
            self.assertEqual(verify(True), (release, None, True))
            checksums.return_value = {}
            self.assertEqual(verify(True), (release, None, True))
            download.assert_not_called()
            download.side_effect = lambda version, path: path.write_bytes(self.payload)
            self.assertFalse(verify()[2])
            download.assert_called_once()
            self.assertFalse(download.call_args.args[1].exists())
            get_mapping.return_value = replace(mapping, enabled=False)
            with self.assertRaisesRegex(IntegrationError, "not available"):
                verify(True)
