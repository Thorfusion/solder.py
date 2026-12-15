"""Transactional persistence used by the optional authenticated write API."""

from mysql.connector import IntegrityError, errorcode

from .compatibility import minecraft_version_storage, version_is_compatible
from .advanced_optional import ADVANCED_MODE, REQUIRED, AdvancedOptional
from .build import Build
from .database import Database, transaction as _transaction
from .mod import Mod
from .modpack import MODPACK_WITH_BOOTSTRAP_SQL, Modpack
from .mod_bootstrap_settings import ModBootstrapSettings
from .mod_integration_settings import SETTINGS_COLUMNS
from .modpack_bootstrap_settings import ModpackBootstrapSettings
from .modversion import Modversion
from .modversion_provider_id import (
    MOD_SOURCE_COLUMNS, MOD_SOURCE_JOIN, TRACKING_LINK_JOIN, TRACKING_ONLY_JOIN, project_row,
    VERSION_PROVIDER, VERSION_SOURCE_COLUMNS, VERSION_SOURCE_JOIN, ModversionProviderId, maven_artifact_ids,
)


_WRITABLE_FIELDS = {
    "modpacks": {
        "name", "slug", "user_id", "recommended", "latest", "order",
        "hidden", "private", "pinned", "enable_optionals", "enable_server",
        "optional_mode",
    },
    "builds": {
        "modpack_id", "version", "minecraft", "forge", "modloader",
        "is_published", "private", "min_java", "java_runtime", "min_memory",
        "marked",
    },
    "mods": {
        "name", "pretty_name", "description", "author", "link", "notes",
        "side", "modtype", "integration_provider", "integration_project_id",
    },
    "modversions": {
        "mod_id", "version", "mcversion", "modloader", "md5", "jarmd5",
        "jarfilesize", "filesize",
        "integration_version_id",
    },
    "clients": {"name", "uuid"},
}

_MOD_WITH_BOOTSTRAP_SQL = f"""SELECT mods.*, {MOD_SOURCE_COLUMNS}, {SETTINGS_COLUMNS},
          COALESCE(
              mod_bootstrap_settings.enforce,
              1
          ) AS enforce
   FROM mods
   {MOD_SOURCE_JOIN}
   LEFT JOIN mod_integration_settings AS settings ON settings.mod_id = mods.id
   LEFT JOIN mod_bootstrap_settings
       ON mod_bootstrap_settings.mod_id = mods.id"""

_MODVERSION_COLUMNS = f"""modversions.*, {VERSION_SOURCE_COLUMNS},
          modversion_download_overrides.jar_url AS jar_url_override,
          modversion_download_overrides.installed_jar_filename,
          (SELECT GROUP_CONCAT(compatibility.minecraft_version
                               ORDER BY compatibility.minecraft_version SEPARATOR ',')
             FROM modversion_minecraft_versions compatibility
            WHERE compatibility.modversion_id = modversions.id) AS minecraft_versions_csv"""
_MODVERSION_FROM = f""" FROM modversions
   INNER JOIN mods ON mods.id = modversions.mod_id
   {VERSION_SOURCE_JOIN}
   LEFT JOIN modversion_download_overrides
       ON modversion_download_overrides.modversion_id = modversions.id"""
_MODVERSION_SQL = "SELECT " + _MODVERSION_COLUMNS + _MODVERSION_FROM


class WriteApiProblem(ValueError):
    def __init__(self, message, status=422):
        self.status = status
        super().__init__(message)


