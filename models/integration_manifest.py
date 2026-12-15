"""Validated batch imports for Modrinth and standard Maven repositories."""

from dataclasses import dataclass, field
import io
import json
import logging
from mysql.connector import IntegrityError

from .compatibility import InvalidModloaderError, normalize_modloader
from .database import Database
from .integration import MAVEN, MODRINTH, ModIntegration
from .modversion_provider_id import project_row
from .maven import (
    DEFAULT_VERSION_PATTERN,
    MavenArtifact,
    MavenError,
    MavenRepository,
    maven_mod_slug,
    normalize_base_url,
    validate_coordinates,
    validate_solder_slug,
    validate_version_rule,
)


logger = logging.getLogger(__name__)

MANIFEST_FORMAT = "solder.py-integration-manifest"
MANIFEST_VERSION = 1
MAX_MANIFEST_SIZE = 512 * 1024
MAX_MANIFEST_MODS = 250
_SIDES = {"BOTH", "CLIENT", "SERVER"}


class IntegrationManifestError(ValueError):
    """Raised when a manifest is malformed or cannot be safely imported."""


@dataclass(frozen=True)
class ManifestMod:
    provider: str
    project_id: str | None = None
    repository_name: str | None = None
    repository_url: str | None = None
    group_id: str | None = None
    artifact_id: str | None = None
    classifier: str = ""
    extension: str = "jar"
    version_mode: str = "MANUAL"
    version_pattern: str = DEFAULT_VERSION_PATTERN
    fixed_minecraft: str | None = None
    modloader: str | None = None
    name: str | None = None
    description: str | None = None
    author: str | None = None
    link: str | None = None
    side: str | None = None
    append_repository_to_slug: bool = False
    solder_slug: str | None = None
    modtype: str | None = None

    @property
    def display_name(self):
        return self.name or self.artifact_id or self.project_id or self.provider

    @property
    def metadata(self):
        return {
            key: value
            for key, value in {
                "name": self.name,
                "description": self.description,
                "author": self.author,
                "link": self.link,
                "side": self.side,
                "modtype": self.modtype,
            }.items()
            if value is not None
        }

    def as_dict(self):
        entry = {"provider": self.provider.lower()}
        if self.solder_slug is not None:
            entry["solder_slug"] = self.solder_slug
        if self.provider == MODRINTH:
            entry["project_id"] = self.project_id
        else:
            entry.update(
                {
                    "repository": {
                        "name": self.repository_name,
                        "url": self.repository_url,
                    },
                    "group_id": self.group_id,
                    "artifact_id": self.artifact_id,
                    "extension": self.extension,
                }
            )
            if self.classifier:
                entry["classifier"] = self.classifier
            if self.modloader:
                entry["modloader"] = self.modloader
            if self.append_repository_to_slug:
                entry["append_repository_to_slug"] = True

            minecraft = {"mode": self.version_mode}
            if self.version_mode == "EMBEDDED":
                minecraft["pattern"] = self.version_pattern
            elif self.version_mode == "FIXED":
                minecraft["version"] = self.fixed_minecraft
            entry["minecraft"] = minecraft

        entry.update(self.metadata)
        return entry


@dataclass
class ManifestImportResult:
    created: int = 0
    existing: int = 0
    errors: list[str] = field(default_factory=list)


def _text(data, field_name, *, required=False, maximum=255):
    value = data.get(field_name)
    if value is None:
        if required:
            raise IntegrationManifestError(f'"{field_name}" is required.')
        return None
    if not isinstance(value, str):
        raise IntegrationManifestError(f'"{field_name}" must be text.')
    value = value.strip()
    if required and not value:
        raise IntegrationManifestError(f'"{field_name}" is required.')
    if len(value) > maximum:
        raise IntegrationManifestError(
            f'"{field_name}" may not exceed {maximum} characters.'
        )
    return value or None


def _metadata(data):
    side = _text(data, "side", maximum=16)
    if side:
        side = side.upper()
        if side not in _SIDES:
            raise IntegrationManifestError(
                '"side" must be BOTH, CLIENT, or SERVER.'
            )
    link = _text(data, "link")
    if link:
        try:
            link = normalize_base_url(link).rstrip("/")
        except MavenError as error:
            raise IntegrationManifestError(
                '"link" must be an HTTP or HTTPS URL without credentials.'
            ) from error
    return {
        "name": _text(data, "name"),
        "description": _text(data, "description"),
        "author": _text(data, "author"),
        "link": link,
        "side": side,
    }


