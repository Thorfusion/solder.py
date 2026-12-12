from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from botocore.exceptions import ClientError

from tests.environment import configure_test_environment

configure_test_environment()

from models.database import Database
from models.mod import Mod
from models.mod_files import ModFiles
from models.modversion import ModDeletionError, Modversion


class ModFileDeletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bucket = Mock()
        self.bucket.head_object.return_value = {"ETag": '"original"'}
        self.files = ModFiles(self.root, self.bucket, "test-bucket")
        self.connection = Mock()
        self.cursor = self.connection.cursor.return_value
        self.cursor.fetchall.return_value = []
        self.enterContext(patch.object(Database, "get_connection", return_value=self.connection))

    def test_whole_mod_deduplicates_keys_and_preserves_unrelated_files(self):
        self.cursor.fetchone.return_value = {"name": "my-mod"}
        versions = [{"id": 1, "version": "1.7.10-2+3"}, {"id": 2, "version": "1.7.10-2+3"}]
        self.cursor.fetchall.side_effect = [
            versions,
            versions,
            [],  # optional groups
            [],  # surviving versions
            [],  # recheck after S3
        ]
        folder = self.root / "my-mod"
        folder.mkdir()
        (folder / "my-mod-1.7.10-2+3.zip").touch()
        (folder / "unrelated.jar").touch()
        self.assertIsNone(Mod.delete_mod(3, files=self.files))
        self.assertEqual(list(folder.iterdir()), [folder / "unrelated.jar"])
        self.assertEqual(self.bucket.delete_object.call_args_list, [
            call(Bucket="test-bucket", Key="mods/my-mod/my-mod-1.7.10-2+3.zip", IfMatch='"original"'),
            call(Bucket="test-bucket", Key="mods/my-mod/my-mod-1.7.10-2+3.jar", IfMatch='"original"'),
        ])

    def test_commit_failure_preserves_both_copies(self):
        self.cursor.fetchone.return_value = {"name": "mod", "mod_id": 2, "version": "1"}
        self.connection.commit.side_effect = [None, RuntimeError("commit failed")]
        artifact = self.root / "mod" / "mod-1.zip"
        artifact.parent.mkdir()
        artifact.touch()
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.connection.rollback.assert_called_once_with()
        self.assertTrue(artifact.exists())
        self.bucket.delete_object.assert_not_called()

    def test_version_must_belong_to_the_selected_mod(self):
        self.cursor.fetchone.return_value = {"name": "other", "mod_id": 8, "version": "1"}
        with self.assertRaises(ModDeletionError):
            Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.connection.commit.assert_not_called()
        self.bucket.delete_object.assert_not_called()

    def test_unsafe_repository_names_are_skipped(self):
        for slug, version in (("..", "1"), ("a/b", "1"), ("C:", "1"), ("mod", "../bad")):
            with self.subTest(slug=slug, version=version), self.assertLogs("models.mod_files"):
                self.assertTrue(self.files.delete(slug, [version]))
        self.bucket.head_object.assert_not_called()
        self.bucket.delete_object.assert_not_called()

    def test_linked_directory_is_never_followed(self):
        target = self.root / "another-mod"
        target.mkdir()
        artifact = target / "mod-1.zip"
        artifact.touch()
        try:
            (self.root / "mod").symlink_to(target, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertLogs("models.mod_files"):
            warning = ModFiles(self.root).delete("mod", ["1"])
        self.assertIn("local", warning)
        self.assertTrue(artifact.exists())

    def test_new_reference_during_s3_cleanup_keeps_the_replacement(self):
        self.cursor.fetchall.side_effect = [[], [{"version": "1"}]]
        artifact = self.root / "mod" / "mod-1.zip"
        artifact.parent.mkdir()
        artifact.touch()
        warning = self.files.delete("mod", ["1"])
        self.assertIn("kept", warning)
        self.assertTrue(artifact.exists())

    def test_concurrent_replacement_after_commit_survives_bucket_and_local_cleanup(self):
        self.cursor.fetchone.return_value = {"name": "mod", "mod_id": 2, "version": "1"}
        artifact = self.root / "mod" / "mod-1.zip"
        artifact.parent.mkdir()
        artifact.write_bytes(b"original")
        remote = {"mods/mod/mod-1.zip": "original"}

        def head(*, Bucket, Key):
            if Key not in remote:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ETag": remote[Key]}

        def replace_after_commit():
            if self.connection.commit.call_count == 2:
                artifact.write_bytes(b"new version")
                remote.update({"mods/mod/mod-1.zip": "new", "mods/mod/mod-1.jar": "new"})

        def delete(*, Bucket, Key, IfMatch):
            if remote[Key] != IfMatch:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "DeleteObject")
            del remote[Key]

        self.bucket.head_object.side_effect = head
        self.bucket.delete_object.side_effect = delete
        self.connection.commit.side_effect = replace_after_commit
        with self.assertLogs("models.mod_files", level="WARNING"):
            warning = Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.assertIn("S3/R2", warning)
        self.assertEqual(artifact.read_bytes(), b"new version")
        self.assertEqual(remote, {"mods/mod/mod-1.zip": "new", "mods/mod/mod-1.jar": "new"})
        self.bucket.delete_object.assert_called_once_with(
            Bucket="test-bucket", Key="mods/mod/mod-1.zip", IfMatch="original",
        )
        self.bucket.delete_objects.assert_not_called()

    def test_changed_rows_abort_deletion_after_remote_snapshot(self):
        self.cursor.fetchone.side_effect = [
            {"name": "mod", "mod_id": 2, "version": "1", "md5": value}
            for value in ("a" * 32, "b" * 32)
        ]
        with self.assertRaises(ModDeletionError) as raised:
            Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.assertEqual(raised.exception.status, 409)
        self.bucket.delete_object.assert_not_called()
        self.assertFalse(any("DELETE" in args.args[0] for args in self.cursor.execute.call_args_list))

    def test_failed_snapshot_never_falls_back_to_unconditional_delete(self):
        self.bucket.head_object.side_effect = [
            ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject"),
            {},
        ]
        with self.assertLogs("models.mod_files", level="ERROR"):
            warning = self.files.delete("mod", ["1"])
        self.assertIn("S3/R2", warning)
        self.bucket.delete_object.assert_not_called()
        self.bucket.delete_objects.assert_not_called()

    def test_invalid_legacy_name_does_not_block_other_versions(self):
        with self.assertLogs("models.mod_files"):
            warning = self.files.delete("mod", ["../bad", "ok"])
        self.assertIn("unsafe", warning)
        keys = [deletion.kwargs["Key"] for deletion in self.bucket.delete_object.call_args_list]
        self.assertEqual(keys, ["mods/mod/mod-ok.zip", "mods/mod/mod-ok.jar"])

    def test_s3_partial_error_is_reported_and_local_cleanup_completes(self):
        self.bucket.delete_object.side_effect = [
            ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject"), {},
        ]
        folder = self.root / "mod"
        folder.mkdir()
        (folder / "mod-1.zip").touch()
        with self.assertLogs("models.mod_files", level="ERROR") as logs:
            warning = self.files.delete("mod", ["1"])
        self.assertIn("S3/R2", warning)
        self.assertIn("mods/mod/mod-1.zip", logs.output[0])
        self.assertFalse(folder.exists())
