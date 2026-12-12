"""Remove exact repository artifacts after a library deletion commits."""

import errno
from itertools import batched
import logging
from pathlib import Path

from .database import transaction
from .repository_url import is_repository_component


logger = logging.getLogger(__name__)


class ModFiles:
    def __init__(self, upload_folder, client=None, bucket=None):
        self.root = Path(upload_folder)
        self.client = client
        self.bucket = bucket

    @staticmethod
    def _unreferenced(slug, versions):
        # Technic and legacy solder.py databases can have multiple records
        # for the same filename. Check again after the deletion committed.
        if not versions:
            return []
        with transaction() as cur:
            placeholders = ", ".join(["%s"] * len(versions))
            cur.execute(
                f"""SELECT modversions.version FROM modversions
                    INNER JOIN mods ON mods.id = modversions.mod_id
                    WHERE mods.name = %s AND modversions.version IN ({placeholders})""",  # nosec B608
                (slug, *versions),
            )
            retained = {row["version"].casefold() for row in cur.fetchall()}
        return [version for version in versions if version.casefold() not in retained]

    def delete(self, slug, versions):
        """Return a warning if files were retained or cleanup was incomplete."""
        if (
            not is_repository_component(slug) or ":" in slug
            or slug.endswith((" ", ".")) or slug.casefold() == "_solderpy"
        ):
            logger.warning("Skipped unsafe repository slug %r", slug)
            return "Skipped an unsafe mod folder. Check the server log."

        warnings = []
        versions = dict.fromkeys(versions)
        candidates = []
        for version in versions:
            if is_repository_component(version) and ":" not in version:
                candidates.append(version)
            else:
                logger.warning("Skipped unsafe repository version %r for %r", version, slug)
        if len(candidates) < len(versions):
            warnings.append("Skipped unsafe filenames. Check the server log.")
        try:
            unreferenced = self._unreferenced(slug, candidates)
            if self.bucket and unreferenced:
                # Keep local files in place during the remote request so a manual
                # upload cannot reuse their names while S3 is processing deletion.
                if not self._delete_remote(slug, unreferenced):
                    warnings.append("S3/R2 cleanup failed. Check the server log.")
                unreferenced = self._unreferenced(slug, unreferenced)
        except Exception:
            logger.exception("Skipped repository cleanup for %r", slug)
            warnings.append("Could not verify which files were safe to delete. Check the server log.")
            return " ".join(warnings)

        if len(unreferenced) < len(candidates):
            warnings.append("Files still used by another version were kept.")
        if unreferenced or not versions:
            if not self._delete_local(slug, unreferenced):
                warnings.append("Cleanup in the local mods folder failed. Check the server log.")
        return " ".join(warnings) or None

    @staticmethod
    def _filenames(slug, versions):
        for version in versions:
            yield f"{slug}-{version}.zip"
            yield f"{slug}-{version}.jar"

    def _delete_local(self, slug, versions):
        success = True
        try:
            root = self.root.resolve()
            folder = root / slug
            if folder.resolve() != folder or folder.is_symlink() or folder.is_junction():
                logger.warning("Refusing to follow a linked mod directory: %r", slug)
                return False
            for filename in self._filenames(slug, versions):
                path = folder / filename
                try:
                    # Unlink the entry itself, never a resolved symlink target.
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.exception("Failed to remove repository file %r", filename)
                    success = False
            # rmdir preserves other versions, untracked files and subdirectories.
            folder.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                logger.exception("Failed to clean mod directory %r", slug)
                return False
        return success

    def _delete_remote(self, slug, versions):
        success = True
        for batch in batched(self._filenames(slug, versions), 1000):
            objects = [{"Key": f"mods/{slug}/{name}"} for name in batch]
            try:
                response = self.client.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": objects, "Quiet": True}
                )
                for error in response.get("Errors", []):
                    logger.error("S3 delete failed for %r: %s", error.get("Key"), error.get("Code"))
                    success = False
            except Exception:
                logger.exception("Failed to delete S3 objects for %r: %r", slug, objects)
                success = False
        return success