class WriteApiStore:
    @staticmethod
    def _mod_row(row):
        if row:
            row["maven_artifact_ids"] = maven_artifact_ids(row.get("maven_artifact_ids"))
        return row

    @staticmethod
    def _one(query, parameters=()):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(query, parameters)
            rows = cur.fetchall()
            if len(rows) > 1:
                raise WriteApiProblem(
                    "Multiple records match this request. Select the exact record in management.",
                    409,
                )
            return rows[0] if rows else None
        finally:
            cur.close()
            conn.close()

    @classmethod
    def get_modpack(cls, slug):
        return cls._one(
            MODPACK_WITH_BOOTSTRAP_SQL + " WHERE modpacks.slug = %s",
            (slug,),
        )

    @classmethod
    def get_build(cls, modpack_id, version):
        return cls._one(
            "SELECT * FROM builds WHERE modpack_id = %s AND version = %s",
            (modpack_id, version),
        )

    @classmethod
    def get_mod(cls, slug):
        return cls._mod_row(cls._one(
            _MOD_WITH_BOOTSTRAP_SQL + " WHERE mods.name = %s",
            (slug,),
        ))

    @classmethod
    def get_modversion(cls, mod_id, version):
        row = cls._one(
            _MODVERSION_SQL + " WHERE modversions.mod_id = %s AND modversions.version = %s LIMIT 2",
            (mod_id, version),
        )
        return Modversion.hydrate_minecraft_row(row)

    @staticmethod
    def integration_versions(mod_id, version=None):
        """Read the local catalog and verified provider hashes without fetching releases."""
        query = f"""SELECT {_MODVERSION_COLUMNS},
                       tracking_link.modversion_id IS NOT NULL AS tracking_only,
                       source.filename AS source_filename, source.md5 AS source_md5,
                       source.sha1 AS source_sha1, source.sha512 AS source_sha512
                    {_MODVERSION_FROM}
                    {TRACKING_ONLY_JOIN}
                    LEFT JOIN modversion_download_sources AS source
                      ON source.modversion_id = modversions.id
                     AND source.provider = {VERSION_PROVIDER}
                     AND tracking_link.modversion_id IS NULL
                    WHERE modversions.mod_id = %s"""  # nosec B608
        params = [mod_id]
        if version is not None:
            query += " AND modversions.version = %s LIMIT 2"
            params.append(version)
        else:
            query += " ORDER BY modversions.id DESC"
        with _transaction() as cur:
            cur.execute(query, tuple(params))
            rows = cur.fetchall()
        if version is not None and len(rows) > 1:
            raise WriteApiProblem("Multiple records match this version.", 409)
        return [Modversion.hydrate_minecraft_row(row) for row in rows]

    @staticmethod
    def _version_by_id(cur, version_id, *, lock=False):
        cur.execute(
            _MODVERSION_SQL + " WHERE modversions.id = %s" + (" FOR UPDATE" if lock else ""),
            (version_id,),
        )
        return Modversion.hydrate_minecraft_row(cur.fetchone())

    @classmethod
    def get_client(cls, uuid):
        return cls._one("SELECT * FROM clients WHERE uuid = %s", (uuid,))

    @staticmethod
    def _insert(cur, table, values):
        columns = list(values)
        if table not in _WRITABLE_FIELDS or not set(columns).issubset(
            _WRITABLE_FIELDS[table]
        ):
            raise WriteApiProblem("Unsupported database write.", 500)
        placeholders = ", ".join(["%s"] * len(columns))
        quoted_columns = ", ".join(
            f"`{column}`" if column == "order" else column for column in columns
        )
        # Identifiers are allowlisted above and all values remain bound.
        cur.execute(
            f"INSERT INTO {table} ({quoted_columns}) VALUES ({placeholders})",  # nosec B608
            tuple(values[column] for column in columns),
        )
        return cur.lastrowid

    @staticmethod
    def _update(cur, table, row_id, values):
        if not values:
            return
        if table not in _WRITABLE_FIELDS or not set(values).issubset(
            _WRITABLE_FIELDS[table]
        ):
            raise WriteApiProblem("Unsupported database write.", 500)
        assignments = ", ".join(
            f"`{column}` = %s" if column == "order" else f"{column} = %s"
            for column in values
        )
        # Identifiers are allowlisted above and all values remain bound.
        cur.execute(
            f"UPDATE {table} SET {assignments} WHERE id = %s",  # nosec B608
            (*values.values(), row_id),
        )

    @staticmethod
    def _duplicate(error, message):
        if isinstance(error, IntegrityError) and error.errno == errorcode.ER_DUP_ENTRY:
            raise WriteApiProblem(message) from error
        raise error

    @staticmethod
    def _grant_modpack_access(cur, user_id, modpack_id):
        """Keep solder.py's relation and Technic's CSV permission in sync."""
        cur.execute(
            """INSERT INTO user_modpack (user_id, modpack_id)
               VALUES (%s, %s)""",
            (user_id, modpack_id),
        )
        cur.execute(
            """UPDATE user_permissions
               SET modpacks = CASE
                   WHEN FIND_IN_SET(%s, COALESCE(modpacks, '')) > 0 THEN modpacks
                   WHEN COALESCE(modpacks, '') = '' THEN CAST(%s AS CHAR)
                   ELSE CONCAT(modpacks, ',', %s)
               END
               WHERE user_id = %s""",
            (modpack_id, modpack_id, modpack_id, user_id),
        )

    @classmethod
    def create_modpack(cls, values, user_id):
        values = dict(values)
        remove_unlisted_mod_files = values.pop(
            "remove_unlisted_mod_files", False
        )
        always_hash_files = values.pop("always_hash_files", False)
        try:
            with _transaction() as cur:
                modpack_id = cls._insert(cur, "modpacks", {**values, "user_id": user_id})
                if remove_unlisted_mod_files or always_hash_files:
                    ModpackBootstrapSettings.apply(
                        cur,
                        modpack_id,
                        remove_unlisted_mod_files,
                        always_hash_files,
                    )
                cls._grant_modpack_access(cur, user_id, modpack_id)
                cur.execute(
                    MODPACK_WITH_BOOTSTRAP_SQL + " WHERE modpacks.id = %s",
                    (modpack_id,),
                )
                return cur.fetchone()
        except IntegrityError as error:
            cls._duplicate(error, "A modpack with that name or slug already exists.")

    @classmethod
    def update_modpack(cls, modpack, values):
        values = dict(values)
        remove_unlisted_mod_files = values.pop(
            "remove_unlisted_mod_files", None
        )
        always_hash_files = values.pop("always_hash_files", None)
        try:
            with _transaction() as cur:
                cls._update(cur, "modpacks", modpack["id"], values)
                if values.get("optional_mode") == ADVANCED_MODE:
                    AdvancedOptional.normalize_loader_choices(cur, modpack_id=modpack["id"])
                if (remove_unlisted_mod_files is not None or
                        always_hash_files is not None):
                    ModpackBootstrapSettings.apply(
                        cur,
                        modpack["id"],
                        modpack.get("remove_unlisted_mod_files", False)
                        if remove_unlisted_mod_files is None
                        else remove_unlisted_mod_files,
                        modpack.get("always_hash_files", False)
                        if always_hash_files is None
                        else always_hash_files,
                    )
                cur.execute(
                    MODPACK_WITH_BOOTSTRAP_SQL + " WHERE modpacks.id = %s",
                    (modpack["id"],),
                )
                return cur.fetchone()
        except IntegrityError as error:
            cls._duplicate(error, "A modpack with that name or slug already exists.")

    @classmethod
    def clone_modpack(cls, source, values, user_id):
        values = dict(values)
        remove_unlisted_mod_files = values.pop(
            "remove_unlisted_mod_files",
            source.get("remove_unlisted_mod_files", False),
        )
        always_hash_files = values.pop(
            "always_hash_files",
            source.get("always_hash_files", False),
        )
        try:
            with _transaction() as cur:
                new_values = {
                    "name": values["name"],
                    "slug": values["slug"],
                    "user_id": user_id,
                    "recommended": source.get("recommended"),
                    "latest": source.get("latest"),
                    "order": values.get("order", source.get("order", 0)),
                    "hidden": values.get("hidden", 0),
                    "private": values.get("private", source.get("private", 0)),
                    "pinned": values.get("pinned", 0),
                    "enable_optionals": values.get(
                        "enable_optionals", source.get("enable_optionals", 0)
                    ),
                    "enable_server": values.get(
                        "enable_server", source.get("enable_server", 0)
                    ),
                    "optional_mode": source.get("optional_mode", 0),
                }
                modpack_id = cls._insert(cur, "modpacks", new_values)
                if remove_unlisted_mod_files or always_hash_files:
                    ModpackBootstrapSettings.apply(
                        cur,
                        modpack_id,
                        remove_unlisted_mod_files,
                        always_hash_files,
                    )
                cls._grant_modpack_access(cur, user_id, modpack_id)
                cur.execute(
                    "SELECT * FROM builds WHERE modpack_id = %s ORDER BY id",
                    (source["id"],),
                )
                for build in cur.fetchall() or []:
                    old_build_id = build.pop("id")
                    build.pop("created_at", None)
                    build.pop("updated_at", None)
                    build["modpack_id"] = modpack_id
                    new_build_id = cls._insert(cur, "builds", build)
                    cur.execute(
                        """SELECT id, modversion_id, optional
                           FROM build_modversion WHERE build_id = %s
                           ORDER BY id""",
                        (old_build_id,),
                    )
                    memberships = cur.fetchall() or []
                    membership_ids = {}
                    if memberships:
                        for membership in memberships:
                            cur.execute(
                                """INSERT INTO build_modversion
                                          (modversion_id, build_id, optional)
                                   VALUES (%s, %s, %s)""",
                                (
                                    membership["modversion_id"],
                                    new_build_id,
                                    membership.get("optional", 0),
                                ),
                            )
                            membership_ids[membership["id"]] = cur.lastrowid
                    AdvancedOptional.clone_build(
                        cur, old_build_id, new_build_id, membership_ids
                    )
                cur.execute(
                    MODPACK_WITH_BOOTSTRAP_SQL + " WHERE modpacks.id = %s",
                    (modpack_id,),
                )
                return cur.fetchone()
        except IntegrityError as error:
            cls._duplicate(error, "A modpack with that name or slug already exists.")

    @staticmethod
    def delete_modpack(modpack_id):
        with _transaction() as cur:
            cur.execute("SELECT id FROM builds WHERE modpack_id = %s", (modpack_id,))
            build_ids = [row["id"] for row in (cur.fetchall() or [])]
            if build_ids:
                for build_id in build_ids:
                    Build.delete_related_rows(cur, build_id)
            cur.execute("DELETE FROM builds WHERE modpack_id = %s", (modpack_id,))
            Modpack.delete_related_rows(cur, modpack_id)
            cur.execute("DELETE FROM modpacks WHERE id = %s", (modpack_id,))

    @classmethod
    def create_build(cls, modpack_id, values, clone_source=None):
        with _transaction() as cur:
            cur.execute(
                """SELECT id FROM builds
                   WHERE modpack_id = %s AND version = %s FOR UPDATE""",
                (modpack_id, values["version"]),
            )
            if cur.fetchone():
                raise WriteApiProblem("Build version already exists for this modpack.")
            build_id = cls._insert(cur, "builds", {"modpack_id": modpack_id, **values})
            if clone_source:
                cur.execute(
                    """SELECT id, modversion_id, optional
                       FROM build_modversion
                       WHERE build_id = %s ORDER BY id""",
                    (clone_source["id"],),
                )
                membership_ids = {}
                for membership in cur.fetchall() or []:
                    cur.execute(
                        """INSERT INTO build_modversion
                                  (modversion_id, build_id, optional)
                           VALUES (%s, %s, %s)""",
                        (
                            membership["modversion_id"],
                            build_id,
                            membership.get("optional", 0),
                        ),
                    )
                    membership_ids[membership["id"]] = cur.lastrowid
                AdvancedOptional.clone_build(
                    cur, clone_source["id"], build_id, membership_ids
                )
            cur.execute("SELECT * FROM builds WHERE id = %s", (build_id,))
            return cur.fetchone()

    @classmethod
    def update_build(cls, build, values):
        with _transaction() as cur:
            if "version" in values and values["version"] != build["version"]:
                cur.execute(
                    """SELECT id FROM builds
                       WHERE modpack_id = %s AND version = %s AND id <> %s""",
                    (build["modpack_id"], values["version"], build["id"]),
                )
                if cur.fetchone():
                    raise WriteApiProblem(
                        "Build version already exists for this modpack."
                    )
            cls._update(cur, "builds", build["id"], values)
            cur.execute("SELECT * FROM builds WHERE id = %s", (build["id"],))
            return cur.fetchone()

    @staticmethod
    def delete_build(build_id):
        with _transaction() as cur:
            Build.delete_related_rows(cur, build_id)
            cur.execute("DELETE FROM builds WHERE id = %s", (build_id,))

    @staticmethod
    def _compatible(build, modversion):
        return version_is_compatible(
            modversion.get("mcversion"),
            modversion.get("modloader"),
            build["minecraft"],
            build.get("modloader") or ("FORGE" if build.get("forge") else None),
            modversion.get("minecraft_versions_csv")
            or modversion.get("minecraft_versions"),
        )

    @staticmethod
    def _lock_build_release(cur, mod_id, version_id):
        # Imports and build assignments commit separately. An import rollback
        # must see this membership or finish removing the release first.
        cur.execute(
            "SELECT id FROM modversions WHERE id = %s AND mod_id = %s FOR UPDATE",
            (version_id, mod_id),
        )
        if cur.fetchone() is None:
            raise WriteApiProblem("The selected release no longer exists.", 409)

    @classmethod
    def add_build_mod(cls, build, mod, modversion, optional, *, resolve_dependencies=True):
        if not cls._compatible(build, modversion):
            raise WriteApiProblem(
                "The selected mod version is not compatible with this build."
            )
        with _transaction() as cur:
            cls._lock_build_release(cur, mod["id"], modversion["id"])
            cur.execute(
                """SELECT build_modversion.id, modversions.mod_id
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   WHERE build_modversion.build_id = %s
                     AND modversions.mod_id = %s
                   LIMIT 1 FOR UPDATE""",
                (build["id"], mod["id"]),
            )
            existing = cur.fetchone()
            if existing:
                raise WriteApiProblem(
                    "Another version of this mod is already in the build. "
                    "Use PUT to update it."
                )
            cur.execute(
                """INSERT INTO build_modversion
                          (modversion_id, build_id, optional)
                   VALUES (%s, %s, %s)""",
                (modversion["id"], build["id"], int(optional)),
            )
            if not resolve_dependencies:
                return []
            return Modversion._add_required_dependencies(
                cur,
                build["id"],
                build["minecraft"],
                mod["id"],
                build.get("modloader") or ("FORGE" if build.get("forge") else None),
            )

    @classmethod
    def update_build_mod(cls, build, mod, modversion, optional=None, *, resolve_dependencies=True):
        if not cls._compatible(build, modversion):
            raise WriteApiProblem(
                "The selected mod version is not compatible with this build."
            )
        with _transaction() as cur:
            cls._lock_build_release(cur, mod["id"], modversion["id"])
            cur.execute(
                """SELECT build_modversion.id, build_modversion.optional
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   WHERE build_modversion.build_id = %s
                     AND modversions.mod_id = %s
                   LIMIT 1 FOR UPDATE""",
                (build["id"], mod["id"]),
            )
            membership = cur.fetchone()
            if membership is None:
                raise WriteApiProblem("Mod not in this build.", 404)
            cur.execute(
                """UPDATE build_modversion
                   SET modversion_id = %s, optional = %s
                   WHERE id = %s""",
                (
                    modversion["id"],
                    membership["optional"] if optional is None else int(optional),
                    membership["id"],
                ),
            )
            if optional is not None and int(optional) == REQUIRED:
                AdvancedOptional.normalize_loader_choices(cur, build_id=build["id"])
            if not resolve_dependencies:
                return []
            return Modversion._add_required_dependencies(
                cur,
                build["id"],
                build["minecraft"],
                mod["id"],
                build.get("modloader") or ("FORGE" if build.get("forge") else None),
            )

    @staticmethod
    def remove_build_mod(build_id, mod_id):
        with _transaction() as cur:
            cur.execute(
                """SELECT build_modversion.id,
                          build_optional_group_items.group_id
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   LEFT JOIN build_optional_group_items
                       ON build_optional_group_items.build_modversion_id =
                          build_modversion.id
                   WHERE build_modversion.build_id = %s
                     AND modversions.mod_id = %s
                   LIMIT 1 FOR UPDATE""",
                (build_id, mod_id),
            )
            membership = cur.fetchone()
            if membership is None:
                raise WriteApiProblem("Mod not in this build.", 404)
            cur.execute(
                "DELETE FROM build_optional_group_items "
                "WHERE build_modversion_id = %s",
                (membership["id"],),
            )
            AdvancedOptional.normalize_group(cur, membership.get("group_id"))
            cur.execute(
                "DELETE FROM build_modversion WHERE id = %s",
                (membership["id"],),
            )

    @classmethod
    def create_mod(cls, values, dependency_identifiers=None):
        values = dict(values)
        enforce = values.pop("enforce", True)
        try:
            with _transaction() as cur:
                mod_id = cls._insert(cur, "mods", values)
                if not enforce:
                    ModBootstrapSettings.apply(cur, mod_id, False)
                if dependency_identifiers is not None:
                    cls._sync_dependencies(cur, mod_id, dependency_identifiers)
                cur.execute(
                    _MOD_WITH_BOOTSTRAP_SQL + " WHERE mods.id = %s",
                    (mod_id,),
                )
                return cls._mod_row(cur.fetchone())
        except IntegrityError as error:
            cls._duplicate(error, "A mod with that slug already exists.")

    @classmethod
    def update_mod(cls, mod, values, dependency_identifiers=None):
        values = dict(values)
        enforce = values.pop("enforce", None)
        try:
            with _transaction() as cur:
                if "name" in values and values["name"] != mod["name"]:
                    cur.execute(
                        "SELECT 1 FROM modversions WHERE mod_id = %s LIMIT 1",
                        (mod["id"],),
                    )
                    if cur.fetchone():
                        raise WriteApiProblem(
                            "A mod slug cannot be changed after versions exist.", 409
                        )
                cls._update(cur, "mods", mod["id"], values)
                if enforce is not None:
                    ModBootstrapSettings.apply(
                        cur, mod["id"], enforce
                    )
                if dependency_identifiers is not None:
                    cls._sync_dependencies(cur, mod["id"], dependency_identifiers)
                cur.execute(
                    _MOD_WITH_BOOTSTRAP_SQL + " WHERE mods.id = %s",
                    (mod["id"],),
                )
                return cls._mod_row(cur.fetchone())
        except IntegrityError as error:
            cls._duplicate(error, "A mod with that slug already exists.")

    @staticmethod
    def delete_mod(mod_id, *, files=None):
        return Mod.delete_mod(mod_id, files=files)

    @staticmethod
    def _sync_dependencies(cur, mod_id, identifiers):
        identifiers = list(identifiers)
        if len(identifiers) != len({(type(value).__name__, str(value)) for value in identifiers}):
            raise WriteApiProblem("Dependencies must not contain duplicates.")

        dependency_ids = []
        for identifier in identifiers:
            if isinstance(identifier, int) and not isinstance(identifier, bool):
                cur.execute("SELECT id FROM mods WHERE id = %s", (identifier,))
            elif isinstance(identifier, str) and identifier:
                cur.execute("SELECT id FROM mods WHERE name = %s", (identifier,))
            else:
                raise WriteApiProblem(
                    "Each dependency must be a mod ID or mod slug."
                )
            row = cur.fetchone()
            if row is None:
                raise WriteApiProblem(f'Dependency "{identifier}" does not exist.')
            if row["id"] == mod_id:
                raise WriteApiProblem("A mod cannot depend on itself.")
            dependency_ids.append(row["id"])

        cur.execute("SELECT mod_id, dependency_mod_id FROM mod_dependencies")
        graph = {}
        for relationship in cur.fetchall() or []:
            graph.setdefault(relationship["mod_id"], set()).add(
                relationship["dependency_mod_id"]
            )
        graph[mod_id] = set(dependency_ids)
        pending = list(dependency_ids)
        visited = set()
        while pending:
            current = pending.pop()
            if current == mod_id:
                raise WriteApiProblem(
                    "The dependencies would create a dependency cycle."
                )
            if current in visited:
                continue
            visited.add(current)
            pending.extend(graph.get(current, ()))

        cur.execute("DELETE FROM mod_dependencies WHERE mod_id = %s", (mod_id,))
        if dependency_ids:
            cur.executemany(
                """INSERT INTO mod_dependencies (mod_id, dependency_mod_id)
                   VALUES (%s, %s)""",
                [(mod_id, dependency_id) for dependency_id in dependency_ids],
            )

    @classmethod
    def sync_dependencies(cls, mod_id, identifiers):
        with _transaction() as cur:
            cls._sync_dependencies(cur, mod_id, identifiers)

    @classmethod
    def create_modversion(cls, mod_id, values):
        values = dict(values)
        stored_mcversion, minecraft_versions = minecraft_version_storage(
            values.pop("mcversion", None)
        )
        values["mcversion"] = stored_mcversion
        override_specified = "jar_url_override" in values
        jar_url_override = values.pop("jar_url_override", None)
        if override_specified:
            try:
                jar_url_override = Modversion.normalize_jar_url_override(
                    jar_url_override
                )
                if jar_url_override is not None:
                    values["jarfilesize"] = Modversion.verify_jar_url_override(
                        jar_url_override, values.get("jarmd5")
                    )
            except ValueError as error:
                raise WriteApiProblem(str(error)) from error
        if jar_url_override and not Modversion.JAR_MD5_PATTERN.fullmatch(
            str(values.get("jarmd5") or "").strip()
        ):
            raise WriteApiProblem(
                "A JAR override requires a verified JAR MD5."
            )
        if (
            values.get("jarfilesize") is not None
            and Modversion.JAR_MD5_PATTERN.fullmatch(
                str(values.get("jarmd5") or "").strip()
            ) is None
        ):
            raise WriteApiProblem(
                "A JAR filesize requires a valid JAR MD5."
            )
        try:
            with _transaction() as cur:
                cur.execute(
                    """SELECT id FROM modversions
                       WHERE mod_id = %s AND version = %s FOR UPDATE""",
                    (mod_id, values["version"]),
                )
                if cur.fetchone():
                    raise WriteApiProblem("Version already exists for this mod.")
                version_id = cls._insert(
                    cur, "modversions", {"mod_id": mod_id, **values}
                )
                Modversion._store_minecraft_versions(
                    cur, version_id, minecraft_versions, replace=False
                )
                if override_specified:
                    Modversion._store_jar_url_override(
                        cur, version_id, jar_url_override
                    )
                Modversion.promote_parent_mod_for_jar_md5(
                    cur, mod_id, values.get("jarmd5")
                )
                return cls._version_by_id(cur, version_id)
        except IntegrityError as error:
            cls._duplicate(error, "Version already exists for this mod.")

    @classmethod
    def update_modversion(cls, modversion, values):
        values = dict(values)
        minecraft_versions = None
        if "mcversion" in values:
            stored_mcversion, minecraft_versions = minecraft_version_storage(
                values["mcversion"]
            )
        override_specified = "jar_url_override" in values
        jar_url_override = values.pop("jar_url_override", None)
        if override_specified:
            try:
                jar_url_override = Modversion.normalize_jar_url_override(
                    jar_url_override
                )
            except ValueError as error:
                raise WriteApiProblem(str(error)) from error
        effective_override = (
            jar_url_override
            if override_specified
            else modversion.get("jar_url_override")
        )
        effective_jar_md5 = values.get("jarmd5", modversion.get("jarmd5"))
        previous_md5 = str(modversion.get("jarmd5") or "").strip().lower()
        changed_jar = str(effective_jar_md5 or "").strip().lower() != previous_md5
        if changed_jar:
            # Repeating the existing hash must keep its verified size.
            values.setdefault("jarfilesize", None)
        verified_override = bool(
            effective_override
            and (override_specified or "jarmd5" in values)
        )
        if verified_override:
            try:
                values["jarfilesize"] = Modversion.verify_jar_url_override(
                    effective_override, effective_jar_md5
                )
            except ValueError as error:
                raise WriteApiProblem(str(error)) from error
        with _transaction() as cur:
            compatibility = dict(modversion)
            compatibility.update(values)
            if effective_override and not Modversion.JAR_MD5_PATTERN.fullmatch(
                str(compatibility.get("jarmd5") or "").strip()
            ):
                raise WriteApiProblem(
                    "A JAR override requires a verified JAR MD5."
                )
            if (
                compatibility.get("jarfilesize") is not None
                and Modversion.JAR_MD5_PATTERN.fullmatch(
                    str(compatibility.get("jarmd5") or "").strip()
                ) is None
            ):
                raise WriteApiProblem(
                    "A JAR filesize requires a valid JAR MD5."
                )
            cur.execute(
                f"""SELECT modversions.jarmd5,
                          ({VERSION_PROVIDER} IN ('MODRINTH', 'MAVEN')
                           AND modversions.integration_version_id IS NOT NULL
                           AND tracking_link.modversion_id IS NULL) AS verified_release,
                          modversion_download_overrides.jar_url
                              AS jar_url_override
                   FROM modversions
                   INNER JOIN mods ON mods.id = modversions.mod_id
                   {TRACKING_LINK_JOIN}
                   LEFT JOIN modversion_download_overrides
                       ON modversion_download_overrides.modversion_id =
                          modversions.id
                   WHERE modversions.id = %s FOR UPDATE""",  # nosec B608
                (modversion["id"],),
            )
            locked = cur.fetchone()
            if locked is None:
                raise WriteApiProblem(
                    "The selected mod version no longer exists.", 404
                )
            if verified_override or "jarmd5" in values:
                locked_md5 = str(locked.get("jarmd5") or "").strip().lower()
                if locked_md5 != previous_md5:
                    raise WriteApiProblem(
                        "The stored JAR MD5 changed during the update. Try again.",
                        409,
                    )
            if changed_jar and locked["verified_release"]:
                raise WriteApiProblem(
                    "Unlink this release before changing the JAR MD5. "
                    "Link it again to verify the new JAR against the provider.", 409,
                )
            cur.execute(
                """SELECT builds.minecraft, builds.forge, builds.modloader
                   FROM build_modversion
                   INNER JOIN builds ON build_modversion.build_id = builds.id
                   WHERE build_modversion.modversion_id = %s""",
                (modversion["id"],),
            )
            for build in cur.fetchall() or []:
                if not cls._compatible(build, compatibility):
                    raise WriteApiProblem(
                        "The updated compatibility would exclude a build using this version.",
                        409,
                    )
            if minecraft_versions is not None:
                values["mcversion"] = stored_mcversion
            cls._update(cur, "modversions", modversion["id"], values)
            if minecraft_versions is not None:
                Modversion._store_minecraft_versions(
                    cur, modversion["id"], minecraft_versions
                )
            if override_specified:
                Modversion._store_jar_url_override(
                    cur, modversion["id"], jar_url_override
                )
            Modversion.promote_parent_mod_for_jar_md5(
                cur, modversion["mod_id"], values.get("jarmd5")
            )
            return cls._version_by_id(cur, modversion["id"])

    @classmethod
    def link_provider_version(
        cls, mod, version, release_id, source, *, jar, tracking_only, r2_client, r2_bucket,
    ):
        """Commit the release, local JAR metadata and its delivery policy together."""
        with _transaction() as cur:
            if mod.get("integration_provider") == "MAVEN":
                cur.execute(
                    """SELECT mods.name, mods.modtype, 'MAVEN' AS integration_provider,
                              CAST(a.id AS CHAR) AS integration_project_id
                       FROM mods JOIN maven_artifacts a ON a.mod_id = mods.id
                       JOIN maven_versions mv ON mv.maven_artifact_id = a.id
                       WHERE mods.id = %s AND a.id = %s AND mv.integration_version_id = %s
                       FOR UPDATE""",
                    (mod["id"], mod["integration_project_id"], release_id),
                )
            else:
                cur.execute(
                    """SELECT name, modtype, integration_provider, integration_project_id
                       FROM mods WHERE id = %s FOR UPDATE""", (mod["id"],),
                )
            parent = project_row(cur.fetchone())
            current = cls._version_by_id(cur, version["id"], lock=True)
            if not parent or not current:
                raise WriteApiProblem("The selected mod version no longer exists.", 404)
            fields = ("mod_id", "version", "md5", "jarmd5", "mcversion", "minecraft_versions_csv", "modloader")
            if any(parent[key] != mod.get(key) for key in parent) or any(
                current.get(key) != version.get(key) for key in fields
            ):
                raise WriteApiProblem("The mod or version changed during verification.", 409)
            if current.get("integration_version_id") not in (None, "", release_id):
                raise WriteApiProblem("This version is already linked to a different release.", 409)
            try:
                cls._update(cur, "modversions", version["id"], {
                    "integration_version_id": release_id,
                    "jarmd5": jar.hashes["md5"],
                    "jarfilesize": jar.size,
                })
            except IntegrityError as error:
                if error.errno == errorcode.ER_DUP_ENTRY:
                    raise WriteApiProblem(
                        "Another local version already uses this release.", 409
                    ) from error
                raise
            provider = parent["integration_provider"]
            if tracking_only:
                ModversionProviderId.store(
                    cur, version["id"], provider, parent["integration_project_id"], release_id
                )
            else:
                cur.execute(
                    "DELETE FROM modversion_provider_ids WHERE modversion_id = %s AND provider = %s",
                    (version["id"], provider),
                )
            if source and not tracking_only:
                Modversion._store_download_source(cur, version["id"], source)
            else:
                cur.execute(
                    "DELETE FROM modversion_download_sources WHERE modversion_id = %s AND provider = %s",
                    (version["id"], provider),
                )
            if jar.archive_jar_path:
                Modversion.store_archive_jar_path(cur, version["id"], version["md5"], jar.archive_jar_path)
            jar.publish(r2_client, r2_bucket)
            return cls._version_by_id(cur, version["id"])

    @staticmethod
    def delete_modversion(modversion_id, *, files=None):
        return Modversion.delete_modversion(
            modversion_id, require_unused=True, files=files
        )

    @classmethod
    def create_client(cls, values):
        try:
            with _transaction() as cur:
                client_id = cls._insert(cur, "clients", values)
                cur.execute("SELECT * FROM clients WHERE id = %s", (client_id,))
                return cur.fetchone()
        except IntegrityError as error:
            cls._duplicate(error, "A client with that name or UUID already exists.")

    @classmethod
    def update_client(cls, client, values, modpack_ids=None):
        try:
            with _transaction() as cur:
                cls._update(cur, "clients", client["id"], values)
                if modpack_ids is not None:
                    if modpack_ids:
                        placeholders = ", ".join(["%s"] * len(modpack_ids))
                        # Only the number of bound placeholders is dynamic.
                        cur.execute(
                            f"SELECT id FROM modpacks WHERE id IN ({placeholders})",  # nosec B608
                            tuple(modpack_ids),
                        )
                        existing = {row["id"] for row in (cur.fetchall() or [])}
                        if existing != set(modpack_ids):
                            raise WriteApiProblem(
                                "One or more selected modpacks do not exist."
                            )
                    cur.execute(
                        "DELETE FROM client_modpack WHERE client_id = %s",
                        (client["id"],),
                    )
                    if modpack_ids:
                        cur.executemany(
                            """INSERT INTO client_modpack (client_id, modpack_id)
                               VALUES (%s, %s)""",
                            [(client["id"], modpack_id) for modpack_id in modpack_ids],
                        )
                cur.execute("SELECT * FROM clients WHERE id = %s", (client["id"],))
                return cur.fetchone()
        except IntegrityError as error:
            cls._duplicate(error, "A client with that name already exists.")

    @staticmethod
    def delete_client(client_id):
        with _transaction() as cur:
            cur.execute("DELETE FROM client_modpack WHERE client_id = %s", (client_id,))
            cur.execute("DELETE FROM clients WHERE id = %s", (client_id,))
