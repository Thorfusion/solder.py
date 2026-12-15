from copy import copy
import datetime
import hashlib
import hmac
from pathlib import Path, PurePosixPath
import re

from mysql.connector import IntegrityError, errorcode
from werkzeug.utils import secure_filename

from .database import Database, JAR_PACKAGE_TYPES, transaction
from .maven import MAVEN, MavenArtifact, MavenConflict
from .mod_bootstrap_settings import ModBootstrapSettings
from .mod_integration_settings import ModIntegrationSettings, SETTINGS_COLUMNS
from .modversion import ModDeletionError, Modversion
from .modversion_provider_id import (
    MOD_SOURCE_COLUMNS, MOD_SOURCE_JOIN, VERSION_SOURCE_COLUMNS,
    VERSION_SOURCE_JOIN, maven_artifact_ids as parse_artifact_ids, project_provider_key, project_row,
)
import zipfile


class DuplicateModError(ValueError):
    """Raised when a mod slug is already present in the database."""


class UploadVerificationError(ValueError):
    """Raised when an uploaded Solder package fails server verification."""


_MAX_UPLOAD_JAR_SIZE = 512 * 1024 * 1024
MOD_TYPES = frozenset((*JAR_PACKAGE_TYPES, "RES", "CONFIG", "NONE"))


def plugin_slug(slug):
    """Reserve a separate repository path for a project's server plugin."""
    return slug if slug.lower().endswith("-plugin") else slug[:248] + "-plugin"


def normalize_modtype(value):
    """Normalize the former product-specific MCIL role to BOOTSTRAP."""
    value = str(value or "MOD").strip().upper()
    if value == "MCIL":
        value = "BOOTSTRAP"
    if value not in MOD_TYPES:
        raise ValueError("Unknown mod type.")
    return value


