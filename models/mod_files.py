"""Publish and remove repository artifacts without clobbering replacements."""

import errno
from functools import partial
import logging
import os
from pathlib import Path
import shutil

from botocore.exceptions import ClientError

from .database import transaction
from .repository_url import is_repository_component


logger = logging.getLogger(__name__)


def _remove_created_file(path, metadata):
    try:
        if os.path.samestat(path.lstat(), metadata):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Unable to roll back repository file %r", path, exc_info=True)


def publish_exclusive(staged, destination, rollback):
    """Publish once and register only the file we created with the rollback stack."""
    try:
        os.link(staged, destination)
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        # Some mounted volumes lack hard links. Exclusive creation also protects
        # concurrent uploads there. Register before copying in case the disk fills.
        with staged.open("rb") as source, destination.open("xb") as target:
            rollback.callback(_remove_created_file, destination, os.fstat(target.fileno()))
            shutil.copyfileobj(source, target)
    else:
        rollback.callback(_remove_created_file, destination, staged.stat())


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
        """Clean up already unreferenced artifacts outside a library transaction."""
        return self.prepare_delete(slug, versions)()

    def prepare_delete(self, slug, versions):
        """Snapshot identities before deleting rows, without holding database locks.

        Call the returned cleanup only after committing the matching row deletion.
        """
        if (
            not is_repository_component(slug) or ":" in slug
            or slug.endswith((" ", ".")) or slug.casefold() == "_solderpy"
        ):
            logger.warning("Skipped unsafe repository slug %r", slug)
            return lambda: "Skipped an unsafe mod folder. Check the server log."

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
            if not candidates:
                return lambda: warnings[0]
        local = {}
        remote = {}
        try:
            folder = self._folder(slug)
            for filename in self._filenames(slug, candidates):
                try:
                    local[filename] = self._identity(folder / filename)
                except FileNotFoundError:
                    pass
        except OSError:
            logger.exception("Cannot inspect local mod files in %r", slug)
            warnings.append("Could not inspect local files. Check the server log.")
        if self.bucket:
            failed = False
            for filename in self._filenames(slug, candidates):
                key = f"mods/{slug}/{filename}"
                try:
                    etag = self.client.head_object(Bucket=self.bucket, Key=key).get("ETag")
                    if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
                        raise ValueError("Missing object ETag")
                    remote[filename] = etag
                except Exception as error:
                    if self._missing(error):
                        continue
                    logger.exception("Unable to inspect S3 object %r", key)
                    failed = True
            if failed:
                warnings.append("Could not inspect S3/R2 files. Check the server log.")
        return partial(self._cleanup, slug, candidates, local, remote, warnings)

    @staticmethod
    def _missing(error):
        return isinstance(error, ClientError) and (
            error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
            or error.response.get("Error", {}).get("Code") in {"404", "NotFound", "NoSuchKey"}
        )

    def _cleanup(self, slug, candidates, local, remote, warnings):
        try:
            unreferenced = self._unreferenced(slug, candidates)
            if remote and unreferenced:
                if not self._delete_remote(slug, unreferenced, remote):
                    warnings.append("Some S3/R2 files changed or could not be deleted. Check the server log.")
                unreferenced = self._unreferenced(slug, unreferenced)
        except Exception:
            logger.exception("Skipped repository cleanup for %r", slug)
            warnings.append("Could not verify which files were safe to delete. Check the server log.")
            return " ".join(warnings)

        if len(unreferenced) < len(candidates):
            warnings.append("Files still used by another version were kept.")
        if unreferenced or not candidates:
            if not self._delete_local(slug, unreferenced, local):
                warnings.append("Cleanup in the local mods folder failed. Check the server log.")
        return " ".join(warnings) or None

    @staticmethod
    def _filenames(slug, versions):
        for version in versions:
            yield f"{slug}-{version}.zip"
            yield f"{slug}-{version}.jar"

    def _folder(self, slug):
        folder = self.root.resolve() / slug
        if folder.resolve() != folder or folder.is_symlink() or folder.is_junction():
            raise OSError(f"Refusing to follow a linked mod directory: {slug!r}")
        return folder

    @staticmethod
    def _identity(path):
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _delete_local(self, slug, versions, local):
        success = True
        try:
            folder = self._folder(slug)
            for filename in self._filenames(slug, versions):
                if filename not in local:
                    continue
                path = folder / filename
                try:
                    if self._identity(path) != local[filename]:
                        logger.warning("Kept replaced local file %r", filename)
                        success = False
                        continue
                    # Unlink the entry itself, never a resolved symlink target.
                    path.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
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

    def _delete_remote(self, slug, versions, remote):
        success = True
        for filename in self._filenames(slug, versions):
            if filename not in remote:
                continue
            key = f"mods/{slug}/{filename}"
            try:
                self.client.delete_object(Bucket=self.bucket, Key=key, IfMatch=remote[filename])
            except Exception as error:
                if self._missing(error):
                    continue
                if (isinstance(error, ClientError)
                        and error.response.get("Error", {}).get("Code") == "PreconditionFailed"):
                    logger.warning("Kept replaced S3 object %r", key)
                else:
                    logger.exception("Failed conditional deletion of S3 object %r", key)
                success = False
        return success
