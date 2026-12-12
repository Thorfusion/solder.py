from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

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
        self.bucket.delete_objects.return_value = {}
        self.files = ModFiles(self.root, self.bucket, "test-bucket")
        self.connection = Mock()
        self.cursor = self.connection.cursor.return_value
        self.cursor.fetchall.return_value = []
        self.enterContext(patch.object(Database, "get_connection", return_value=self.connection))

    def test_whole_mod_deduplicates_keys_and_preserves_unrelated_files(self):
        self.cursor.fetchone.return_value = {"name": "my-mod"}
        self.cursor.fetchall.side_effect = [
            [{"id": 1, "version": "1.7.10-2+3"}, {"id": 2, "version": "1.7.10-2+3"}],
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
        self.bucket.delete_objects.assert_called_once_with(
            Bucket="test-bucket",
            Delete={"Quiet": True, "Objects": [
                {"Key": "mods/my-mod/my-mod-1.7.10-2+3.zip"},
                {"Key": "mods/my-mod/my-mod-1.7.10-2+3.jar"},
            ]},
        )

    def test_commit_failure_preserves_both_copies(self):
        self.cursor.fetchone.return_value = {"name": "mod", "mod_id": 2, "version": "1"}
        self.connection.commit.side_effect = RuntimeError("commit failed")
        artifact = self.root / "mod" / "mod-1.zip"
        artifact.parent.mkdir()
        artifact.touch()
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.connection.rollback.assert_called_once_with()
        self.assertTrue(artifact.exists())
        self.bucket.delete_objects.assert_not_called()

    def test_version_must_belong_to_the_selected_mod(self):
        self.cursor.fetchone.return_value = {"name": "other", "mod_id": 8, "version": "1"}
        with self.assertRaises(ModDeletionError):
            Modversion.delete_modversion(7, mod_id=2, files=self.files)
        self.connection.commit.assert_not_called()
        self.bucket.delete_objects.assert_not_called()

    def test_unsafe_repository_names_are_skipped(self):
        for slug, version in (("..", "1"), ("a/b", "1"), ("C:", "1"), ("mod", "../bad")):
            with self.subTest(slug=slug, version=version), self.assertLogs("models.mod_files"):
                self.assertTrue(self.files.delete(slug, [version]))
        self.bucket.delete_objects.assert_not_called()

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

    def test_invalid_legacy_name_does_not_block_other_versions(self):
        with self.assertLogs("models.mod_files"):
            warning = self.files.delete("mod", ["../bad", "ok"])
        self.assertIn("unsafe", warning)
        objects = self.bucket.delete_objects.call_args.kwargs["Delete"]["Objects"]
        self.assertEqual(objects, [{"Key": "mods/mod/mod-ok.zip"}, {"Key": "mods/mod/mod-ok.jar"}])

    def test_s3_partial_error_is_reported_and_local_cleanup_completes(self):
        self.bucket.delete_objects.return_value = {
            "Errors": [{"Key": "mods/mod/mod-1.zip", "Code": "AccessDenied"}]
        }
        folder = self.root / "mod"
        folder.mkdir()
        (folder / "mod-1.zip").touch()
        with self.assertLogs("models.mod_files", level="ERROR") as logs:
            warning = self.files.delete("mod", ["1"])
        self.assertIn("S3/R2", warning)
        self.assertIn("mods/mod/mod-1.zip", logs.output[0])
        self.assertFalse(folder.exists())
