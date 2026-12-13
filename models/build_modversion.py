from dataclasses import dataclass

from flask import flash

from .build import Build
from .compatibility import primary_modloader
from .database import Database
from .mod_dependency import ModDependency
from .modversion_provider_id import (
    BUILD_CANDIDATE_FILTER, MOD_SOURCE_COLUMNS, MOD_SOURCE_JOIN, STORED_RELEASE_FILTER,
    VERSION_SOURCE_COLUMNS, VERSION_SOURCE_JOIN, maven_artifact_ids,
)


class BuildUpdateConflict(ValueError):
    """The requested replacements no longer match the build."""


# Keep entries without a compatible stored version visible for provider checks.
_UPDATE_CANDIDATES_SQL = f"""
    SELECT build_modversion.id AS membership_id,
           current.id AS current_version_id, current.mod_id, current.version,
           current.mcversion, current.modloader, current.integration_version_id,
           mods.name, mods.pretty_name, mods.modtype,
           {MOD_SOURCE_COLUMNS},
           builds.minecraft AS build_minecraft,
           COALESCE(builds.modloader, IF(builds.forge <> '', 'FORGE', NULL)) AS build_modloader,
           candidate.id AS replacement_version_id,
           candidate.version AS replacement_version,
           candidate.mcversion AS replacement_mcversion,
           candidate.modloader AS replacement_modloader,
           candidate.integration_version_id AS replacement_integration_version_id
    FROM build_modversion
    INNER JOIN modversions AS current ON build_modversion.modversion_id = current.id
    INNER JOIN mods ON current.mod_id = mods.id
    INNER JOIN builds ON build_modversion.build_id = builds.id
    {MOD_SOURCE_JOIN}
    LEFT JOIN modversions AS candidate
           ON candidate.mod_id = current.mod_id
          AND candidate.mcversion IS NOT NULL
          AND candidate.mcversion <> ''
          AND {BUILD_CANDIDATE_FILTER}
          AND (
               candidate.mcversion = builds.minecraft
               OR FIND_IN_SET(builds.minecraft, candidate.mcversion) > 0
               OR (
                   candidate.mcversion = 'MULTI'
                   AND EXISTS (
                       SELECT 1 FROM modversion_minecraft_versions compatibility
                       WHERE compatibility.modversion_id = candidate.id
                         AND compatibility.minecraft_version = builds.minecraft
                   )
               )
          )
          AND ((builds.modloader IS NULL AND COALESCE(builds.forge, '') = '')
               OR FIND_IN_SET(COALESCE(builds.modloader, 'FORGE'), candidate.modloader) > 0
               OR candidate.modloader IS NULL)
    WHERE build_modversion.build_id = %s"""
_UPDATE_ORDER = " ORDER BY build_modversion.id, candidate.id DESC"


@dataclass
class BuildEditorData:
    packbuild: Build
    packbuildname: str
    listmod: list[dict]
    listmodversions: list[dict]
    buildlist: list[dict]
    optional_mode: int = 0