class Mod:
    def __init__(
        self,
        id,
        name,
        description,
        author,
        link,
        created_at,
        updated_at,
        pretty_name,
        side,
        modtype,
        notes,
        integration_provider=None,
        integration_project_id=None,
        integration_label=None,
        integration_settings=None,
        maven_artifact_ids=None,
    ):
        self.id = id
        self.name = name
        self.description = description
        self.author = author
        self.link = link
        self.created_at = created_at
        self.updated_at = updated_at
        self.pretty_name = pretty_name
        self.side = side
        self.modtype = normalize_modtype(modtype)
        self.notes = notes
        self.maven_artifact_ids = parse_artifact_ids(maven_artifact_ids)
        if not integration_provider and self.maven_artifact_ids:
            integration_provider = MAVEN
            integration_project_id = self.maven_artifact_ids[0]
        self.integration_provider = (
            str(integration_provider).upper() if integration_provider else None
        )
        self.integration_project_id = (
            str(integration_project_id) if integration_project_id else None
        )
        self.integration_label = integration_label or (
            self.integration_provider.title()
            if self.integration_provider else None
        )
        self.integration_settings = integration_settings or ModIntegrationSettings()

    def for_maven(self, artifact_id):
        """Bind an operation to an exact project without mutating the catalog entry."""
        if not str(artifact_id).isdigit() or int(artifact_id) not in self.maven_artifact_ids:
            raise MavenConflict("The selected Maven artifact is no longer linked to this mod.")
        scoped = copy(self)
        scoped.integration_provider = MAVEN
        scoped.integration_project_id = str(int(artifact_id))
        scoped.integration_label = "Maven"
        return scoped

    @classmethod
    def _from_row(cls, row):
        return cls(
            row["id"], row["name"], row["description"], row["author"],
            row["link"], row["created_at"], row["updated_at"], row["pretty_name"],
            row["side"], row["modtype"], row.get("notes", row.get("note")),
            row.get("integration_provider"), row.get("integration_project_id"),
            row.get("integration_label"), ModIntegrationSettings.from_row(row),
            row.get("maven_artifact_ids"),
        )

    @classmethod
    def new(
        cls,
        name,
        description,
        author,
        link,
        pretty_name,
        side,
        modtype,
        notes,
        integration_provider=None,
        integration_project_id=None,
        enforce=True,
    ):
        modtype = normalize_modtype(modtype)
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        now = datetime.datetime.now()
        try:
            cur.execute(
                """INSERT INTO mods
                          (name, description, author, link, created_at,
                           updated_at, pretty_name, side, modtype, notes,
                           integration_provider, integration_project_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    name,
                    description,
                    author,
                    link,
                    now,
                    now,
                    pretty_name,
                    side,
                    modtype,
                    notes,
                    None if integration_provider == MAVEN else project_provider_key(
                        integration_provider, plugin=modtype == "PLUGIN"
                    ),
                    None if integration_provider == MAVEN else integration_project_id,
                ),
            )
            mod_id = cur.lastrowid
            if integration_provider == MAVEN:
                MavenArtifact.attach_mod(cur, integration_project_id, mod_id)
            if not enforce:
                ModBootstrapSettings.apply(cur, mod_id, False)
            conn.commit()
            return cls(
                mod_id,
                name,
                description,
                author,
                link,
                now,
                now,
                pretty_name,
                side,
                modtype,
                notes,
                integration_provider,
                integration_project_id,
                maven_artifact_ids=(integration_project_id,) if integration_provider == MAVEN else (),
            )
        except IntegrityError as error:
            conn.rollback()
            if error.errno == errorcode.ER_DUP_ENTRY:
                raise DuplicateModError(name) from error
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def update(
        id,
        name,
        description,
        author,
        link,
        pretty_name,
        side,
        modtype,
        notes,
        enforce=None,
    ):
        modtype = normalize_modtype(modtype)
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        now = datetime.datetime.now()
        try:
            cur.execute(
                """UPDATE mods
                   SET name = %s, description = %s, author = %s,
                       link = %s, updated_at = %s, pretty_name = %s,
                       side = %s, modtype = %s, notes = %s
                   WHERE id = %s""",
                (
                    name,
                    description,
                    author,
                    link,
                    now,
                    pretty_name,
                    side,
                    modtype,
                    notes,
                    id,
                ),
            )
            if enforce is not None:
                ModBootstrapSettings.apply(
                    cur, id, bool(enforce)
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def set_modtypes(ids, modtype):
        """Set one system-managed role without rewriting mod metadata."""
        modtype = normalize_modtype(modtype)
        ids = tuple(dict.fromkeys(int(value) for value in ids))
        if not ids:
            return
        conn = Database.get_connection()
        if conn is None:
            raise RuntimeError("Could not connect to the database.")
        cur = conn.cursor()
        now = datetime.datetime.now()
        try:
            cur.executemany(
                "UPDATE mods SET modtype = %s, updated_at = %s WHERE id = %s",
                [(modtype, now, mod_id) for mod_id in ids],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def _delete_maven_artifact(cur, mod_id):
        cur.execute(
            """DELETE maven_versions FROM maven_versions
               INNER JOIN maven_artifacts
                   ON maven_versions.maven_artifact_id = maven_artifacts.id
               WHERE maven_artifacts.mod_id = %s""",
            (mod_id,),
        )
        cur.execute("DELETE FROM maven_artifacts WHERE mod_id = %s", (mod_id,))

    @staticmethod
    def delete_mod(id, *, files=None):
        def load(cur, *, lock=False):
            mod_query = "SELECT name FROM mods WHERE id = %s"
            version_query = ("SELECT id, version, md5, jarmd5, updated_at "
                             "FROM modversions WHERE mod_id = %s ORDER BY id")
            if lock:
                mod_query += " FOR UPDATE"
                version_query += " FOR UPDATE"
            cur.execute(mod_query, (id,))
            mod = cur.fetchone()
            if mod is None:
                raise ModDeletionError("Mod not found.", 404)
            cur.execute(version_query, (id,))
            return mod["name"], cur.fetchall()

        if files is not None:
            with transaction() as cur:
                expected = load(cur)
            cleanup = files.prepare_delete(expected[0], [row["version"] for row in expected[1]])

        with transaction() as cur:
            slug, versions = load(cur, lock=True)
            if files is not None and (slug, versions) != expected:
                raise ModDeletionError("Mod changed during deletion. Please retry.", 409)
            Modversion.delete_rows(cur, [row["id"] for row in versions])
            cur.execute(
                "DELETE FROM mod_dependencies WHERE mod_id = %s OR dependency_mod_id = %s",
                (id, id),
            )
            cur.execute("DELETE FROM mod_bootstrap_settings WHERE mod_id = %s", (id,))
            cur.execute("DELETE FROM mod_integration_settings WHERE mod_id = %s", (id,))
            Mod._delete_maven_artifact(cur, id)
            cur.execute("DELETE FROM mods WHERE id = %s", (id,))

        if files is not None:
            return cleanup()

    @classmethod
    def _find(cls, where, parameters):
        """Use internal SQL predicates only. All lookup values are bound separately."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                f"""SELECT mods.*, {MOD_SOURCE_COLUMNS}, {SETTINGS_COLUMNS}
                    FROM mods {MOD_SOURCE_JOIN}
                    LEFT JOIN mod_integration_settings AS settings ON settings.mod_id = mods.id
                    WHERE {where}""",  # nosec B608
                parameters,
            )
            row = cur.fetchone()
            return cls._from_row(row) if row else None
        finally:
            cur.close()
            conn.close()

    @classmethod
    def get_by_id(cls, id):
        return cls._find("mods.id = %s", (id,))

    @classmethod
    def get_by_name_api(cls, name):
        return cls._find("mods.name = %s", (name,))

    @classmethod
    def get_all_api(cls):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute("SELECT * FROM mods ORDER BY id ASC")
            return [cls._from_row(project_row(row)) for row in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

    @classmethod
    def get_all(cls):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                f"""SELECT mods.*, {MOD_SOURCE_COLUMNS}
                    FROM mods {MOD_SOURCE_JOIN}
                    ORDER BY mods.id DESC"""  # nosec B608
            )
            return [cls._from_row(row) for row in (cur.fetchall() or [])]
        finally:
            cur.close()
            conn.close()

    @classmethod
    def get_by_integration(cls, provider, project_id, *, plugin=False):
        provider = str(provider).upper()
        if provider == MAVEN:
            mod = cls._find(
                "mods.id = (SELECT mod_id FROM maven_artifacts WHERE id = %s)",
                (project_id,),
            )
            return mod.for_maven(project_id) if mod else None
        return cls._find(
            "mods.integration_provider = %s AND mods.integration_project_id = %s",
            (project_provider_key(provider, plugin=plugin), str(project_id)),
        )

    @classmethod
    def link_integration(cls, id, provider, project_id, *, side=None, expected_modtype=None):
        """Attach provider metadata without replacing a mod or its versions."""
        provider = str(provider).upper()
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        now = datetime.datetime.now()
        try:
            if provider == MAVEN:
                MavenArtifact.attach_mod(cur, project_id, id)
            else:
                cur.execute(
                    """UPDATE mods
                       SET integration_provider = %s,
                           integration_project_id = %s,
                           side = COALESCE(%s, side),
                           updated_at = %s
                       WHERE id = %s
                         AND modtype = %s
                         AND integration_provider IS NULL
                         AND integration_project_id IS NULL
                         AND (%s = 'MODRINTH' OR NOT EXISTS (
                             SELECT 1 FROM maven_artifacts WHERE mod_id = mods.id
                         ))""",
                    (project_provider_key(provider, plugin=expected_modtype == "PLUGIN"), str(project_id), side, now, id,
                     expected_modtype or ("CONFIG" if provider == "GITHUB" else "MOD"), provider),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return None
            conn.commit()
        except IntegrityError as error:
            conn.rollback()
            if error.errno == errorcode.ER_DUP_ENTRY:
                raise DuplicateModError(project_id) from error
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()
        linked = cls.get_by_id(id)
        return linked.for_maven(project_id) if provider == MAVEN and linked else linked

    @classmethod
    def unlink_integration(cls, id, provider, project_id, *, version=None):
        """Detach one release or the whole project, keeping local packages and builds."""
        provider = provider.upper()
        with transaction() as cur:
            # Recheck the link under lock so a concurrent relink is never removed.
            cur.execute(
                """SELECT integration_provider, integration_project_id
                   FROM mods WHERE id = %s FOR UPDATE""", (id,),
            )
            mod = project_row(cur.fetchone())
            if not mod:
                return False
            if provider == MAVEN:
                if not str(project_id).isdigit():
                    return False
                cur.execute(
                    "SELECT id FROM maven_artifacts WHERE mod_id = %s AND id = %s FOR UPDATE",
                    (id, project_id),
                )
                if not cur.fetchone():
                    return False
                restriction = """EXISTS (
                    SELECT 1 FROM maven_versions mv
                    WHERE mv.maven_artifact_id = %s AND mv.integration_version_id = v.integration_version_id
                )"""
                parameters = (project_id,)
            else:
                if mod["integration_provider"] not in (None, provider) or mod["integration_project_id"] != project_id:
                    return False
                restriction = """NOT EXISTS (
                    SELECT 1 FROM maven_artifacts a
                    JOIN maven_versions mv ON mv.maven_artifact_id = a.id
                    WHERE a.mod_id = v.mod_id AND mv.integration_version_id = v.integration_version_id
                )"""
                parameters = ()

            version_id = None
            if version is not None:
                version_id = version["id"]
                cur.execute(
                    f"""SELECT version, integration_version_id FROM modversions v
                        WHERE id = %s AND mod_id = %s AND {restriction} FOR UPDATE""",  # nosec B608
                    (version_id, id, *parameters),
                )
                current = cur.fetchone()
                if not current or any(current[key] != version.get(key) for key in current):
                    return False

            # A tracking-only release can have a provider ID but no verified
            # download source. Never remove manual overrides or other providers.
            scope = (id, version_id, version_id, *parameters)
            cur.execute(
                f"""DELETE sources, ids FROM modversions AS v
                   LEFT JOIN modversion_download_sources AS sources
                       ON sources.modversion_id = v.id AND sources.provider = %s
                   LEFT JOIN modversion_provider_ids AS ids
                       ON ids.modversion_id = v.id AND ids.provider = %s
                   WHERE v.mod_id = %s AND (%s IS NULL OR v.id = %s)
                     AND {restriction}""",  # nosec B608
                (provider, provider, *scope),
            )
            if provider != MAVEN and not mod["integration_provider"]:
                return True
            cur.execute(
                f"""UPDATE modversions v
                   SET integration_version_id = NULL, updated_at = CURRENT_TIMESTAMP
                   WHERE mod_id = %s AND (%s IS NULL OR id = %s)
                     AND integration_version_id IS NOT NULL AND {restriction}""",  # nosec B608
                scope,
            )
            if version is not None:
                return True
            if provider == MAVEN:
                cur.execute("DELETE FROM maven_versions WHERE maven_artifact_id = %s", (project_id,))
                cur.execute("DELETE FROM maven_artifacts WHERE mod_id = %s AND id = %s", (id, project_id))
            else:
                cur.execute(
                    """UPDATE mods
                       SET integration_provider = NULL, integration_project_id = NULL,
                           updated_at = CURRENT_TIMESTAMP WHERE id = %s""",
                    (id,),
                )
                cur.execute("UPDATE mod_integration_settings SET dependency_overrides = NULL WHERE mod_id = %s", (id,))
            cur.execute(
                """DELETE s FROM mod_integration_settings s
                   JOIN mods m ON m.id = s.mod_id
                   LEFT JOIN maven_artifacts a ON a.mod_id = m.id
                   WHERE m.id = %s AND m.integration_provider IS NULL AND a.id IS NULL""",
                (id,),
            )
            return True

    @staticmethod
    def get_integration_project_ids(provider, *, plugin=False):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            provider = str(provider).upper()
            if provider == MAVEN:
                cur.execute(
                    """SELECT id AS integration_project_id FROM maven_artifacts
                       WHERE mod_id IS NOT NULL"""
                )
            else:
                cur.execute(
                    """SELECT integration_project_id FROM mods
                       WHERE integration_provider = %s""",
                    (project_provider_key(provider, plugin=plugin),),
                )
            return {
                str(row["integration_project_id"])
                for row in cur.fetchall()
                if row["integration_project_id"] is not None
            }
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def get_all_pretty_names():
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, pretty_name FROM mods ORDER BY name")
        rows = cur.fetchall()
        if rows:
            return rows
        return []

    def get_versions(self):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                f"""SELECT modversions.id, modversions.mod_id, modversions.version,
                          modversions.mcversion, modversions.modloader,
                          modversions.integration_version_id, modversions.md5,
                          modversions.jarmd5, modversions.jarfilesize,
                          modversions.filesize, modversions.created_at, modversions.updated_at,
                          {VERSION_SOURCE_COLUMNS},
                          (SELECT GROUP_CONCAT(
                                      compatibility.minecraft_version
                                      ORDER BY compatibility.minecraft_version
                                      SEPARATOR ',')
                             FROM modversion_minecraft_versions compatibility
                            WHERE compatibility.modversion_id = modversions.id)
                              AS minecraft_versions_csv
                   FROM modversions
                   JOIN mods ON mods.id = modversions.mod_id
                   {VERSION_SOURCE_JOIN}
                   WHERE modversions.mod_id = %s
                   ORDER BY modversions.id DESC""",  # nosec B608
                (self.id,),
            )
            return [
                Modversion.hydrate_minecraft_row(row)
                for row in (cur.fetchall() or [])
            ]
        finally:
            cur.close()
            conn.close()
    
    def get_versions_api(self) -> list:
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute("SELECT version FROM modversions WHERE mod_id = %s ORDER BY id ASC", (self.id,))
            return cur.fetchall()
        finally:
            cur.close()
            conn.close()

    def get_version_api(self, version):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT modversions.*,
                          (SELECT GROUP_CONCAT(
                                      compatibility.minecraft_version
                                      ORDER BY compatibility.minecraft_version
                                      SEPARATOR ',')
                             FROM modversion_minecraft_versions compatibility
                            WHERE compatibility.modversion_id = modversions.id)
                              AS minecraft_versions_csv
                   FROM modversions
                   WHERE mod_id = %s AND version = %s""",
                (self.id, version),
            )
            row = cur.fetchone()
            if row:
                return Modversion(
                    row["id"], row["mod_id"], row["version"],
                    row["mcversion"], row["md5"], row["created_at"],
                    row["updated_at"], row["filesize"],
                    modloader=row.get("modloader"),
                    integration_version_id=row.get("integration_version_id"),
                    jarmd5=row.get("jarmd5"),
                    jarfilesize=row.get("jarfilesize"),
                    minecraft_versions=row.get("minecraft_versions_csv"),
                )
            return None
        finally:
            cur.close()
            conn.close()
    
    @staticmethod
    def file_md5(path):
        """Calculate the MD5 used by Solder manifests (not a security digest)."""
        digest = hashlib.md5(usedforsecurity=False)
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def verify_file_md5(path, expected_md5, label="uploaded file"):
        expected_md5 = str(expected_md5 or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", expected_md5):
            raise UploadVerificationError(f"The client supplied an invalid MD5 for {label}.")
        actual_md5 = Mod.file_md5(path)
        if not hmac.compare_digest(actual_md5, expected_md5):
            raise UploadVerificationError(f"The MD5 verification failed for {label}.")
        return actual_md5

    @staticmethod
    def jar_directory(modtype):
        return "plugins" if str(modtype).upper() == "PLUGIN" else "mods"

    @staticmethod
    def package_jar(archive, jar, installed_name, modtype):
        """Package a verified JAR in the directory used by its loader."""
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as package:
            package.write(jar, f"{Mod.jar_directory(modtype)}/{installed_name}")

    @staticmethod
    def repackage_plugin_jar(archive, jar, expected_md5, *, raw=False):
        """Handle a direct JAR or a single mods/ JAR sent by an older upload form."""
        if raw:
            installed_name = jar.name
            archive.replace(jar)
        else:
            installed_name = Mod.single_archive_jar_path(archive, require_only_jar=True)
            if not installed_name or "/" in installed_name:
                return None
            Modversion.normalize_installed_jar_filename(installed_name)
            Mod.extract_jar_from_zip(archive, output_name=jar.name, require_only_jar=True)
        digest = (
            Mod.verify_file_md5(jar, expected_md5, "the raw JAR")
            if expected_md5 != "0" else Mod.file_md5(jar)
        )
        Mod.package_jar(archive, jar, installed_name, "PLUGIN")
        return installed_name, digest

    @staticmethod
    def _archive_jar_path(info, modtype="MOD"):
        directory = Mod.jar_directory(modtype)
        path = PurePosixPath(info.filename.replace("\\", "/"))
        if (
            not info.is_dir() and len(path.parts) >= 2 and path.parts[0] == directory
            and ".." not in path.parts and path.suffix.lower() == ".jar"
        ):
            relative = path.relative_to(directory).as_posix()
            if len(relative) <= 255:
                return relative
        return None

    @staticmethod
    def single_archive_jar_path(archive, modtype="MOD", *, require_only_jar=False):
        """Read only the ZIP index of a prepackaged upload, without extracting it."""
        try:
            with zipfile.ZipFile(archive) as package:
                first = None
                for info in package.infolist():
                    if info.is_dir():
                        continue
                    path = Mod._archive_jar_path(info, modtype)
                    if not path and not require_only_jar:
                        continue
                    if not path or first is not None:
                        return None
                    first = path
                return first
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
            return None

    @staticmethod
    def extract_jar_from_zip(
        zip_paths,
        output_name=None,
        expected_md5=None,
        require_only_jar=False,
        allow_any_jar=False,
        return_archive_path=False,
        modtype="MOD",
    ):
        """Extract one package JAR and optionally verify its MD5.

        ``require_only_jar`` is used by the legacy package maintenance scan. In
        that mode directory entries are ignored, but the JAR must be the only
        file payload in the ZIP. Normal uploads deliberately retain the older
        behaviour which permits configuration files beside the mod JAR.
        ``allow_any_jar`` supports LAUNCHER packages, whose executable JAR is
        normally at the archive root or under ``bin/`` rather than ``mods/``.
        """
        base_dir = Path(zip_paths).parent
        try:
            with zipfile.ZipFile(zip_paths, "r") as zip_ref:
                jar_files = []
                payload_files = []
                for info in zip_ref.infolist():
                    if not info.is_dir():
                        payload_files.append(info)
                    normalized = info.filename.replace("\\", "/")
                    path = PurePosixPath(normalized)
                    if (
                        not info.is_dir()
                        and path.suffix.lower() == ".jar"
                        and ".." not in path.parts
                        and (
                            allow_any_jar
                            or (
                                len(path.parts) >= 2
                                and path.parts[0] == Mod.jar_directory(modtype)
                            )
                        )
                    ):
                        jar_files.append(info)

                if len(jar_files) != 1:
                    raise UploadVerificationError(
                        "A JAR upload must contain exactly one eligible JAR."
                    )
                if require_only_jar and payload_files != jar_files:
                    raise UploadVerificationError(
                        f"The package contains files other than its single {Mod.jar_directory(modtype)} JAR."
                    )
                if jar_files[0].file_size > _MAX_UPLOAD_JAR_SIZE:
                    raise UploadVerificationError(
                        "The raw JAR exceeds the 512 MiB upload limit."
                    )

                jar_name = output_name or PurePosixPath(jar_files[0].filename).name
                safe_jar_name = secure_filename(jar_name)
                if (
                    not safe_jar_name
                    or safe_jar_name != jar_name
                    or not safe_jar_name.lower().endswith(".jar")
                ):
                    raise UploadVerificationError("The output JAR filename is invalid.")

                output_path = (base_dir / safe_jar_name).resolve()
                try:
                    output_path.relative_to(base_dir.resolve())
                except ValueError as error:
                    raise UploadVerificationError(
                        "The output JAR path is invalid."
                    ) from error
                try:
                    with zip_ref.open(jar_files[0], "r") as source, open(
                        output_path, "wb"
                    ) as target:
                        extracted_size = 0
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            extracted_size += len(chunk)
                            if extracted_size > _MAX_UPLOAD_JAR_SIZE:
                                raise UploadVerificationError(
                                    "The raw JAR exceeds the 512 MiB upload limit."
                                )
                            target.write(chunk)
                    if expected_md5 is not None:
                        Mod.verify_file_md5(output_path, expected_md5, "the raw JAR")
                except Exception:
                    output_path.unlink(missing_ok=True)
                    raise
                if return_archive_path:
                    return Mod._archive_jar_path(jar_files[0], modtype)
                return safe_jar_name
        except UploadVerificationError:
            raise
        except (OSError, RuntimeError, zipfile.BadZipFile) as error:
            raise UploadVerificationError("The uploaded package is not a valid ZIP file.") from error


    def to_json(self):
        return {
            "name": self.name,
            "pretty_name": self.pretty_name,
            "author": self.author,
            "description": self.description,
            "link": self.link,
            "side": self.side,
            "type": self.modtype,
            "modtype": self.modtype,
        }
