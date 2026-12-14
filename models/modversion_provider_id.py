import json
import re

from .database import Database


_PROVIDER = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_VERSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,191}$")


# The existing unique (provider, project ID) key must distinguish two
# listings of one project. Only the mods table uses this internal key.
def project_provider_key(provider, *, plugin):
    return "MODRINTH_PLUGIN" if plugin and provider == "MODRINTH" else provider


def project_row(row):
    """Expose the upstream provider for a direct read from mods."""
    if row and row.get("integration_provider") == "MODRINTH_PLUGIN":
        row["integration_provider"] = "MODRINTH"
    return row


# A mod can have multiple Maven artifacts and a separate Modrinth link.
# Keep one row per mod for lists and never use the representative ID for downloads.
MOD_SOURCE_JOIN = """
    LEFT JOIN (
        SELECT a.mod_id, MIN(a.id) AS artifact_id, JSON_ARRAYAGG(a.id) AS artifact_ids,
               GROUP_CONCAT(DISTINCT r.name ORDER BY r.name SEPARATOR ', ') AS repositories
        FROM maven_artifacts a
        JOIN maven_repositories r ON r.id = a.repository_id
        WHERE a.mod_id IS NOT NULL
        GROUP BY a.mod_id
    ) mod_sources ON mod_sources.mod_id = mods.id"""

# Stale legacy Maven references are never an authority for an artifact. Use
# the relationship through mod_id even when the old columns have not been cleared.
_PROJECT_PROVIDER = """CASE mods.integration_provider
    WHEN 'MODRINTH_PLUGIN' THEN 'MODRINTH'
    WHEN 'MAVEN' THEN NULL
    ELSE mods.integration_provider END"""
_PROJECT_ID = "IF(mods.integration_provider = 'MAVEN', NULL, mods.integration_project_id)"
MOD_SOURCE_COLUMNS = f"""
    COALESCE({_PROJECT_PROVIDER}, IF(mod_sources.artifact_id IS NOT NULL, 'MAVEN', NULL))
        AS integration_provider,
    COALESCE({_PROJECT_ID}, CAST(mod_sources.artifact_id AS CHAR))
        AS integration_project_id,
    COALESCE({_PROJECT_PROVIDER}, mod_sources.repositories) AS integration_label,
    mod_sources.artifact_ids AS maven_artifact_ids"""


def maven_artifact_ids(value):
    if isinstance(value, (str, bytes, bytearray)):
        value = json.loads(value)
    return tuple(sorted(int(item) for item in value or ()))


# Match the actual stored release, even when its catalog entry is disabled
# or no longer available. Both sides of the lookup use indexed keys.
_VERSION_ARTIFACT_JOIN = """
    LEFT JOIN maven_artifacts version_artifact ON version_artifact.id = (
        SELECT a.id FROM maven_artifacts a
        JOIN maven_versions mv ON mv.maven_artifact_id = a.id
        WHERE a.mod_id = mods.id
          AND mv.integration_version_id = modversions.integration_version_id
        LIMIT 1
    )"""
VERSION_SOURCE_JOIN = _VERSION_ARTIFACT_JOIN + """
    LEFT JOIN maven_repositories version_repository ON version_repository.id = version_artifact.repository_id"""
VERSION_PROVIDER = f"IF(version_artifact.id IS NOT NULL, 'MAVEN', {_PROJECT_PROVIDER})"
# Keep comparisons to modversion_provider_ids.project_id independent of the
# connection's default collation, including MySQL 8's utf8mb4_0900_ai_ci.
VERSION_PROJECT = (
    "COALESCE(CAST(version_artifact.id AS CHAR CHARACTER SET utf8mb4) "
    f"COLLATE utf8mb4_unicode_ci, {_PROJECT_ID})"
)
# A local version can be kept after unlinking its original provider. The
# mod's other links say nothing about who supplied that file.
VERSION_SOURCE_COLUMNS = f"""
    IF(modversions.integration_version_id <> '', {VERSION_PROVIDER}, NULL) AS integration_provider,
    IF(modversions.integration_version_id <> '', {VERSION_PROJECT}, NULL) AS integration_project_id,
    IF(modversions.integration_version_id <> '', COALESCE(version_repository.name, {_PROJECT_PROVIDER}), NULL)
        AS integration_label"""