class Build_modversion:
    def __init__(self, id, modversion_id, build_id, created_at, updated_at, optional):
        self.id = id
        self.modversion_id = modversion_id
        self.build_id = build_id
        self.created_at = created_at
        self.updated_at = updated_at
        self.optional = optional

    @staticmethod
    def delete_build_modversion(id, build_id):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                "SELECT id FROM build_modversion WHERE id = %s AND build_id = %s",
                (id, build_id),
            )
            if cur.fetchone() is None:
                raise ValueError("The selected build package no longer exists.")
            cur.execute(
                "SELECT group_id FROM build_optional_group_items "
                "WHERE build_modversion_id = %s",
                (id,),
            )
            optional_item = cur.fetchone()
            cur.execute(
                "DELETE FROM build_optional_group_items "
                "WHERE build_modversion_id = %s",
                (id,),
            )
            if optional_item:
                from .advanced_optional import AdvancedOptional

                AdvancedOptional.normalize_group(cur, optional_item["group_id"])
            cur.execute(
                "DELETE FROM build_modversion WHERE id = %s AND build_id = %s",
                (id, build_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()
        return None

    @staticmethod
    def update_optional(modversion_id, optional, build_id):
        optional = int(optional)
        if optional not in {0, 1}:
            raise ValueError("Basic optional state must be required or optional.")
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute("""UPDATE build_modversion 
            SET optional = %s 
            WHERE modversion_id = %s AND build_id = %s;""", (optional, modversion_id, build_id))
        conn.commit()
        return None

    @staticmethod
    def get_modpack_build(id):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """SELECT build_modversion.id, build_modversion.optional, modversions.version, modversions.id AS modverid, mods.name, mods.pretty_name, mods.id AS modid
                FROM build_modversion
                INNER JOIN modversions ON build_modversion.modversion_id = modversions.id
                INNER JOIN mods ON modversions.mod_id = mods.id
                WHERE build_id = %s
                ORDER BY mods.name
            """, (id,))
        rows = cur.fetchall()
        if rows:
            return rows
        return []

    @staticmethod
    def get_build_editor_data(id):
        """Load and organize all data needed by the build editor in linear time."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT builds.id, builds.modpack_id, builds.version,
                          builds.created_at, builds.updated_at, builds.minecraft,
                          builds.forge, builds.modloader,
                          builds.is_published, builds.private,
                          builds.min_java, builds.java_runtime,
                          builds.min_memory, builds.marked,
                          modpacks.name AS modpack_name,
                          modpacks.optional_mode
                   FROM builds
                   INNER JOIN modpacks ON builds.modpack_id = modpacks.id
                   WHERE builds.id = %s""",
                (id,),
            )
            build_row = cur.fetchone()
            if build_row is None:
                return None

            build_row = dict(build_row)
            packbuildname = build_row.pop("modpack_name")
            optional_mode = int(build_row.pop("optional_mode", 0) or 0)
            packbuild = Build(**build_row)

            # Only fixed source lookup clauses are interpolated. User values are bound.
            cur.execute(
                f"""SELECT build_modversion.id, build_modversion.optional,
                          modversions.version, modversions.id AS modverid,
                          modversions.integration_version_id,
                          mods.name, mods.pretty_name, mods.id AS modid,
                          mods.modtype, {VERSION_SOURCE_COLUMNS},
                          EXISTS (
                              SELECT 1 FROM build_optional_group_items
                              WHERE build_optional_group_items.build_modversion_id =
                                    build_modversion.id
                          ) AS advanced_listed,
                          EXISTS (
                              SELECT 1 FROM build_optional_group_items
                              WHERE build_optional_group_items.build_modversion_id =
                                    build_modversion.id
                                AND build_optional_group_items.group_id IS NOT NULL
                          ) AS advanced_configured
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   INNER JOIN mods ON modversions.mod_id = mods.id
                   {VERSION_SOURCE_JOIN}
                   WHERE build_modversion.build_id = %s
                   ORDER BY mods.name""",  # nosec B608
                (id,),
            )
            build_rows = cur.fetchall() or []

            cur.execute(
                f"""SELECT mods.id, mods.name, mods.pretty_name, mods.modtype,
                          {MOD_SOURCE_COLUMNS}
                   FROM mods
                   {MOD_SOURCE_JOIN}
                   ORDER BY mods.name"""  # nosec B608
            )
            mod_rows = cur.fetchall() or []

            cur.execute(
                f"""SELECT modversions.id, modversions.mod_id,
                          modversions.version, modversions.mcversion,
                          modversions.modloader, modversions.integration_version_id,
                          {VERSION_SOURCE_COLUMNS}
                   FROM modversions
                   INNER JOIN mods ON modversions.mod_id = mods.id
                   {VERSION_SOURCE_JOIN}
                   WHERE (
                          modversions.mcversion IS NULL
                          OR modversions.mcversion = %s
                          OR FIND_IN_SET(%s, modversions.mcversion) > 0
                          OR (
                              modversions.mcversion = 'MULTI'
                              AND EXISTS (
                                  SELECT 1
                                  FROM modversion_minecraft_versions compatibility
                                  WHERE compatibility.modversion_id = modversions.id
                                    AND compatibility.minecraft_version = %s
                              )
                          )
                   )
                     AND (%s IS NULL
                          OR FIND_IN_SET(%s, modversions.modloader) > 0
                          OR modversions.modloader IS NULL)
                     AND {STORED_RELEASE_FILTER}
                   ORDER BY modversions.mod_id, modversions.id DESC""",  # nosec B608
                (
                    packbuild.minecraft,
                    packbuild.minecraft,
                    packbuild.minecraft,
                    packbuild.modloader,
                    packbuild.modloader,
                    packbuild.minecraft,
                    packbuild.minecraft,
                ),
            )
            version_rows = cur.fetchall() or []
        finally:
            cur.close()
            conn.close()

        assigned_mod_ids = {row["modid"] for row in build_rows}
        versions_by_mod = {}
        available_versions = []
        for version in version_rows:
            versions_by_mod.setdefault(version["mod_id"], []).append(version)
            if version["mod_id"] not in assigned_mod_ids:
                available_versions.append(version)

        mods_by_id = {row["id"]: row for row in mod_rows}
        buildlist = []
        for build_row in build_rows:
            build_entry = dict(build_row)
            mod_id = build_entry["modid"]
            if not build_entry.get("integration_provider"):
                source = mods_by_id.get(mod_id, {})
                build_entry["integration_provider"] = source.get("integration_provider")
                build_entry["integration_label"] = source.get("integration_label")
            versions = versions_by_mod.get(mod_id, [])
            # A previously installed Modrinth release must stay selected even
            # when a new Maven mapping hides it from the available versions.
            if not any(row["id"] == build_entry["modverid"] for row in versions):
                versions = [*versions, {
                    "id": build_entry["modverid"], "version": build_entry["version"],
                    "integration_label": build_entry.get("integration_label"),
                }]
            build_entry["versions"] = versions
            buildlist.append(build_entry)

        available_mods = [
            mod for mod in mod_rows if mod["id"] not in assigned_mod_ids
        ]

        return BuildEditorData(
            packbuild=packbuild,
            packbuildname=packbuildname,
            listmod=available_mods,
            listmodversions=available_versions,
            buildlist=buildlist,
            optional_mode=optional_mode,
        )

    @staticmethod
    def get_integrated_mods(build_id):
        """Return integration-managed mods currently assigned to a build."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT DISTINCT mods.id, mods.name, mods.pretty_name
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   INNER JOIN mods ON modversions.mod_id = mods.id
                   WHERE build_modversion.build_id = %s
                     AND ((mods.integration_provider <> 'MAVEN'
                           AND mods.integration_project_id IS NOT NULL)
                          OR EXISTS (SELECT 1 FROM maven_artifacts WHERE mod_id = mods.id))
                   ORDER BY mods.name""",
                (build_id,),
            )
            return cur.fetchall() or []
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def get_update_candidates(build_id):
        """Load only this build's members and their compatible stored versions."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(_UPDATE_CANDIDATES_SQL + _UPDATE_ORDER, (build_id,))
            entries = {}
            for row in cur.fetchall() or []:
                membership_id = row["membership_id"]
                if membership_id not in entries:
                    entries[membership_id] = {
                        "id": membership_id,
                        "modid": row["mod_id"],
                        "modverid": row["current_version_id"],
                        "name": row["name"],
                        "pretty_name": row["pretty_name"],
                        "modtype": row["modtype"],
                        "version": row["version"],
                        "mcversion": row["mcversion"],
                        "modloader": row["modloader"],
                        "integration_provider": row["integration_provider"],
                        "integration_project_id": row["integration_project_id"],
                        "maven_artifact_ids": maven_artifact_ids(row.get("maven_artifact_ids")),
                        "integration_version_id": row["integration_version_id"],
                        "versions": [],
                    }
                if row["replacement_version_id"] is not None:
                    entries[membership_id]["versions"].append({
                        "id": row["replacement_version_id"],
                        "version": row["replacement_version"],
                        "mcversion": row["replacement_mcversion"],
                        "modloader": row["replacement_modloader"],
                        "integration_version_id": row["replacement_integration_version_id"],
                    })
            return list(entries.values())
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def update_all_compatible(
        build_id, preferred_versions=None, *, expected_versions=None, resolve_dependencies=True, skip_mods=()
    ):
        """Use newest compatible versions or apply only an exact set of checked changes."""
        preferred_versions = preferred_versions or {}
        query = _UPDATE_CANDIDATES_SQL
        parameters = (build_id,)
        if expected_versions is not None:
            if not expected_versions:
                return 0
            if preferred_versions.keys() != expected_versions.keys():
                raise BuildUpdateConflict("Every selected mod needs exactly one replacement.")
            placeholders = ", ".join(["%s"] * len(preferred_versions))
            query += f" AND candidate.id IN ({placeholders})"
            parameters += tuple(preferred_versions.values())
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(query + _UPDATE_ORDER + " FOR UPDATE", parameters)
            replacement_metadata = {}
            checked_mods = set()
            for row in cur.fetchall() or []:
                membership_id = row["membership_id"]
                mod_id = row["mod_id"]
                replacement_id = row["replacement_version_id"]
                if replacement_id is None or mod_id in skip_mods:
                    continue
                preferred = preferred_versions.get(mod_id) == replacement_id
                if expected_versions is not None:
                    if not preferred:
                        continue
                    if mod_id in checked_mods or row["current_version_id"] != expected_versions[mod_id]:
                        raise BuildUpdateConflict("The selected build membership changed or is ambiguous.")
                    checked_mods.add(mod_id)
                if preferred or membership_id not in replacement_metadata:
                    replacement_metadata[membership_id] = row

            if expected_versions is not None and checked_mods != expected_versions.keys():
                raise BuildUpdateConflict("A selected mod or compatible replacement is no longer available.")

            updates = [
                (row["replacement_version_id"], membership_id)
                for membership_id, row in replacement_metadata.items()
                if row["replacement_version_id"] != row["current_version_id"]
            ]
            if updates:
                cur.executemany(
                    """UPDATE build_modversion
                       SET modversion_id = %s
                       WHERE id = %s""",
                    updates,
                )
                # Imported lazily to avoid the existing Build -> Modversion
                # model dependency becoming a module import cycle.
                from .modversion import Modversion

                build_state = ModDependency.build_state(cur, build_id) if resolve_dependencies else None
                for _replacement_id, membership_id in updates:
                    metadata = replacement_metadata[membership_id]
                    Modversion.sync_launcher_build_metadata(
                        cur,
                        build_id,
                        metadata.get("modtype"),
                        metadata.get("replacement_version"),
                        metadata.get("replacement_modloader"),
                    )
                    if not resolve_dependencies:
                        continue
                    dependency_modloader = metadata.get("build_modloader")
                    if (
                        str(metadata.get("modtype") or "").upper()
                        == "LAUNCHER"
                        and metadata.get("replacement_modloader")
                    ):
                        dependency_modloader = primary_modloader(
                            metadata["replacement_modloader"]
                        )
                    Modversion._add_required_dependencies(
                        cur,
                        build_id,
                        metadata.get("build_minecraft"),
                        metadata["mod_id"],
                        dependency_modloader,
                        build_state=build_state,
                    )
            conn.commit()
            return len(updates)
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def get_changelog(previd, id):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """SELECT coalesce(build.name1, build.name2) name, build.oldversion, 
                    case
                            when build.name1 is null then 'added'
                            when build.name2 is null then 'removed'
                        when build.name1 is not null AND build.name2 IS NOT NULL THEN 'changed to'
                    end status, build.newversion
                FROM 
                (
                SELECT *
                FROM
                (
                SELECT modversions.version AS oldversion, mods.name AS name1, modversions.id AS modverid
                        FROM build_modversion
                                INNER JOIN modversions ON build_modversion.modversion_id = modversions.id
                                INNER JOIN mods ON modversions.mod_id = mods.id
                                WHERE build_id = %s
                ) AS build1
                LEFT OUTER JOIN 
                (
                SELECT modversions.version AS newversion, mods.name AS name2, modversions.id AS modverid2
                                FROM build_modversion
                                INNER JOIN modversions ON build_modversion.modversion_id = modversions.id
                                INNER JOIN mods ON modversions.mod_id = mods.id
                                WHERE build_id = %s
                ) AS build2 ON build1.name1 = build2.name2 WHERE NOT build1.modverid <=> build2.modverid2

                UNION

                SELECT *
                FROM
                (
                SELECT modversions.version AS oldversion, mods.name AS name1, modversions.id AS modverid
                        FROM build_modversion
                                INNER JOIN modversions ON build_modversion.modversion_id = modversions.id
                                INNER JOIN mods ON modversions.mod_id = mods.id
                                WHERE build_id = %s
                ) AS build1
                RIGHT OUTER JOIN
                (
                SELECT modversions.version AS newversion, mods.name as name2, modversions.id AS modverid2
                                FROM build_modversion
                                INNER JOIN modversions ON build_modversion.modversion_id = modversions.id
                                INNER JOIN mods ON modversions.mod_id = mods.id
                                WHERE build_id = %s
                ) AS build2 ON build1.name1 = build2.name2 WHERE NOT build1.modverid <=> build2.modverid2
                ) AS build ORDER BY status, name
            """, (previd, id, previd, id,))
        rows = cur.fetchall()
        if rows:
            return rows
        flash("Failed to make changelog", "error")
        return []