class IntegrationManifest:
    def __init__(self, mods):
        self.mods = tuple(mods)

    @property
    def includes_maven(self):
        return any(mod.provider == MAVEN for mod in self.mods)

    @classmethod
    def from_database(cls):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT mods.id, mods.name, mods.pretty_name, mods.modtype,
                          mods.description, mods.author, mods.link, mods.side,
                          mods.integration_provider,
                          mods.integration_project_id,
                          maven_artifacts.id AS maven_artifact_id,
                          maven_artifacts.title AS maven_title,
                          maven_artifacts.group_id,
                          maven_artifacts.artifact_id,
                          maven_artifacts.classifier,
                          maven_artifacts.extension,
                          maven_artifacts.version_mode,
                          maven_artifacts.version_pattern,
                          maven_artifacts.fixed_minecraft,
                          maven_artifacts.modloader,
                          maven_repositories.name AS repository_name,
                          maven_repositories.base_url AS repository_url
                   FROM mods
                   LEFT JOIN maven_artifacts
                       ON maven_artifacts.mod_id = mods.id
                   LEFT JOIN maven_repositories
                       ON maven_repositories.id = maven_artifacts.repository_id
                   WHERE mods.integration_provider IN (%s, %s, 'MODRINTH_PLUGIN')
                      OR maven_artifacts.id IS NOT NULL
                   ORDER BY LOWER(COALESCE(NULLIF(mods.pretty_name, ''),
                                           mods.name)),
                            LOWER(mods.name), mods.id, maven_artifacts.id""",
                (MODRINTH, MAVEN),
            )
            rows = cur.fetchall() or []
        finally:
            cur.close()
            conn.close()

        if not rows:
            raise IntegrationManifestError(
                "No Modrinth or Maven mods are configured."
            )
        mods = []
        exported_projects = set()
        for row in rows:
            provider = str(project_row(row)["integration_provider"]).upper()
            metadata = {
                "name": cls._export_text(
                    row.get("pretty_name") or row.get("name")
                ),
                # Older Technic descriptions can exceed the import limit.
                "description": cls._export_text(row.get("description"), maximum=255),
                "author": cls._export_text(row.get("author")),
                "link": cls._export_text(row.get("link")),
                "side": cls._export_text(row.get("side")) or "BOTH",
            }
            if provider == MODRINTH:
                project_id = cls._export_text(row.get("integration_project_id"))
                if not project_id:
                    raise IntegrationManifestError(
                        f'Modrinth mod "{metadata["name"]}" has no project ID.'
                    )
                # One row per attached artifact, but only one Modrinth project.
                plugin = row.get("modtype") == "PLUGIN"
                if (project_id, plugin) not in exported_projects:
                    exported_projects.add((project_id, plugin))
                    mods.append(ManifestMod(
                        provider=MODRINTH,
                        project_id=project_id,
                        modtype="PLUGIN" if plugin else None,
                        solder_slug=row["name"] if plugin or row.get("maven_artifact_id") else None,
                        **metadata,
                    ))
                if not row.get("maven_artifact_id"):
                    continue

            required_maven_fields = (
                "maven_artifact_id",
                "repository_name",
                "repository_url",
                "group_id",
                "artifact_id",
            )
            if any(not row.get(field) for field in required_maven_fields):
                raise IntegrationManifestError(
                    f'Maven mod "{metadata["name"]}" has no attached artifact.'
                )
            # The generated slug already records the suffix choice, including
            # for older artifacts where it was always enabled.
            try:
                suffixed_slug = maven_mod_slug(
                    row["repository_name"], row.get("maven_title") or metadata["name"],
                    append_repository_to_slug=True,
                )
            except MavenError:
                suffixed_slug = None
            mods.append(
                ManifestMod(
                    provider=MAVEN,
                    solder_slug=row["name"],
                    append_repository_to_slug=row["name"] == suffixed_slug,
                    repository_name=str(row["repository_name"]),
                    repository_url=str(row["repository_url"]),
                    group_id=str(row["group_id"]),
                    artifact_id=str(row["artifact_id"]),
                    classifier=str(row.get("classifier") or ""),
                    extension=str(row.get("extension") or "jar"),
                    version_mode=str(row.get("version_mode") or "MANUAL"),
                    version_pattern=str(
                        row.get("version_pattern") or DEFAULT_VERSION_PATTERN
                    ),
                    fixed_minecraft=cls._export_text(
                        row.get("fixed_minecraft")
                    ),
                    modloader=cls._export_text(row.get("modloader")),
                    **metadata,
                )
            )
        if len(mods) > MAX_MANIFEST_MODS:
            raise IntegrationManifestError(
                f"The export contains more than {MAX_MANIFEST_MODS} integration entries."
            )
        return cls(mods)

    @staticmethod
    def _export_text(value, *, maximum=None):
        if value is None:
            return None
        return str(value).strip()[:maximum] or None

    def payload(self):
        return {
            "format": MANIFEST_FORMAT,
            "version": MANIFEST_VERSION,
            "mods": [mod.as_dict() for mod in self.mods],
        }

    def render(self):
        content = (
            json.dumps(self.payload(), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        if len(content) > MAX_MANIFEST_SIZE:
            raise IntegrationManifestError("The exported manifest exceeds 512 KiB.")
        # Keep export and import as one contract. This is local validation only;
        # parsing a manifest does not make provider requests.
        type(self).parse(io.BytesIO(content))
        return io.BytesIO(content)

    @classmethod
    def parse(cls, uploaded_file):
        return cls.from_payload(cls.read_payload(uploaded_file))

    @staticmethod
    def read_payload(uploaded_file):
        if uploaded_file is None:
            raise IntegrationManifestError("Select a JSON manifest to import.")
        content = uploaded_file.read(MAX_MANIFEST_SIZE + 1)
        if len(content) > MAX_MANIFEST_SIZE:
            raise IntegrationManifestError("The manifest exceeds 512 KiB.")
        try:
            payload = json.loads(content.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise IntegrationManifestError(
                "The manifest must be valid UTF-8 JSON."
            ) from error
        if not isinstance(payload, dict):
            raise IntegrationManifestError("The manifest root must be an object.")
        return payload

    @classmethod
    def from_payload(cls, payload):
        if payload.get("format") != MANIFEST_FORMAT:
            raise IntegrationManifestError(
                f'The manifest format must be "{MANIFEST_FORMAT}".'
            )
        if payload.get("version") != MANIFEST_VERSION:
            raise IntegrationManifestError(
                f"Only manifest version {MANIFEST_VERSION} is supported."
            )
        entries = payload.get("mods")
        if not isinstance(entries, list) or not entries:
            raise IntegrationManifestError('"mods" must be a non-empty list.')
        if len(entries) > MAX_MANIFEST_MODS:
            raise IntegrationManifestError(
                f"A manifest may contain at most {MAX_MANIFEST_MODS} mods."
            )

        parsed = []
        for index, entry in enumerate(entries, start=1):
            try:
                parsed.append(cls._entry(entry))
            except (IntegrationManifestError, MavenError, InvalidModloaderError) as error:
                raise IntegrationManifestError(
                    f"Mod {index}: {error}"
                ) from error
        return cls(parsed)

    @staticmethod
    def _entry(entry):
        if not isinstance(entry, dict):
            raise IntegrationManifestError("Each mod must be an object.")
        provider = _text(entry, "provider", required=True, maximum=16).upper()
        metadata = _metadata(entry)
        if "modtype" in entry:
            modtype = _text(entry, "modtype", required=True, maximum=16).upper()
            if modtype not in {"MOD", "PLUGIN"} or (modtype == "PLUGIN" and provider != MODRINTH):
                raise IntegrationManifestError('Use "MOD" or "PLUGIN" for Modrinth and "MOD" for Maven.')
            metadata["modtype"] = modtype
        solder_slug = validate_solder_slug(entry["solder_slug"]) if "solder_slug" in entry else None
        if provider == MODRINTH:
            project_id = _text(
                entry, "project_id", required=True, maximum=64
            )
            # Uses the same identifier rules as interactive Modrinth imports.
            from .integration import external_id

            project_id = external_id(project_id)
            return ManifestMod(
                provider=provider, project_id=project_id, solder_slug=solder_slug, **metadata
            )
        if provider != MAVEN:
            raise IntegrationManifestError(
                '"provider" must be "modrinth" or "maven".'
            )

        repository = entry.get("repository")
        if not isinstance(repository, dict):
            raise IntegrationManifestError(
                'Maven entries require a "repository" object.'
            )
        repository_name = _text(
            repository, "name", required=True, maximum=255
        )
        repository_url = normalize_base_url(
            _text(repository, "url", required=True, maximum=2048)
        )
        group_id, artifact_id, classifier, extension = validate_coordinates(
            _text(entry, "group_id", required=True),
            _text(entry, "artifact_id", required=True),
            _text(entry, "classifier", maximum=128) or "",
            _text(entry, "extension", maximum=16) or "jar",
        )
        if extension != "jar":
            raise IntegrationManifestError(
                "Maven mod artifacts must use the JAR extension."
            )
        append_repository = entry.get("append_repository_to_slug", False)
        if not isinstance(append_repository, bool):
            raise IntegrationManifestError('"append_repository_to_slug" must be true or false.')
        mapping = entry.get("minecraft", {})
        if not isinstance(mapping, dict):
            raise IntegrationManifestError('"minecraft" must be an object.')
        version_mode, version_pattern, fixed_minecraft = validate_version_rule(
            _text(mapping, "mode", maximum=16) or "MANUAL",
            _text(mapping, "pattern") or DEFAULT_VERSION_PATTERN,
            _text(mapping, "version"),
        )
        return ManifestMod(
            provider=provider,
            repository_name=repository_name,
            repository_url=repository_url,
            append_repository_to_slug=append_repository,
            solder_slug=solder_slug,
            group_id=group_id,
            artifact_id=artifact_id,
            classifier=classifier,
            extension=extension,
            version_mode=version_mode,
            version_pattern=version_pattern,
            fixed_minecraft=fixed_minecraft,
            modloader=normalize_modloader(_text(entry, "modloader", maximum=32)),
            **metadata,
        )

    def import_all(self, user_id, *, can_link_existing=False):
        result = ManifestImportResult()
        for entry in self.mods:
            try:
                created = self._import_entry(entry, user_id, can_link_existing)
            except (IntegrityError, ValueError) as error:
                logger.warning("Manifest import failed for %r", entry.display_name, exc_info=True)
                if isinstance(error, IntegrationManifestError):
                    message = "This mapping already uses a different repository URL or Solder slug."
                elif isinstance(error, IntegrityError):
                    message = "This entry conflicts with existing records. Check the project and slug."
                else:
                    message = "Could not import this project. Check its provider and existing links."
                result.errors.append(f"{entry.display_name}: {message}")
            else:
                if created:
                    result.created += 1
                else:
                    result.existing += 1
        return result

    @staticmethod
    def _import_entry(entry, user_id, can_link_existing):
        if entry.provider == MODRINTH:
            _mod, created = ModIntegration.import_project(
                MODRINTH,
                entry.project_id,
                user_id,
                metadata=entry.metadata,
                can_link_existing=can_link_existing,
                solder_slug=entry.solder_slug,
            )
            return created

        repository = MavenRepository.get_by_name(entry.repository_name)
        if repository:
            if repository.base_url != entry.repository_url:
                raise IntegrationManifestError(
                    "A repository with this name already uses another URL."
                )
        else:
            repository = MavenRepository.new(
                entry.repository_name, entry.repository_url
            )

        artifact = MavenArtifact.get_by_coordinates(
            repository.id,
            entry.group_id,
            entry.artifact_id,
            entry.classifier,
            entry.extension,
        )
        if artifact:
            if entry.solder_slug is not None and artifact.slug != entry.solder_slug:
                raise IntegrationManifestError(
                    f'These Maven coordinates already use the slug "{artifact.slug}".'
                )
            if artifact.mod_id:
                return False
            _, created = ModIntegration.import_project(
                MAVEN, str(artifact.id), user_id, can_link_existing=can_link_existing
            )
            return created

        _, _, created = ModIntegration.configure_maven(
            user_id,
            can_link_existing=can_link_existing,
            repository_id=repository.id,
            group_id=entry.group_id,
            artifact_id=entry.artifact_id,
            classifier=entry.classifier,
            extension=entry.extension,
            version_mode=entry.version_mode,
            version_pattern=entry.version_pattern,
            fixed_minecraft=entry.fixed_minecraft,
            modloader=entry.modloader,
            title=entry.name or entry.artifact_id,
            description=entry.description or "",
            author=entry.author or "",
            link=entry.link or "",
            side=entry.side or "BOTH",
            append_repository_to_slug=entry.append_repository_to_slug,
            solder_slug=entry.solder_slug,
        )
        return created