# Suppression affects selection, never delivery of an installed version. A
# mapped Minecraft release belongs to Maven irrespective of the build's loader.
_STORED_RELEASE_FILTER = """
    (NULLIF({version}.integration_version_id, '') IS NULL OR NOT EXISTS (
        SELECT 1 FROM mods linked
        JOIN maven_artifacts a ON a.mod_id = linked.id
        WHERE linked.id = {version}.mod_id
          AND linked.integration_provider = 'MODRINTH'
          AND ((a.version_mode = 'FIXED' AND a.fixed_minecraft = {minecraft})
               OR EXISTS (
                  SELECT 1 FROM maven_versions mapped
                  WHERE mapped.maven_artifact_id = a.id AND mapped.minecraft = {minecraft}
                    AND mapped.enabled = 1
                    AND (mapped.mapping_source = 'MANUAL' OR mapped.available = 1)
               ))
    ) OR EXISTS (
        SELECT 1 FROM maven_versions own_release
        JOIN maven_artifacts owner ON owner.id = own_release.maven_artifact_id
        WHERE owner.mod_id = {version}.mod_id
          AND own_release.integration_version_id = {version}.integration_version_id
    ))"""
BUILD_CANDIDATE_FILTER = _STORED_RELEASE_FILTER.format(version="candidate", minecraft="builds.minecraft")
STORED_RELEASE_FILTER = _STORED_RELEASE_FILTER.format(version="modversions", minecraft="%s")

# Forced links still participate in management's update checks. For delivery
# they must look like local packages, even if an upstream URL was cached.
TRACKING_ONLY_JOIN = f"""
    LEFT JOIN modversion_provider_ids AS tracking_link
    ON tracking_link.modversion_id = modversions.id
   AND tracking_link.provider = {VERSION_PROVIDER}
   AND tracking_link.project_id = {VERSION_PROJECT}
   AND tracking_link.version_id = modversions.integration_version_id"""
TRACKING_LINK_JOIN = _VERSION_ARTIFACT_JOIN + TRACKING_ONLY_JOIN

DELIVERY_PROVIDER_COLUMNS = f"""
    CASE WHEN tracking_link.modversion_id IS NULL THEN {VERSION_PROVIDER} END AS integration_provider,
    CASE WHEN tracking_link.modversion_id IS NULL THEN {VERSION_PROJECT} END AS integration_project_id,
    CASE WHEN tracking_link.modversion_id IS NULL THEN modversions.integration_version_id END AS integration_version_id"""


class ModversionProviderIdError(ValueError):
    """Raised when a provider version identifier cannot be stored."""


