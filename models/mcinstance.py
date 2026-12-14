"""Build MCInstanceLoader archives from Solder builds."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import zipfile

from botocore.exceptions import ClientError
import requests

from .compatibility import (
    normalize_modloader,
    resolved_minecraft_versions,
    version_is_compatible,
)
from .database import Database
from .jar_destinations import JarDestinations
from .mod import Mod, UploadVerificationError
from .mod_files import publish_exclusive
from .modversion import Modversion
from .modversion_provider_id import DELIVERY_PROVIDER_COLUMNS, TRACKING_LINK_JOIN
from .repository_url import artifact_url


_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_MAX_PACKAGE_SIZE = 512 * 1024 * 1024
_MAX_EXPANDED_SIZE = 1024 * 1024 * 1024
_SPOOL_MEMORY_LIMIT = 8 * 1024 * 1024


class MCInstanceExportError(ValueError):
    """Raised when a build cannot be represented safely as an MCInstance."""


class MCInstanceBuildNotFound(MCInstanceExportError):
    """Raised when an export was requested for a missing build."""


class MCInstanceJarError(MCInstanceExportError):
    """Raised when a legacy Solder package cannot provide an MCIL JAR."""


@dataclass(frozen=True)
class JarOnlyMigrationResult:
    """Summary from classifying legacy NONE packages as raw-JAR mods."""

    scanned_mods: int
    scanned_versions: int
    converted_mods: int
    converted_versions: int
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PreparedJarArtifact:
    version_id: int
    jar_md5: str
    jar_filesize: int
    staged_path: Path
    final_path: Path
    object_key: str
    archive_md5: str
    archive_jar_path: str | None


@dataclass(frozen=True)
class LinkJar:
    hashes: dict[str, str]
    size: int
    missing: _PreparedJarArtifact | None
    rollback: ExitStack
    archive_jar_path: str | None = None

    def publish(self, client, bucket):
        if self.missing is None:
            return
        try:
            publish_exclusive(self.missing.staged_path, self.missing.final_path, self.rollback)
            if client is not None and bucket:
                self._publish_remote(client, bucket)
        except MCInstanceJarError:
            raise
        except Exception as error:
            raise MCInstanceJarError("Could not publish the extracted JAR.") from error

    def _publish_remote(self, client, bucket):
        key = self.missing.object_key
        try:
            with self.missing.staged_path.open("rb") as source:
                result = client.put_object(
                    Bucket=bucket, Key=key, Body=source, ContentType="application/jar",
                    IfNoneMatch="*",
                )
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
            # Replace an existing object, but never treat its key as newly created
            # for rollback. Reopen the stream after the conditional request.
            with self.missing.staged_path.open("rb") as source:
                client.put_object(Bucket=bucket, Key=key, Body=source, ContentType="application/jar")
            return
        if result.get("ETag"):
            self.rollback.callback(self._remove_remote, client, bucket, key, result["ETag"])

    @staticmethod
    def _remove_remote(client, bucket, key, etag):
        try:
            client.delete_object(Bucket=bucket, Key=key, IfMatch=etag)
        except Exception:
            logging.getLogger(__name__).exception("Could not roll back extracted JAR %r", key)


@dataclass(frozen=True)
class MCInstanceBuild:
    id: int
    version: str
    minecraft: str
    forge: str | None
    modpack_id: int
    modpack_name: str
    modpack_slug: str
    modloader: str | None = None
    is_published: bool = False
    private: bool = False
    min_java: str | None = None

    @property
    def pack_name(self):
        return self.modpack_name

    @property
    def pack_slug(self):
        return self.modpack_slug

    @property
    def modloader_version(self):
        return self.forge


@dataclass(frozen=True)
class MCInstancePackage:
    mod_id: int
    name: str
    pretty_name: str
    description: str
    version: str
    md5: str
    jarmd5: str | None
    side: str
    modtype: str
    optional: bool
    id: int | None = None
    optional_state: int = 0
    membership_id: int | None = None
    modloader: str | None = None
    minecraft: str | None = None
    minecraft_versions: tuple[str, ...] = ()
    integration_provider: str | None = None
    integration_project_id: str | None = None
    integration_version_id: str | None = None
    download_source_provider: str | None = None
    download_source_url: str | None = None
    download_source_filename: str | None = None
    download_source_sha1: str | None = None
    download_source_sha512: str | None = None
    download_source_filesize: int | None = None
    curseforge_project_id: str | None = None
    curseforge_file_id: str | None = None
    tracking_modrinth_project_id: str | None = None
    installed_jar_filename: str | None = None

    @property
    def mod_slug(self):
        return self.name

    @property
    def zip_md5(self):
        return self.md5

    @property
    def jar_md5(self):
        return self.jarmd5

    @property
    def jar_ready(self):
        return bool(
            str(self.modtype or "").upper() == "MOD"
            and _MD5_RE.fullmatch(str(self.jarmd5 or "").strip())
        )

    @property
    def jar_filename(self):
        return f"{self.name}-{self.version}.jar"

    @property
    def zip_filename(self):
        return f"{self.name}-{self.version}.zip"

    @property
    def is_native_modrinth(self) -> bool:
        return bool(
            str(self.modtype or "").upper() == "MOD"
            and str(self.integration_provider or "").upper() == "MODRINTH"
            and self.integration_project_id
            and self.integration_version_id
        )


class MCInstanceJar:
    """Create the raw JAR artifact needed by MCIL from a legacy Solder ZIP."""

    @staticmethod
    def is_ready(jarmd5):
        return bool(_MD5_RE.fullmatch(str(jarmd5 or "").strip()))

    @classmethod
    def has_complete_metadata(cls, jarmd5, jarfilesize):
        try:
            return cls.is_ready(jarmd5) and int(jarfilesize) > 0
        except (TypeError, ValueError):
            return False

    @classmethod
    def create(
        cls,
        mod,
        version,
        repository_url,
        local_repo_root="./mods/",
        r2_client=None,
        r2_bucket=None,
    ):
        if mod is None or version is None or str(version.mod_id) != str(mod.id):
            raise MCInstanceJarError("The selected mod version no longer exists.")
        modtype = str(mod.modtype or "").upper()
        if modtype not in {"MOD", "PLUGIN", "LAUNCHER"}:
            raise MCInstanceJarError(
                "Only MOD, PLUGIN and LAUNCHER packages can provide raw JARs."
            )
        root = Path(local_repo_root).resolve()
        destination_folder = cls._destination_folder(root, mod.name)
        destination_folder.mkdir(parents=True, exist_ok=True)
        jar_filename = f"{mod.name}-{version.version}.jar"
        existing_jar = destination_folder / jar_filename
        expected_jar_md5 = (
            str(version.jarmd5).strip().lower()
            if cls.is_ready(version.jarmd5)
            else None
        )

        if existing_jar.is_file() and expected_jar_md5:
            if existing_jar.stat().st_size > _MAX_PACKAGE_SIZE:
                raise MCInstanceJarError(
                    "The stored JAR exceeds the 512 MiB verification limit."
                )
            try:
                Mod.verify_file_md5(
                    existing_jar, expected_jar_md5, "the stored JAR"
                )
            except UploadVerificationError as error:
                raise MCInstanceJarError(str(error)) from error
            jar_filesize = existing_jar.stat().st_size
            Modversion.update_modversion_jarmd5(
                version.id, expected_jar_md5, jar_filesize
            )
            return expected_jar_md5

        try:
            with tempfile.TemporaryDirectory(
                prefix=".solder-mcil-", dir=destination_folder
            ) as staging_directory:
                prepared = cls._prepare_jar_artifact(
                    mod.name,
                    version.id,
                    version.version,
                    version.md5,
                    repository_url,
                    root,
                    Path(staging_directory),
                    modtype=modtype,
                )
                if (
                    expected_jar_md5
                    and prepared.jar_md5 != expected_jar_md5
                ):
                    raise MCInstanceJarError(
                        "The JAR extracted from the stored ZIP does not match "
                        "the stored JAR MD5."
                    )
                os.replace(prepared.staged_path, prepared.final_path)

            if r2_client is not None and r2_bucket:
                r2_client.upload_file(
                    str(prepared.final_path),
                    r2_bucket,
                    prepared.object_key,
                    ExtraArgs={"ContentType": "application/jar"},
                )

            Modversion.update_modversion_jarmd5(
                version.id, prepared.jar_md5, prepared.jar_filesize,
                archive_md5=prepared.archive_md5, archive_jar_path=prepared.archive_jar_path,
            )
            return prepared.jar_md5
        except MCInstanceJarError:
            raise
        except OSError as error:
            raise MCInstanceJarError("The MCIL JAR could not be stored.") from error

    @staticmethod
    def _destination_folder(root, mod_name):
        MCInstanceExport._validate_artifact_component(mod_name, "mod slug")
        destination_folder = (root / mod_name).resolve()
        try:
            destination_folder.relative_to(root)
        except ValueError as error:
            raise MCInstanceJarError("The mod has an invalid repository path.") from error
        return destination_folder

    @classmethod
    @contextmanager
    def prepare_link(cls, slug, version, repository_location, local_repo_root, *, modtype="MOD"):
        """Stage a missing JAR, but wait for provider and database checks before publishing."""
        root = Path(local_repo_root).resolve()
        folder = cls._destination_folder(root, slug)
        MCInstanceExport._validate_artifact_component(version["version"], "mod version")
        stem = f"{slug}-{version['version']}"
        existing = folder / f"{stem}.jar"
        package = folder / f"{stem}.zip"
        expected_md5 = MCInstanceExport._normal_hash(version.get("jarmd5"))
        try:
            if existing.is_symlink() or package.is_symlink() or (root / slug).is_symlink():
                raise MCInstanceJarError("Cannot verify linked repository files.")
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".solder-link-", dir=folder) as staging:
                prepared = None
                archive_jar_path = None
                jar = existing
                if package.is_file() or repository_location or not (expected_md5 and existing.is_file()):
                    # A native Modrinth download would silently omit any other ZIP payload.
                    prepared = cls._prepare_jar_artifact(
                        slug, version["id"], version["version"], version["md5"],
                        repository_location, root, Path(staging), require_only_jar=True, modtype=modtype,
                    )
                    archive_jar_path = prepared.archive_jar_path
                    if existing.is_file():
                        if existing.stat().st_size != prepared.jar_filesize:
                            raise MCInstanceJarError("The existing JAR differs from the stored ZIP.")
                        Mod.verify_file_md5(existing, prepared.jar_md5, "the existing JAR")
                        prepared = None
                    else:
                        jar = prepared.staged_path
                digests = {
                    "md5": hashlib.md5(usedforsecurity=False),
                    "sha1": hashlib.sha1(usedforsecurity=False),
                    "sha256": hashlib.sha256(),
                    "sha512": hashlib.sha512(),
                }
                size = 0
                with jar.open("rb") as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        size += len(chunk)
                        if size > _MAX_PACKAGE_SIZE:
                            raise MCInstanceJarError("The stored JAR exceeds the verification limit.")
                        for digest in digests.values():
                            digest.update(chunk)
                hashes = {key: digest.hexdigest() for key, digest in digests.items()}
                if expected_md5 and hashes["md5"] != expected_md5:
                    raise MCInstanceJarError("The local JAR does not match the stored JAR MD5.")
                if not size:
                    raise MCInstanceJarError("The existing JAR is empty.")
                with ExitStack() as rollback:
                    yield LinkJar(hashes, size, prepared, rollback, archive_jar_path)
                    rollback.pop_all()
        except UploadVerificationError as error:
            raise MCInstanceJarError(str(error)) from error
        except OSError as error:
            raise MCInstanceJarError("Could not read the existing mod package.") from error

    @classmethod
    def _prepare_jar_artifact(
        cls,
        mod_name,
        version_id,
        version_name,
        expected_md5,
        repository_url,
        root,
        staging_directory,
        *,
        require_only_jar=False,
        modtype="MOD",
    ):
        MCInstanceExport._validate_artifact_component(version_name, "mod version")
        expected_zip_md5 = str(expected_md5 or "").strip().lower()
        if not _MD5_RE.fullmatch(expected_zip_md5):
            raise MCInstanceJarError(
                "This version needs a valid ZIP MD5 before its JAR can be created. "
                "Verify the ZIP first."
            )

        destination_folder = cls._destination_folder(root, mod_name)
        zip_filename = f"{mod_name}-{version_name}.zip"
        jar_filename = f"{mod_name}-{version_name}.jar"
        source_zip = destination_folder / zip_filename
        staging_directory.mkdir(parents=True, exist_ok=True)
        staged_zip = staging_directory / zip_filename

        if source_zip.is_file():
            if source_zip.stat().st_size > _MAX_PACKAGE_SIZE:
                raise MCInstanceJarError(
                    "The stored ZIP exceeds the 512 MiB conversion limit."
                )
            shutil.copyfile(source_zip, staged_zip)
        else:
            cls._download_package(
                repository_url, mod_name, zip_filename, staged_zip
            )

        try:
            Mod.verify_file_md5(staged_zip, expected_zip_md5, "the stored ZIP")
            # Legacy versions can include spaces and '+' in their repository
            # names. Only the temporary extraction target needs a simple name.
            staged_jar = staging_directory / "verified.jar"
            archive_jar_path = Mod.extract_jar_from_zip(
                staged_zip,
                output_name=staged_jar.name,
                require_only_jar=require_only_jar,
                allow_any_jar=modtype == "LAUNCHER",
                modtype=modtype,
                return_archive_path=True,
            )
        except UploadVerificationError as error:
            raise MCInstanceJarError(str(error)) from error

        return _PreparedJarArtifact(
            version_id=int(version_id),
            jar_md5=Mod.file_md5(staged_jar),
            jar_filesize=staged_jar.stat().st_size,
            staged_path=staged_jar,
            final_path=destination_folder / jar_filename,
            object_key=f"mods/{mod_name}/{jar_filename}",
            archive_md5=expected_zip_md5,
            archive_jar_path=archive_jar_path,
        )

    @staticmethod
    def _load_none_mod_versions():
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT mods.id AS mod_id, mods.name AS mod_name,
                          modversions.id AS version_id,
                          modversions.version AS version_name,
                          modversions.md5 AS zip_md5
                   FROM mods
                   LEFT JOIN modversions ON modversions.mod_id = mods.id
                   WHERE COALESCE(mods.modtype, 'NONE') = 'NONE'
                   ORDER BY mods.id ASC, modversions.id ASC"""
            )
            return cur.fetchall() or []
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def _commit_none_mod(mod_id, prepared):
        """Commit all JAR hashes only if the NONE mod was unchanged while scanned."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                "SELECT modtype FROM mods WHERE id = %s FOR UPDATE",
                (mod_id,),
            )
            mod_row = cur.fetchone()
            if mod_row is None or str(mod_row.get("modtype") or "NONE").upper() != "NONE":
                raise MCInstanceJarError(
                    "The mod changed while it was being scanned; run the scan again."
                )

            cur.execute(
                "SELECT id FROM modversions WHERE mod_id = %s ORDER BY id FOR UPDATE",
                (mod_id,),
            )
            current_ids = [int(row["id"]) for row in (cur.fetchall() or [])]
            prepared_ids = sorted(item.version_id for item in prepared)
            if current_ids != prepared_ids:
                raise MCInstanceJarError(
                    "The mod versions changed while they were being scanned; "
                    "run the scan again."
                )

            for item in prepared:
                cur.execute(
                    """UPDATE modversions
                       SET jarmd5 = %s, jarfilesize = %s
                       WHERE id = %s""",
                    (item.jar_md5, item.jar_filesize, item.version_id),
                )
                if item.archive_jar_path:
                    Modversion.store_archive_jar_path(
                        cur, item.version_id, item.archive_md5, item.archive_jar_path
                    )
            cur.execute(
                """UPDATE mods SET modtype = 'MOD'
                   WHERE id = %s AND COALESCE(modtype, 'NONE') = 'NONE'""",
                (mod_id,),
            )
            if cur.rowcount != 1:
                raise MCInstanceJarError(
                    "The mod changed while it was being scanned; run the scan again."
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()

    @classmethod
    def promote_jar_only_none_mods(
        cls,
        repository_url,
        local_repo_root="./mods/",
        r2_client=None,
        r2_bucket=None,
    ):
        """Convert NONE mods whose every ZIP contains only one ``mods/*.jar``."""
        rows = cls._load_none_mod_versions()
        grouped = {}
        for row in rows:
            entry = grouped.setdefault(
                int(row["mod_id"]),
                {"name": row["mod_name"], "versions": []},
            )
            if row.get("version_id") is not None:
                entry["versions"].append(row)

        root = Path(local_repo_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        scanned_versions = sum(len(entry["versions"]) for entry in grouped.values())
        converted_mods = 0
        converted_versions = 0
        failures = []

        for mod_id, entry in grouped.items():
            mod_name = entry["name"]
            versions = entry["versions"]
            if not versions:
                failures.append(f"{mod_name}: the mod has no versions.")
                continue
            try:
                prepared = []
                with tempfile.TemporaryDirectory(
                    prefix=".solder-none-scan-", dir=root
                ) as staging_root:
                    for row in versions:
                        prepared.append(
                            cls._prepare_jar_artifact(
                                mod_name,
                                row["version_id"],
                                row["version_name"],
                                row["zip_md5"],
                                repository_url,
                                root,
                                Path(staging_root, str(row["version_id"])),
                                require_only_jar=True,
                            )
                        )

                    if r2_client is not None and r2_bucket:
                        try:
                            for item in prepared:
                                r2_client.upload_file(
                                    str(item.staged_path),
                                    r2_bucket,
                                    item.object_key,
                                    ExtraArgs={"ContentType": "application/jar"},
                                )
                        except Exception as error:
                            raise MCInstanceJarError(
                                "A converted JAR could not be uploaded to object storage."
                            ) from error

                    for item in prepared:
                        item.final_path.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(item.staged_path, item.final_path)

                cls._commit_none_mod(mod_id, prepared)
                converted_mods += 1
                converted_versions += len(prepared)
            except MCInstanceJarError as error:
                failures.append(f"{mod_name}: {error}")
            except OSError:
                failures.append(f"{mod_name}: a converted JAR could not be stored.")
            except Exception:
                failures.append(f"{mod_name}: the database update failed.")

        return JarOnlyMigrationResult(
            scanned_mods=len(grouped),
            scanned_versions=scanned_versions,
            converted_mods=converted_mods,
            converted_versions=converted_versions,
            failures=tuple(failures),
        )

    @staticmethod
    def _download_package(repository_location, mod_name, filename, destination):
        if not repository_location:
            raise MCInstanceJarError(
                "The ZIP is not stored locally and MD5_REPO_LOCATION is not configured."
            )
        try:
            source = Modversion.repository_artifact_source(
                repository_location, mod_name, filename
            )
            if isinstance(source, Path):
                if source.stat().st_size > _MAX_PACKAGE_SIZE:
                    raise MCInstanceJarError(
                        "The stored ZIP exceeds the 512 MiB conversion limit."
                    )
                shutil.copyfile(source, destination)
                return

            with requests.get(
                source,
                stream=True,
                allow_redirects=False,
                timeout=(5, 60),
            ) as response:
                if 300 <= response.status_code < 400:
                    raise requests.RequestException(
                        "Repository redirects are not allowed."
                    )
                response.raise_for_status()
                content_length = int(response.headers.get("content-length", 0))
                if content_length > _MAX_PACKAGE_SIZE:
                    raise MCInstanceJarError(
                        "The stored ZIP exceeds the 512 MiB conversion limit."
                    )
                downloaded = 0
                with open(destination, "wb") as output:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > _MAX_PACKAGE_SIZE:
                            raise MCInstanceJarError(
                                "The stored ZIP exceeds the 512 MiB conversion limit."
                            )
                        output.write(chunk)
        except MCInstanceJarError:
            Path(destination).unlink(missing_ok=True)
            raise
        except (OSError, requests.RequestException, ValueError) as error:
            Path(destination).unlink(missing_ok=True)
            raise MCInstanceJarError(
                f'Unable to download the stored package "{filename}".'
            ) from error


class MCInstanceExport:
    """Read a Solder build and render the MCInstanceLoader file format."""

    @classmethod
    def load(cls, build_id):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                f"""SELECT builds.id AS build_id,
                          builds.version AS build_version,
                          builds.minecraft,
                          builds.forge,
                          builds.modloader AS build_modloader,
                          builds.is_published,
                          builds.private,
                          builds.min_java,
                          modpacks.id AS modpack_id,
                          modpacks.name AS modpack_name,
                          modpacks.slug AS modpack_slug,
                          mods.id AS mod_id,
                          mods.name AS mod_name,
                          mods.pretty_name,
                          mods.description,
                          mods.side,
                          mods.modtype,
                          {DELIVERY_PROVIDER_COLUMNS},
                          CASE WHEN mods.integration_provider = 'MODRINTH'
                                    AND (tracking_link.provider = 'MODRINTH'
                                         OR version_artifact.id IS NOT NULL)
                               THEN mods.integration_project_id END AS tracking_modrinth_project_id,
                          build_modversion.id AS membership_id,
                          modversions.id AS modversion_id,
                          modversions.version AS mod_version,
                          modversions.mcversion AS mod_minecraft,
                          (SELECT GROUP_CONCAT(
                                      compatibility.minecraft_version
                                      ORDER BY compatibility.minecraft_version
                                      SEPARATOR ',')
                             FROM modversion_minecraft_versions compatibility
                            WHERE compatibility.modversion_id = modversions.id)
                              AS mod_minecraft_versions,
                          modversions.md5,
                          modversions.jarmd5,
                          modversions.modloader,
                          modversion_download_overrides.installed_jar_filename,
                          modversion_download_sources.provider
                              AS download_source_provider,
                          modversion_download_sources.url
                              AS download_source_url,
                          modversion_download_sources.filename
                              AS download_source_filename,
                          modversion_download_sources.sha1
                              AS download_source_sha1,
                          modversion_download_sources.sha512
                              AS download_source_sha512,
                          modversion_download_sources.filesize
                              AS download_source_filesize,
                          modversion_provider_ids.version_id
                              AS curseforge_file_id,
                          modversion_provider_ids.project_id
                              AS curseforge_project_id,
                          build_modversion.optional
                   FROM builds
                   INNER JOIN modpacks ON builds.modpack_id = modpacks.id
                   LEFT JOIN build_modversion
                       ON build_modversion.build_id = builds.id
                   LEFT JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   LEFT JOIN mods ON modversions.mod_id = mods.id
                   {TRACKING_LINK_JOIN}
                   LEFT JOIN modversion_download_overrides
                       ON modversion_download_overrides.modversion_id = modversions.id
                   LEFT JOIN modversion_download_sources
                       ON modversion_download_sources.modversion_id =
                          modversions.id
                      AND modversion_download_sources.provider = 'MODRINTH'
                      AND version_artifact.id IS NULL
                      AND tracking_link.modversion_id IS NULL
                   LEFT JOIN modversion_provider_ids
                       ON modversion_provider_ids.modversion_id =
                          modversions.id
                      AND modversion_provider_ids.provider = 'CURSEFORGE'
                      AND version_artifact.id IS NULL
                   WHERE builds.id = %s
                   ORDER BY mods.name ASC, modversions.id ASC""",  # nosec B608
                (build_id,),
            )
            rows = cur.fetchall()
        finally:
            cur.close()
            conn.close()

        if not rows:
            raise MCInstanceBuildNotFound(f"Build {build_id} does not exist.")

        first = rows[0]
        build = MCInstanceBuild(
            id=first["build_id"],
            version=str(first["build_version"]),
            minecraft=str(first["minecraft"]),
            forge=first["forge"],
            modpack_id=first["modpack_id"],
            modpack_name=first["modpack_name"],
            modpack_slug=first["modpack_slug"],
            modloader=first.get("build_modloader") or (
                "FORGE" if first["forge"] else None
            ),
            is_published=bool(first.get("is_published")),
            private=bool(first.get("private")),
            min_java=first.get("min_java"),
        )
        packages = [
            MCInstancePackage(
                id=row["modversion_id"],
                mod_id=row["mod_id"],
                name=row["mod_name"],
                pretty_name=row["pretty_name"] or row["mod_name"],
                description=row["description"] or "",
                version=str(row["mod_version"]),
                md5=row["md5"],
                jarmd5=row["jarmd5"],
                side=row["side"] or "BOTH",
                modtype=row["modtype"] or "MOD",
                optional=int(row["optional"] or 0) == 1,
                optional_state=int(row["optional"] or 0),
                membership_id=row.get("membership_id"),
                modloader=row.get("modloader"),
                minecraft=row.get("mod_minecraft"),
                minecraft_versions=resolved_minecraft_versions(
                    row.get("mod_minecraft"),
                    row.get("mod_minecraft_versions"),
                ),
                integration_provider=row.get("integration_provider"),
                integration_project_id=row.get("integration_project_id"),
                integration_version_id=row.get("integration_version_id"),
                installed_jar_filename=row.get("installed_jar_filename"),
                download_source_provider=row.get("download_source_provider"),
                download_source_url=row.get("download_source_url"),
                download_source_filename=row.get("download_source_filename"),
                download_source_sha1=row.get("download_source_sha1"),
                download_source_sha512=row.get("download_source_sha512"),
                download_source_filesize=row.get("download_source_filesize"),
                curseforge_project_id=row.get("curseforge_project_id"),
                curseforge_file_id=row.get("curseforge_file_id"),
                tracking_modrinth_project_id=row.get("tracking_modrinth_project_id"),
            )
            for row in rows
            if row["mod_id"] is not None
        ]
        return build, packages

    @classmethod
    def create(cls, build_id, public_repo_url, local_repo_root="./mods/"):
        build, packages = cls.load(build_id)
        from .advanced_optional import AdvancedOptional

        return cls.render(
            build,
            packages,
            public_repo_url,
            local_repo_root,
            optional_groups=AdvancedOptional.get_active_groups(build_id),
        )

    @classmethod
    def render(
        cls,
        build,
        packages,
        public_repo_url,
        local_repo_root="./mods/",
        *,
        include_modloader=True,
        native_files=None,
        optional_groups=(),
    ):
        if not public_repo_url:
            raise MCInstanceExportError(
                "PUBLIC_REPO_LOCATION must be configured before exporting MCInstance files."
            )

        native_files = native_files or {}
        grouped_items = {}
        for group in optional_groups or ():
            for item in group.items:
                grouped_items[item.build_modversion_id] = (group, item)
        archive_buffer = tempfile.SpooledTemporaryFile(
            max_size=_SPOOL_MEMORY_LIMIT,
            mode="w+b",
        )
        resources = []
        optionals = []
        destinations = JarDestinations(MCInstanceExportError, optional_groups)
        written_paths = {
            "metadata.packconfig",
            "resources.packconfig",
            "optionals.packconfig",
            "overrides/",
            "client-overrides/",
            "server-overrides/",
        }

        try:
            with zipfile.ZipFile(
                archive_buffer, "w", compression=zipfile.ZIP_DEFLATED
            ) as target:
                target.writestr(
                    "metadata.packconfig",
                    cls._metadata(build, include_modloader=include_modloader),
                )
                for directory in (
                    "overrides/",
                    "client-overrides/",
                    "server-overrides/",
                ):
                    target.writestr(directory, b"")

                for package in packages:
                    grouped = grouped_items.get(
                        getattr(package, "membership_id", None)
                    )
                    optional_choice = package.optional or grouped is not None
                    if (
                        int(getattr(package, "optional_state", int(package.optional)))
                        == 2
                        and grouped is None
                    ):
                        continue
                    modtype = package.modtype.upper()
                    if modtype in {"BOOTSTRAP", "MCIL", "LAUNCHER"}:
                        continue

                    if not version_is_compatible(
                        package.minecraft,
                        package.modloader,
                        build.minecraft,
                        build.modloader,
                        package.minecraft_versions,
                    ):
                        raise MCInstanceExportError(
                            f'Package "{package.pretty_name}" is not compatible '
                            "with the build's modloader."
                        )

                    if optional_choice and cls._side(package.side) == "SERVER":
                        raise MCInstanceExportError(
                            f'Optional package "{package.pretty_name}" is server-only. '
                            "MCInstanceLoader 2.7 only presents optional choices on clients."
                        )

                    raw_hash = cls._normal_hash(package.jarmd5)
                    if modtype == "MOD" and raw_hash:
                        destinations.add(
                            package.installed_jar_filename or package.jar_filename,
                            package.side, package.membership_id,
                        )
                        resource_name = f"{package.name}"
                        resources.append(
                            cls._resource(
                                package,
                                resource_name,
                                raw_hash,
                                public_repo_url,
                                native_files.get(package.integration_version_id),
                                optional=optional_choice,
                            )
                        )
                        if optional_choice:
                            optionals.append((package, resource_name, grouped))
                        continue

                    if optional_choice:
                        raise MCInstanceExportError(
                            f'Optional package "{package.pretty_name}" needs a verified raw JAR. '
                            "MCInstanceLoader cannot toggle the contents of a bundled Solder ZIP."
                        )

                    cls._copy_package(
                        target,
                        package,
                        local_repo_root,
                        public_repo_url,
                        written_paths,
                        jar_destinations=destinations,
                    )

                target.writestr("resources.packconfig", "\n".join(resources))
                target.writestr(
                    "optionals.packconfig",
                    cls._optionals(optionals, optional_groups),
                )
        except Exception:
            archive_buffer.close()
            raise

        archive_buffer.seek(0)
        return archive_buffer

    @staticmethod
    def _clean(value):
        # MCIL treats # as a comment marker and has no escaping for line breaks.
        return " ".join(str(value or "").replace("#", "-").splitlines()).strip()

    @classmethod
    def _metadata(cls, build, include_modloader=True):
        modloader = normalize_modloader(build.modloader)
        if modloader is None:
            modloader = "FORGE"
        lines = ["[file]", "formatVersion = 1", ""]
        if include_modloader:
            lines.extend(
                (
                    "[modloader]",
                    f"type = {modloader.lower()}",
                    f"version = {cls._clean(build.forge)}",
                    f"minecraftVersion = {cls._clean(build.minecraft)}",
                    "",
                )
            )
        lines.extend(
            (
                "[pack]",
                f"name = {cls._clean(build.modpack_name)}",
                "author = solder.py",
                f"description = Exported from {cls._clean(build.modpack_name)}",
                f"version = {cls._clean(build.version)}",
                "",
            )
        )
        return "\n".join(lines)

    @classmethod
    def _resource(
        cls,
        package,
        resource_name,
        raw_hash,
        public_repo_url,
        native_file=None,
        optional=None,
    ):
        cls._validate_artifact_component(package.name, "mod slug")
        cls._validate_artifact_component(package.version, "mod version")
        jar_name = f"{package.name}-{package.version}.jar"
        url = (
            native_file.download_url
            if native_file is not None
            else cls._artifact_url(public_repo_url, package.name, jar_name)
        )
        side = cls._side(package.side).lower()
        lines = [
            f"[{resource_name}]",
            "type = url",
            f"destination = mods/{package.installed_jar_filename or jar_name}",
            f"url = {url}",
            f"side = {side}",
            "optional = "
            + (
                "true"
                if (package.optional if optional is None else optional)
                else "false"
            ),
            f"MD5 = {raw_hash}",
            "",
        ]
        return "\n".join(lines)

    @classmethod
    def _optionals(cls, optionals, optional_groups=()):
        if not optionals:
            return ""

        from .advanced_optional import SINGLE

        rendered_by_group = {}
        ungrouped = []
        for package, resource_name, grouped in optionals:
            if grouped is None:
                ungrouped.append((package, resource_name, False))
            else:
                group, item = grouped
                rendered_by_group.setdefault(group.id, []).append(
                    (
                        package,
                        resource_name,
                        item.selected_by_default,
                        item.sort_order,
                        item.id,
                    )
                )

        lines = []
        for group in optional_groups or ():
            choices = rendered_by_group.get(group.id, [])
            if not choices:
                continue
            choices.sort(key=lambda choice: (choice[3], choice[4]))
            if group.selection_type == SINGLE:
                if sum(1 for choice in choices if choice[2]) != 1:
                    raise MCInstanceExportError(
                        f'Optional group "{group.name}" must have exactly one default.'
                    )
                minimum = maximum = 1
            else:
                minimum, maximum = 0, len(choices)
            lines.extend(
                (
                    f"[solder-optionals-{group.id}]",
                    f"title = {cls._clean(group.name)}",
                    f"minchoices = {minimum}",
                    f"maxchoices = {maximum}",
                )
            )
            for index, choice in enumerate(choices, 1):
                package, resource_name, default = choice[:3]
                lines.extend(
                    (
                        f"option{index}.name = {cls._clean(package.pretty_name)}",
                        f"option{index}.description = {cls._clean(package.description)}",
                        f"option{index}.default = {'true' if default else 'false'}",
                        f"option{index}.resources = {resource_name}",
                    )
                )
            lines.append("")

        if ungrouped:
            lines.extend(
                (
                    "[solder-optionals]",
                    "title = Optional mods",
                    "minchoices = 0",
                    f"maxchoices = {len(ungrouped)}",
                )
            )
            for index, (package, resource_name, default) in enumerate(
                ungrouped, 1
            ):
                lines.extend(
                    (
                        f"option{index}.name = {cls._clean(package.pretty_name)}",
                        f"option{index}.description = {cls._clean(package.description)}",
                        f"option{index}.default = {'true' if default else 'false'}",
                        f"option{index}.resources = {resource_name}",
                    )
                )
            lines.append("")
        return "\n".join(lines)

    @classmethod
    def _copy_package(
        cls,
        target,
        package,
        local_repo_root,
        public_repo_url,
        written_paths,
        destination_prefixes=None,
        jar_destinations=None,
    ):
        cls._validate_artifact_component(package.name, "mod slug")
        cls._validate_artifact_component(package.version, "mod version")
        filename = f"{package.name}-{package.version}.zip"
        with cls._package_file(
            local_repo_root, public_repo_url, package.name, filename
        ) as package_file:
            expected_hash = cls._normal_hash(package.md5)
            if expected_hash:
                actual_hash = cls._file_md5(package_file)
                if actual_hash != expected_hash:
                    raise MCInstanceExportError(
                        f'The stored ZIP for "{package.pretty_name}" does not match its MD5.'
                    )

            prefixes = destination_prefixes or {
                "BOTH": "overrides",
                "CLIENT": "client-overrides",
                "SERVER": "server-overrides",
            }
            prefix = prefixes.get(cls._side(package.side))
            if prefix is None:
                return

            try:
                source = zipfile.ZipFile(package_file, "r")
            except zipfile.BadZipFile as error:
                raise MCInstanceExportError(
                    f'The stored package for "{package.pretty_name}" is not a valid ZIP.'
                ) from error

            expanded_size = 0
            try:
                with source:
                    for info in source.infolist():
                        if info.is_dir():
                            continue
                        expanded_size += info.file_size
                        if expanded_size > _MAX_EXPANDED_SIZE:
                            raise MCInstanceExportError(
                                f'The stored package for "{package.pretty_name}" expands beyond the export limit.'
                            )

                        relative = cls._safe_archive_path(
                            info.filename, package.pretty_name
                        )
                        if (
                            jar_destinations is not None and len(relative.parts) == 2
                            and relative.parts[0].casefold() in {"mods", "plugins"}
                            and relative.suffix.casefold() == ".jar"
                        ):
                            jar_destinations.add(relative.name, package.side, directory=relative.parts[0].casefold())
                        mode = (info.external_attr >> 16) & 0o170000
                        if mode == stat.S_IFLNK:
                            raise MCInstanceExportError(
                                f'The stored package for "{package.pretty_name}" contains a symbolic link.'
                            )
                        destination = (
                            f"{prefix}/{relative.as_posix()}"
                            if prefix
                            else relative.as_posix()
                        )
                        if destination in written_paths:
                            raise MCInstanceExportError(
                                f'Multiple packages export the same path: "{destination}".'
                            )
                        written_paths.add(destination)
                        with source.open(info, "r") as source_file, target.open(
                            destination, "w"
                        ) as destination_file:
                            shutil.copyfileobj(
                                source_file, destination_file, 1024 * 1024
                            )
            except MCInstanceExportError:
                raise
            except (OSError, RuntimeError, zipfile.BadZipFile) as error:
                raise MCInstanceExportError(
                    f'The stored package for "{package.pretty_name}" could not be unpacked.'
                ) from error

    @staticmethod
    def _safe_archive_path(name, package_name):
        normalized = str(name).replace("\\", "/")
        path = PurePosixPath(normalized)
        if (
            not normalized
            or normalized.startswith("/")
            or re.match(r"^[A-Za-z]:", normalized)
            or any(part in {"", ".", ".."} for part in path.parts)
            or any(":" in part for part in path.parts)
        ):
            raise MCInstanceExportError(
                f'The stored package for "{package_name}" contains an unsafe path.'
            )
        return path

    @staticmethod
    def _validate_artifact_component(value, label):
        value = str(value)
        if not value or value in {".", ".."} or "/" in value or "\\" in value:
            raise MCInstanceExportError(f"Invalid {label} in the selected build.")

    @staticmethod
    def _normal_hash(value):
        value = str(value or "").strip()
        if value in {"", "0"}:
            return None
        if not _MD5_RE.fullmatch(value):
            raise MCInstanceExportError("A package in the build has an invalid MD5 value.")
        return value.lower()

    @staticmethod
    def _side(value):
        value = str(value or "BOTH").upper()
        if value not in {"BOTH", "CLIENT", "SERVER"}:
            raise MCInstanceExportError(f'Unsupported package side "{value}".')
        return value

    @staticmethod
    def _artifact_url(base_url, mod_name, filename):
        return artifact_url(base_url, mod_name, filename)

    @classmethod
    @contextmanager
    def _package_file(cls, local_repo_root, public_repo_url, mod_name, filename):
        root = Path(local_repo_root).resolve()
        local_path = (root / mod_name / filename).resolve()
        try:
            local_path.relative_to(root)
        except ValueError as error:
            raise MCInstanceExportError("Invalid local package path.") from error

        if local_path.is_file():
            if local_path.stat().st_size > _MAX_PACKAGE_SIZE:
                raise MCInstanceExportError("A package exceeds the MCInstance export limit.")
            try:
                with local_path.open("rb") as source:
                    yield source
            except OSError as error:
                raise MCInstanceExportError(
                    f'Unable to read the stored package "{filename}".'
                ) from error
            return

        url = cls._artifact_url(public_repo_url, mod_name, filename)
        result = tempfile.SpooledTemporaryFile(
            max_size=_SPOOL_MEMORY_LIMIT,
            mode="w+b",
        )
        try:
            with requests.get(
                url,
                stream=True,
                allow_redirects=False,
                timeout=(5, 60),
            ) as response:
                if 300 <= response.status_code < 400:
                    raise MCInstanceExportError(
                        "The package repository returned an unexpected redirect."
                    )
                response.raise_for_status()
                content_length = int(response.headers.get("content-length", 0))
                if content_length > _MAX_PACKAGE_SIZE:
                    raise MCInstanceExportError(
                        "A package exceeds the MCInstance export limit."
                    )
                size = 0
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > _MAX_PACKAGE_SIZE:
                        raise MCInstanceExportError(
                            "A package exceeds the MCInstance export limit."
                        )
                    result.write(chunk)
            result.seek(0)
            yield result
        except MCInstanceExportError:
            raise
        except (OSError, requests.RequestException, ValueError) as error:
            raise MCInstanceExportError(
                f'Unable to read the stored package "{filename}".'
            ) from error
        finally:
            result.close()

    @staticmethod
    def _file_md5(source):
        digest = hashlib.md5(usedforsecurity=False)
        source.seek(0)
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
        source.seek(0)
        return digest.hexdigest()
