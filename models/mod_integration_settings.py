"""Update preferences shared by a mod's future provider releases."""

from dataclasses import dataclass, field
import json

from .modversion_provider_id import project_row

# Reuse the most recent provider release's name for catalogs created before
# per-mod settings existed. Manual and unlinked versions are never templates.
SETTINGS_COLUMNS = """
    settings.dependency_overrides,
    CASE WHEN settings.mod_id IS NOT NULL THEN settings.installed_jar_filename
         WHEN mods.integration_provider IN ('MODRINTH', 'MODRINTH_PLUGIN') OR mod_sources.artifact_id IS NOT NULL THEN (
             SELECT overrides.installed_jar_filename
               FROM modversions AS v
               LEFT JOIN modversion_download_overrides AS overrides ON overrides.modversion_id = v.id
              WHERE v.mod_id = mods.id AND v.integration_version_id IS NOT NULL
              ORDER BY v.id DESC LIMIT 1
         ) END AS installed_jar_filename"""


class IntegrationChangedError(ValueError):
    pass


class VersionNameTaken(IntegrationChangedError):
    """Another import now owns the selected repository paths."""


@dataclass(frozen=True)
class ModIntegrationSettings:
    installed_jar_filename: str | None = None
    dependency_overrides: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row):
        return cls(row.get("installed_jar_filename"), json.loads(row.get("dependency_overrides") or "{}"))

    @staticmethod
    def lock_project(cur, mod):
        # Downloads happen outside the transaction. Do not attach a release to
        # a mod that was renamed, deleted or linked elsewhere in the meantime.
        cur.execute(
            "SELECT name, integration_provider, integration_project_id FROM mods WHERE id = %s FOR UPDATE",
            (mod.id,),
        )
        row = project_row(cur.fetchone())
        if row and mod.integration_provider == "MAVEN":
            if row["name"] == mod.name and row["integration_provider"] in (None, "MODRINTH"):
                cur.execute(
                    "SELECT id FROM maven_artifacts WHERE mod_id = %s AND id = %s FOR UPDATE",
                    (mod.id, mod.integration_project_id),
                )
                if cur.fetchone():
                    return
            raise IntegrationChangedError("The Maven artifact changed during the import. Try again.")
        if not row or any(row[key] != getattr(mod, key) for key in row):
            raise IntegrationChangedError("The mod or its integration changed during the import. Try again.")
        if mod.integration_provider == "MODRINTH" and hasattr(mod, "maven_artifact_ids"):
            # A newly attached artifact may have claimed this Minecraft
            # version while the Modrinth release was being downloaded.
            cur.execute(
                "SELECT id FROM maven_artifacts WHERE mod_id = %s ORDER BY id FOR UPDATE",
                (mod.id,),
            )
            if tuple(item["id"] for item in cur.fetchall()) != tuple(mod.maven_artifact_ids):
                raise IntegrationChangedError("The mod's Maven sources changed during the import. Try again.")

    def save(self, cur, mod_id):
        # A saved NULL is an explicit reset. Removing the row would revive
        # a historical filename when the newest version is unlinked.
        overrides = json.dumps(self.dependency_overrides, sort_keys=True) if self.dependency_overrides else None
        cur.execute(
            """INSERT INTO mod_integration_settings
                      (mod_id, installed_jar_filename, dependency_overrides)
               VALUES (%s, %s, %s)
               ON DUPLICATE KEY UPDATE installed_jar_filename = %s, dependency_overrides = %s""",
            (mod_id, self.installed_jar_filename, overrides, self.installed_jar_filename, overrides),
        )