class ModversionProviderId:
    CURSEFORGE = "CURSEFORGE"

    @staticmethod
    def _values(provider, project_id, version_id):
        provider = str(provider or "").strip().upper()
        project_id = str(project_id or "").strip()
        version_id = str(version_id or "").strip()
        if _PROVIDER.fullmatch(provider) is None:
            raise ModversionProviderIdError("The provider is invalid.")
        if _VERSION_ID.fullmatch(version_id) is None:
            raise ModversionProviderIdError(
                "The provider version ID is invalid."
            )
        if _VERSION_ID.fullmatch(project_id) is None:
            raise ModversionProviderIdError(
                "The provider project ID is invalid."
            )
        return provider, project_id, version_id

    @classmethod
    def get(cls, modversion_id, provider, project_id=None):
        provider = str(provider or "").strip().upper()
        if _PROVIDER.fullmatch(provider) is None:
            return None
        conn = Database.get_connection()
        if conn is None:
            return None
        cursor = conn.cursor(dictionary=True)
        try:
            query = (
                "SELECT version_id FROM modversion_provider_ids "
                "WHERE modversion_id = %s AND provider = %s"
            )
            parameters = [int(modversion_id), provider]
            if project_id is not None:
                query += " AND project_id = %s"
                parameters.append(str(project_id).strip())
            cursor.execute(query, tuple(parameters))
            row = cursor.fetchone()
            return str(row["version_id"]) if row else None
        finally:
            cursor.close()
            conn.close()

    @classmethod
    def get_modrinth_project_versions(
        cls, project_id, provider, provider_project_id
    ):
        provider = str(provider or "").strip().upper()
        project_id = str(project_id or "").strip()
        provider_project_id = str(provider_project_id or "").strip()
        if (
            _PROVIDER.fullmatch(provider) is None
            or not project_id
            or _VERSION_ID.fullmatch(provider_project_id) is None
        ):
            return []
        conn = Database.get_connection()
        if conn is None:
            return []
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                f"""SELECT modversions.id,
                          modversions.version,
                          modversions.mcversion,
                          modversions.modloader,
                          modversions.integration_version_id,
                          provider_ids.version_id AS provider_version_id,
                          (SELECT GROUP_CONCAT(
                                      compatibility.minecraft_version
                                      ORDER BY compatibility.minecraft_version
                                      SEPARATOR ',')
                             FROM modversion_minecraft_versions compatibility
                            WHERE compatibility.modversion_id = modversions.id)
                              AS minecraft_versions,
                          provider_ids.project_id AS provider_project_id
                     FROM mods
                     INNER JOIN modversions ON modversions.mod_id = mods.id
                     {TRACKING_LINK_JOIN}
                     INNER JOIN modversion_provider_ids provider_ids
                        ON provider_ids.modversion_id = modversions.id
                        AND provider_ids.provider = %s
                        AND provider_ids.project_id = %s
                    WHERE mods.integration_provider = 'MODRINTH'
                      AND mods.integration_project_id = %s
                      AND version_artifact.id IS NULL
                      AND tracking_link.modversion_id IS NULL
                    ORDER BY modversions.id DESC""",  # nosec B608
                (provider, provider_project_id, project_id),
            )
            return cursor.fetchall() or []
        finally:
            cursor.close()
            conn.close()

    @classmethod
    def save(cls, modversion_id, provider, project_id, version_id):
        provider, project_id, version_id = cls._values(
            provider, project_id, version_id
        )
        if provider == cls.CURSEFORGE:
            try:
                numeric_project_id = int(project_id)
                numeric_id = int(version_id)
            except (TypeError, ValueError) as error:
                raise ModversionProviderIdError(
                    "Enter a numeric CurseForge file ID."
                ) from error
            if numeric_project_id <= 0 or numeric_id <= 0:
                raise ModversionProviderIdError(
                    "Enter a numeric CurseForge file ID."
                )
            project_id = str(numeric_project_id)
            version_id = str(numeric_id)

        conn = Database.get_connection()
        if conn is None:
            raise ModversionProviderIdError(
                "Could not connect to the database."
            )
        cursor = conn.cursor()
        try:
            cls.store(cursor, modversion_id, provider, project_id, version_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()
        return version_id

    @staticmethod
    def store(cursor, modversion_id, provider, project_id, version_id):
        cursor.execute(
            """INSERT INTO modversion_provider_ids
                      (modversion_id, provider, project_id, version_id)
               VALUES (%s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                   project_id = VALUES(project_id),
                   version_id = VALUES(version_id)""",
            (int(modversion_id), provider, project_id, version_id),
        )

    @classmethod
    def delete(cls, modversion_id, provider):
        provider = str(provider or "").strip().upper()
        if _PROVIDER.fullmatch(provider) is None:
            raise ModversionProviderIdError("The provider is invalid.")
        conn = Database.get_connection()
        if conn is None:
            raise ModversionProviderIdError(
                "Could not connect to the database."
            )
        cursor = conn.cursor()
        try:
            cursor.execute(
                """DELETE FROM modversion_provider_ids
                    WHERE modversion_id = %s AND provider = %s""",
                (int(modversion_id), provider),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()
