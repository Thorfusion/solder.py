"""Modrinth management-side mod integration."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import stat
import tempfile
from types import SimpleNamespace
from urllib.parse import urljoin, urlparse
import zipfile
import zlib

from botocore.exceptions import BotoCoreError, ClientError
import requests
from werkzeug.utils import secure_filename

from .compatibility import (
    compatibility_values,
    minecraft_version_storage,
    normalize_minecraft_versions,
    normalize_modloader,
    normalize_modloaders,
    version_is_compatible,
)
from .database import transaction
from .github_config import (
    GitHubClient,
    GitHubConfigError,
    GitHubConfigPack,
    github_repository_reference,
)
from .maven import (
    MAVEN,
    MavenArtifact,
    MavenCatalog,
    MavenConflict,
    MavenError,
    MavenLinkPermissionError,
    MavenMetadataClient,
    MavenRepository,
    MavenVersion,
    artifact_file_url,
    validate_solder_slug,
)
from .mod import DuplicateModError, Mod, plugin_slug
from .mod_dependency import DependencyError, ModDependency
from .mod_files import publish_exclusive
from .mod_integration_settings import IntegrationChangedError, ModIntegrationSettings, VersionNameTaken
from .modversion import Modversion
from .modversion_provider_id import project_provider_key
from .release import USER_AGENT
from .repository_url import repository_slug_part
from .version_selection import is_upgrade


logger = logging.getLogger(__name__)


MODRINTH = "MODRINTH"
GITHUB = "GITHUB"
SUPPORTED_PROVIDERS = (MODRINTH, MAVEN, GITHUB)
# Modrinth v2 returns plugins as project_type=mod. A single project can
# publish separate server plugins and mod JARs for the same game version.
PLUGIN_LOADERS = frozenset({
    "BUKKIT", "SPIGOT", "PAPER", "PURPUR", "FOLIA", "SPONGE",
    "BUNGEECORD", "VELOCITY", "WATERFALL", "GEYSER",
})
SUPPORTED_LOADERS = (
    "FORGE",
    "NEOFORGE",
    "FABRIC",
    "QUILT",
    "LITELOADER",
)
MAX_INTEGRATION_FILE_SIZE = 512 * 1024 * 1024
MAX_MODRINTH_DEPENDENCIES_PER_VERSION = 128
MAX_MODRINTH_DEPENDENCY_PROJECTS = 256
MAX_MODRINTH_DEPENDENCY_DEPTH = 32
REQUEST_TIMEOUT = (5, 30)
DOWNLOAD_TIMEOUT = (5, 120)


class IntegrationError(ValueError):
    """Raised when a provider operation cannot safely be completed."""


class IntegrationLinkPermissionError(IntegrationError):
    """Importing a new project cannot authorize changes to an existing mod."""


class _ImportArtifacts:
    """Track only repository files created by this import for rollback."""

    def __init__(self):
        self.files = ExitStack()
        self.keys = []

    @staticmethod
    def _same_bytes(expected, existing):
        while chunk := expected.read(1024 * 1024):
            if chunk != existing.read(len(chunk)):
                return False
        return not existing.read(1)

    @classmethod
    def _matches(cls, staged, destination):
        """Accept a retained artifact only when it matches this verified import."""
        try:
            if not stat.S_ISREG(destination.lstat().st_mode):
                return False
            if staged.suffix != ".zip":
                with staged.open("rb") as expected, destination.open("rb") as existing:
                    return cls._same_bytes(expected, existing)

            # Repackaging the same JAR can change the ZIP timestamp. Compare
            # the actual entries and bytes, including the requested install path.
            with zipfile.ZipFile(staged) as expected, zipfile.ZipFile(destination) as existing:
                if expected.namelist() != existing.namelist():
                    return False
                for new, old in zip(expected.infolist(), existing.infolist()):
                    if (
                        old.orig_filename != new.orig_filename
                        or old.file_size != new.file_size or old.CRC != new.CRC
                        or stat.S_ISLNK(old.external_attr >> 16)
                    ):
                        return False
                    with expected.open(new) as source, existing.open(old) as retained:
                        if not cls._same_bytes(source, retained):
                            return False
                return True
        except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error):
            return False

    def publish(self, staged, destination):
        try:
            publish_exclusive(staged, destination, self.files)
        except FileExistsError as error:
            if not self._matches(staged, destination):
                raise IntegrationError(
                    f'A different repository file named "{destination.name}" already exists.'
                ) from error

    def upload(self, client, bucket, path, content_type):
        key = f"mods/{path.parent.name}/{path.name}"
        missing = False
        try:
            client.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            missing = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
        except BotoCoreError:
            # A write-only bucket can still accept uploads. If existence is
            # unknown, leave the key alone during rollback.
            pass
        extra_args = {"ContentType": content_type}
        if missing:
            # Multipart uploads don't return an ETag through upload_file.
            # Keep a marker so rollback can recognize this specific upload.
            marker = secrets.token_hex(16)
            extra_args["Metadata"] = {"solder-import": marker}
        client.upload_file(str(path), bucket, key, ExtraArgs=extra_args)
        if missing:
            self.keys.append((key, marker))

    def rollback(self, client, bucket):
        self.files.close()
        for key, marker in self.keys:
            try:
                current = client.head_object(Bucket=bucket, Key=key)
                if current.get("Metadata", {}).get("solder-import") != marker:
                    continue
                if current.get("ETag"):
                    client.delete_object(Bucket=bucket, Key=key, IfMatch=current["ETag"])
            except Exception:
                logger.warning("Unable to remove a rolled-back R2 integration artifact.", exc_info=True)


@dataclass(frozen=True)
class ExternalProject:
    provider: str
    project_id: str
    slug: str
    title: str
    description: str
    author: str
    link: str
    icon_url: str | None = None
    license: str | None = None
    side: str = "BOTH"
    distribution_allowed: bool = True
    available: bool = True
    modtype: str = "MOD"
    loaders: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExternalDependency:
    project_id: str | None
    version_id: str | None = None


@dataclass(frozen=True)
class ModrinthJar:
    filename: str
    download_url: str | None
    hashes: dict[str, str]
    size: int

    @classmethod
    def from_file(cls, file):
        return cls(
            str(file.get("filename") or "mod.jar"), file.get("url"),
            {str(k).lower(): str(v).lower() for k, v in (file.get("hashes") or {}).items()},
            int(file.get("size") or 0),
        )


@dataclass(frozen=True)
class ExternalVersion:
    provider: str
    project_id: str
    version_id: str
    name: str
    version_number: str
    game_versions: tuple[str, ...]
    loaders: tuple[str, ...]
    release_type: str
    date_published: str | None
    filename: str
    download_url: str | None
    hashes: dict[str, str]
    size: int
    dependencies: tuple[ExternalDependency, ...] = ()
    integration_label: str | None = None
    companion_jar: ModrinthJar | None = None

    def loader_for_build(self, build_loader):
        normalized_build = normalize_modloader(build_loader)
        normalized_loaders = {
            loader.upper() for loader in self.loaders if loader
        }
        if normalized_build:
            return normalized_build if normalized_build in normalized_loaders else None
        return next(
            (loader for loader in SUPPORTED_LOADERS if loader in normalized_loaders),
            None,
        )

    def validate_compatibility(self, minecraft, modloaders):
        if self.game_versions and set(compatibility_values(minecraft)).difference(self.game_versions):
            raise IntegrationError(
                "The selected upstream version does not support every selected Minecraft version."
            )
        if self.loaders and any(
            self.loader_for_build(loader) is None
            for loader in compatibility_values(modloaders, modloaders=True)
        ):
            raise IntegrationError(
                "The selected upstream version does not support every selected modloader."
            )

    def management_json(self):
        return {
            "id": self.version_id,
            "provider": self.provider,
            "project_id": self.project_id,
            "name": self.name,
            "version": self.version_number,
            "minecraft": list(self.game_versions),
            "loaders": list(self.loaders),
            "release_type": self.release_type,
            "published": self.date_published,
            "filename": self.filename,
            "size": self.size,
            "integration_label": self.integration_label,
        }


@dataclass(frozen=True)
class MaterializedVersion:
    version: Modversion
    created: bool


def normalize_provider(provider):
    provider = str(provider or "").strip().upper()
    if provider not in SUPPORTED_PROVIDERS:
        raise IntegrationError("Unknown mod integration provider.")
    return provider


def external_id(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise IntegrationError("The provider returned an invalid identifier.")
    return value


def _side_from_support(client_side, server_side):
    client_side = str(client_side or "unknown").lower()
    server_side = str(server_side or "unknown").lower()
    client_supported = client_side not in {"unsupported", "server_only"}
    server_supported = server_side not in {"unsupported", "client_only"}
    if client_supported and not server_supported:
        return "CLIENT"
    if server_supported and not client_supported:
        return "SERVER"
    return "BOTH"


class ExternalProvider:
    provider = ""
    base_url = ""
    require_download_hash = True

    def __init__(self, http=None):
        self.http = http or requests.Session()

    def _headers(self):
        return {"Accept": "application/json", "User-Agent": USER_AGENT}

    def _request_json(self, path, *, params=None, base_url=None):
        try:
            response = self.http.get(
                f"{base_url or self.base_url}{path}",
                params=params,
                headers=self._headers(),
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as error:
            raise IntegrationError(
                f"{self.provider.title()} could not be reached."
            ) from error

        try:
            if 300 <= response.status_code < 400:
                raise IntegrationError(
                    f"{self.provider.title()} returned an unexpected redirect."
                )
            if response.status_code in {401, 403}:
                raise IntegrationError(
                    f"{self.provider.title()} rejected the request."
                )
            if response.status_code == 404:
                raise IntegrationError(
                    f"{self.provider.title()} could not find the requested "
                    "resource; it may be private or unpublished."
                )
            response.raise_for_status()
            payload = response.json()
        except IntegrationError:
            raise
        except (requests.RequestException, ValueError) as error:
            raise IntegrationError(
                f"{self.provider.title()} returned an invalid response."
            ) from error
        finally:
            response.close()
        return payload

    def resolve_download_url(self, version):
        return version.download_url

    def list_all_versions(self, project_id):
        raise NotImplementedError

    def _download_host_allowed(self, hostname):
        raise NotImplementedError

    def _validate_download_url(self, url):
        parsed = urlparse(str(url or ""))
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not hostname or not self._download_host_allowed(hostname):
            raise IntegrationError(
                f"{self.provider.title()} returned an untrusted download URL."
            )

    def download(self, version, destination):
        url = self.resolve_download_url(version)
        if not url:
            raise IntegrationError("The provider did not supply a download URL.")

        response = None
        for _ in range(6):
            self._validate_download_url(url)
            try:
                response = self.http.get(
                    url,
                    headers={"User-Agent": USER_AGENT},
                    stream=True,
                    allow_redirects=False,
                    timeout=DOWNLOAD_TIMEOUT,
                )
            except requests.RequestException as error:
                raise IntegrationError("The provider file download failed.") from error

            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise IntegrationError("The provider returned an invalid redirect.")
                url = urljoin(url, location)
                continue
            break
        else:
            raise IntegrationError("The provider returned too many download redirects.")

        try:
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_INTEGRATION_FILE_SIZE:
                raise IntegrationError("The provider file exceeds the 512 MiB limit.")

            digests = {
                "sha512": hashlib.sha512(),
                "sha256": hashlib.sha256(),
                # SHA-1 and MD5 are compatibility checks against provider
                # metadata. SHA-512 is preferred whenever it is available.
                "sha1": hashlib.sha1(usedforsecurity=False),
                "md5": hashlib.md5(usedforsecurity=False),
            }
            downloaded = 0
            with open(destination, "wb") as target:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > MAX_INTEGRATION_FILE_SIZE:
                        raise IntegrationError(
                            "The provider file exceeds the 512 MiB limit."
                        )
                    for digest in digests.values():
                        digest.update(chunk)
                    target.write(chunk)

            if version.size and downloaded != version.size:
                raise IntegrationError("The provider download size did not match its metadata.")

            verified = False
            for algorithm in ("sha512", "sha256", "sha1", "md5"):
                expected = str(version.hashes.get(algorithm, "")).lower()
                if not expected:
                    continue
                verified = True
                if not hmac.compare_digest(digests[algorithm].hexdigest(), expected):
                    raise IntegrationError(
                        f"The downloaded file failed {algorithm.upper()} verification."
                    )
                break
            if not verified and self.require_download_hash:
                raise IntegrationError("The provider supplied no supported file hash.")

            try:
                with zipfile.ZipFile(destination, "r") as jar:
                    entries = jar.infolist()
                    if not entries or len(entries) > 100000:
                        raise IntegrationError("The downloaded JAR has an invalid file table.")
            except zipfile.BadZipFile as error:
                raise IntegrationError("The downloaded file is not a valid JAR.") from error

            return downloaded, digests["md5"].hexdigest()
        except (OSError, requests.RequestException, ValueError) as error:
            if isinstance(error, IntegrationError):
                raise
            raise IntegrationError("The provider file download failed.") from error
        finally:
            response.close()


class ModrinthProvider(ExternalProvider):
    provider = MODRINTH
    base_url = "https://api.modrinth.com/v2"

    def _download_host_allowed(self, hostname):
        return hostname == "cdn.modrinth.com" or hostname.endswith(".modrinth.com")

    @staticmethod
    def _project(payload, author=None, *, plugin=False):
        loaders = tuple(str(value).upper() for value in payload.get("loaders") or ())
        plugin = plugin or payload.get("project_type") == "plugin" or bool(loaders and PLUGIN_LOADERS.issuperset(loaders))
        environment = payload.get("environment") or []
        if environment:
            client_side = "unsupported" if all(
                value in {"server_only", "dedicated_server_only"}
                for value in environment
            ) else "required"
            server_side = "unsupported" if all(
                value in {"client_only", "singleplayer_only"}
                for value in environment
            ) else "required"
        else:
            client_side = payload.get("client_side")
            server_side = payload.get("server_side")
        license_data = payload.get("license")
        if isinstance(license_data, dict):
            license_name = license_data.get("id") or license_data.get("name")
        else:
            license_name = license_data
        return ExternalProject(
            provider=MODRINTH,
            project_id=str(payload.get("project_id") or payload.get("id") or ""),
            slug=str(payload.get("slug") or payload.get("id") or ""),
            title=str(payload.get("title") or payload.get("name") or "Unnamed project"),
            description=str(payload.get("description") or ""),
            author=str(
                author
                or payload.get("author")
                or ""
            ),
            link=f"https://modrinth.com/{'plugin' if plugin else 'mod'}/{payload.get('slug') or payload.get('id')}",
            icon_url=payload.get("icon_url"),
            license=str(license_name) if license_name else None,
            side="SERVER" if plugin else _side_from_support(client_side, server_side),
            modtype="PLUGIN" if plugin else "MOD",
            loaders=loaders,
            available=str(payload.get("status", "approved")) not in {"rejected", "withheld"},
            distribution_allowed=True,
            )

    def search(self, query, limit=30, *, modtype="MOD"):
        plugin = modtype == "PLUGIN"
        payload = self._request_json(
            "/search",
            params={
                "query": str(query or "").strip(),
                "facets": json.dumps([["project_type:plugin" if plugin else "project_type:mod"]]),
                "limit": min(max(int(limit), 1), 100),
            },
        )
        return [self._project(item, plugin=plugin) for item in payload.get("hits", [])]

    @staticmethod
    def as_plugin(project):
        if project.loaders and PLUGIN_LOADERS.isdisjoint(project.loaders):
            raise IntegrationError("This Modrinth project does not publish server plugins.")
        return replace(project, modtype="PLUGIN", side="SERVER",
                       link=f"https://modrinth.com/plugin/{project.slug}")

    @staticmethod
    def matches_type(version, modtype):
        loaders = getattr(version, "loaders", ())
        if modtype == "PLUGIN":
            return not PLUGIN_LOADERS.isdisjoint(loaders)
        return not loaders or not PLUGIN_LOADERS.issuperset(loaders)

    @staticmethod
    def release_loader(mod, loader):
        # A hybrid server can load Bukkit plugins alongside Forge mods.
        if getattr(mod, "modtype", None) == "PLUGIN" and normalize_modloader(loader) not in PLUGIN_LOADERS:
            return None
        return loader

    def get_project(self, project_id):
        project_id = self.project_reference(project_id)
        payload = self._request_json(f"/project/{project_id}")
        if payload.get("project_type") not in {"mod", "plugin"}:
            raise IntegrationError("The selected Modrinth project is not a mod or plugin.")
        members = self._request_json(f"/project/{project_id}/members")
        members = sorted(
            (
                member for member in members
                if member.get("accepted") is not False
            ),
            key=lambda member: int(member.get("ordering") or 0),
        )
        names = []
        for member in members:
            user = member.get("user") or {}
            name = str(user.get("name") or user.get("username") or "").strip()
            if name and name not in names:
                names.append(name)
        if not names and payload.get("organization"):
            # The v2 project exposes only the ID. Organization details require v3.
            organization = self._request_json(
                f"/project/{project_id}/organization",
                base_url="https://api.modrinth.com/v3",
            )
            if isinstance(organization, dict) and organization.get("id") == payload["organization"]:
                name = str(organization.get("name") or "").strip()
                if name:
                    names.append(name)
        if not names:
            raise IntegrationError(
                "Modrinth did not return any accepted project members or an organization name."
            )
        author = ", ".join(names)
        project = self._project(payload, author=author)
        if project.project_id != project_id and project.slug != project_id:
            raise IntegrationError("Modrinth returned a different project.")
        return project

    @staticmethod
    def project_reference(value):
        value = str(value or "").strip()
        if "://" in value:
            try:
                parsed = urlparse(value)
            except ValueError as error:
                raise IntegrationError("Enter a valid Modrinth project URL.") from error
            if (
                parsed.scheme != "https"
                or (parsed.hostname or "").lower()
                not in {"modrinth.com", "www.modrinth.com"}
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise IntegrationError("Enter a normal HTTPS Modrinth project URL.")
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) != 2 or parts[0] not in {"mod", "plugin", "project"}:
                raise IntegrationError("Enter a Modrinth mod or plugin project URL.")
            value = parts[1]
        return external_id(value)

    @staticmethod
    def _version(payload):
        files = [
            file_data for file_data in payload.get("files", [])
            if str(file_data.get("filename", "")).lower().endswith(".jar")
            and file_data.get("file_type") not in {"sources-jar", "dev-jar", "javadoc-jar"}
        ]
        if not files:
            raise IntegrationError("This Modrinth version has no installable JAR.")
        file_data = next(
            (candidate for candidate in files if candidate.get("primary")),
            files[0],
        )
        primary = ModrinthJar.from_file(file_data)
        filename = primary.filename.lower()
        companion_name = (
            filename.removesuffix("-file-only.jar") + ".jar" if filename.endswith("-file-only.jar")
            else filename.removesuffix(".jar") + "-file-only.jar"
        )
        companion = next(
            (file for file in files if str(file.get("filename")).lower() == companion_name), None
        )
        return ExternalVersion(
            provider=MODRINTH,
            project_id=str(payload.get("project_id") or ""),
            version_id=str(payload.get("id") or ""),
            name=str(payload.get("name") or payload.get("version_number") or "Unnamed version"),
            version_number=str(payload.get("version_number") or payload.get("id") or "version"),
            game_versions=tuple(str(value) for value in payload.get("game_versions", [])),
            loaders=tuple(str(value).upper() for value in payload.get("loaders", [])),
            release_type=str(payload.get("version_type") or "release"),
            date_published=payload.get("date_published"),
            filename=primary.filename,
            download_url=primary.download_url,
            hashes=primary.hashes,
            size=primary.size,
            companion_jar=ModrinthJar.from_file(companion) if companion else None,
            dependencies=tuple(
                ExternalDependency(
                    project_id=(
                        str(dependency.get("project_id"))
                        if dependency.get("project_id")
                        else None
                    ),
                    version_id=(
                        str(dependency.get("version_id"))
                        if dependency.get("version_id")
                        else None
                    ),
                )
                for dependency in payload.get("dependencies", [])
                if dependency.get("dependency_type") == "required"
                and (
                    dependency.get("project_id")
                    or dependency.get("version_id")
                )
            ),
        )

    @staticmethod
    def _published_at(version):
        """Return a stable UTC sort key for Modrinth's publication date."""
        if not version.date_published:
            return datetime.min.replace(tzinfo=timezone.utc)
        try:
            published = datetime.fromisoformat(
                str(version.date_published).replace("Z", "+00:00")
            )
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        return published.astimezone(timezone.utc)

    def list_versions(self, project_id, minecraft, modloader=None):
        project_id = external_id(project_id)
        params = {
            "game_versions": json.dumps([str(minecraft)]),
            "include_changelog": "false",
        }
        normalized_loader = normalize_modloader(modloader)
        if normalized_loader:
            params["loaders"] = json.dumps([normalized_loader.lower()])
        payload = self._request_json(f"/project/{project_id}/version", params=params)
        versions = []
        for item in payload:
            try:
                version = self._version(item)
            except IntegrationError:
                continue
            if str(minecraft) not in version.game_versions:
                continue
            if normalized_loader and normalized_loader not in version.loaders:
                continue
            versions.append(version)
        versions.sort(
            key=lambda version: (
                self._published_at(version),
                version.version_id,
            ),
            reverse=True,
        )
        return versions

    def list_all_versions(self, project_id):
        project_id = external_id(project_id)
        payload = self._request_json(
            f"/project/{project_id}/version",
            params={"include_changelog": "false"},
        )
        versions = []
        for item in payload:
            try:
                versions.append(self._version(item))
            except IntegrationError:
                continue
        versions.sort(
            key=lambda version: (
                self._published_at(version),
                version.version_id,
            ),
            reverse=True,
        )
        return versions

    def _exact_version(self, version_id):
        version_id = external_id(version_id)
        version = self._version(self._request_json(f"/version/{version_id}"))
        if version.version_id != version_id:
            raise IntegrationError("Modrinth returned a different version.")
        return version

    def match_existing_jar(self, project_id, version_id, jar):
        """An explicit ID or hash lookup must resolve within the linked project."""
        if version_id:
            version = self._exact_version(version_id)
        else:
            version = self._version(self._request_json(
                f"/version_file/{jar.hashes['sha512']}", params={"algorithm": "sha512"}
            ))
        external_id(version.version_id)
        if version.project_id != project_id:
            raise IntegrationError("The selected version belongs to another Modrinth project.")
        self._validate_download_url(version.download_url)
        if urlparse(version.download_url).hostname != "cdn.modrinth.com":
            raise IntegrationError("Modrinth returned an unsupported download host.")
        return version, (
            version.size == jar.size
            and version.hashes.get("sha512") == jar.hashes["sha512"]
            and version.hashes.get("sha1") == jar.hashes["sha1"]
        )

    def get_version_by_id(self, version_id, minecraft, modloader=None):
        """Resolve a version when Modrinth omits its dependency project ID."""
        version = self._exact_version(version_id)
        if str(minecraft) not in version.game_versions:
            raise IntegrationError("The selected version does not support this Minecraft version.")
        normalized_loader = normalize_modloader(modloader)
        if normalized_loader and normalized_loader not in version.loaders:
            raise IntegrationError("The selected version does not support this modloader.")
        return version

    def get_version(self, project_id, version_id, minecraft, modloader=None):
        project_id = external_id(project_id)
        version = self.get_version_by_id(version_id, minecraft, modloader)
        if version.project_id != str(project_id):
            raise IntegrationError("The selected version belongs to another project.")
        return version

    def get_versions(self, project_versions, minecraft, modloader=None, *, allow_missing=False):
        """Resolve exact project/version pairs with Modrinth's batch endpoint."""
        requested = {}
        for project_id, version_id in project_versions:
            project_id = external_id(project_id)
            version_id = external_id(version_id)
            previous = requested.get(version_id)
            if previous is not None and previous != project_id:
                raise IntegrationError(
                    "One Modrinth version was linked to multiple projects."
                )
            requested[version_id] = project_id

        resolved = {}
        version_ids = list(requested)
        for offset in range(0, len(version_ids), 100):
            chunk = version_ids[offset : offset + 100]
            payload = self._request_json(
                "/versions", params={"ids": json.dumps(chunk)}
            )
            if not isinstance(payload, list):
                raise IntegrationError(
                    "Modrinth returned an invalid version list."
                )
            for item in payload:
                version = self._version(item)
                expected_project = requested.get(version.version_id)
                if expected_project is None:
                    raise IntegrationError(
                        "Modrinth returned an unrequested version."
                    )
                if version.project_id != expected_project:
                    raise IntegrationError(
                        "A selected Modrinth version belongs to another project."
                    )
                resolved[version.version_id] = version

        if not allow_missing and set(resolved) != set(requested):
            raise IntegrationError(
                "One or more selected Modrinth versions are no longer available."
            )

        normalized_loader = normalize_modloader(modloader)
        for version in resolved.values():
            if str(minecraft) not in version.game_versions:
                raise IntegrationError(
                    "A selected Modrinth version does not support this Minecraft version."
                )
            if normalized_loader and normalized_loader not in version.loaders:
                raise IntegrationError(
                    "A selected Modrinth version does not support this modloader."
                )
        return resolved


class GitHubProvider(ExternalProvider):
    """Expose GitHub repository tags as materializable CONFIG versions."""

    provider = GITHUB
    require_download_hash = False

    def __init__(self, http=None):
        # GitHubClient owns all HTTP validation, redirects, and rate-limit
        # errors. Keep ExternalProvider's session convention for tests.
        super().__init__(http=http)
        self.github = GitHubClient(http=self.http)

    def _download_host_allowed(self, hostname):
        return False

    @staticmethod
    def _project(repository):
        return ExternalProject(
            provider=GITHUB,
            project_id=repository.repository_id,
            slug=repository.name,
            title=repository.name,
            description=repository.description,
            author=repository.owner,
            link=repository.html_url,
            license=repository.license,
            side="BOTH",
            distribution_allowed=not repository.private,
            available=True,
        )

    def resolve_project(self, reference):
        try:
            return self._project(self.github.repository(reference))
        except GitHubConfigError as error:
            raise IntegrationError(str(error)) from error

    def get_project(self, project_id):
        project_id = external_id(project_id)
        if not project_id.isdigit():
            raise IntegrationError("GitHub returned an invalid repository identifier.")
        project = self.resolve_project(project_id)
        if project.project_id != project_id:
            raise IntegrationError("GitHub returned a different repository.")
        return project

    @staticmethod
    def _tag_version_id(repository_id, tag):
        return hashlib.sha256(
            f"github-tag\0{repository_id}\0{tag}".encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _manual_version_id(repository_id, sha, version):
        return hashlib.sha256(
            f"github-manual\0{repository_id}\0{sha}\0{version}".encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _external(repository, name, sha, version_id, minecraft, modloader=None):
        loader = normalize_modloader(modloader)
        minecraft = str(minecraft or "").strip()
        return ExternalVersion(
            provider=GITHUB,
            project_id=repository.repository_id,
            version_id=version_id,
            name=name,
            version_number=name,
            game_versions=(minecraft,) if minecraft else (),
            loaders=(loader,) if loader else (),
            release_type="release",
            date_published=None,
            filename=f"{repository.name}-{name}.zip",
            download_url=None,
            hashes={"git": sha},
            size=0,
            integration_label=repository.full_name,
        )

    def list_versions(self, project_id, minecraft, modloader=None):
        try:
            repository = self.github.repository(external_id(project_id))
            return [
                self._external(
                    repository,
                    tag,
                    sha,
                    self._tag_version_id(repository.repository_id, tag),
                    minecraft,
                    modloader,
                )
                for tag, sha in self.github.tags(repository)
            ]
        except GitHubConfigError as error:
            raise IntegrationError(str(error)) from error

    def list_all_versions(self, project_id):
        return self.list_versions(project_id, "")

    def get_version(self, project_id, version_id, minecraft, modloader=None):
        version_id = external_id(version_id)
        for version in self.list_versions(project_id, minecraft, modloader):
            if hmac.compare_digest(version.version_id, version_id):
                return version
        raise IntegrationError("The selected GitHub tag is no longer available.")

    def resolve_ref(self, project_id, ref, version, minecraft, modloader=None):
        version = str(version or "").strip()
        if not version or len(version) > 255:
            raise IntegrationError("Enter a version for this GitHub config package.")
        try:
            repository = self.github.repository(external_id(project_id))
            reference = self.github.resolve_ref(repository, ref)
        except GitHubConfigError as error:
            raise IntegrationError(str(error)) from error
        return self._external(
            repository,
            version,
            reference.sha,
            self._manual_version_id(
                repository.repository_id, reference.sha, version
            ),
            minecraft,
            modloader,
        )

    def build_config_package(self, version, destination):
        sha = str(version.hashes.get("git") or "")
        try:
            repository = self.github.repository(version.project_id)
            reference = self.github.resolve_ref(repository, sha)
            GitHubConfigPack(self.github).build(repository, reference, destination)
        except GitHubConfigError as error:
            raise IntegrationError(str(error)) from error


class MavenProvider(ExternalProvider):
    """Expose a configured standard Maven artifact as an integration provider."""

    provider = MAVEN
    require_download_hash = False

    def __init__(self, user_id=None, http=None):
        super().__init__(http=http)
        self.user_id = user_id
        self._download_origin = None

    @staticmethod
    def _artifact(project_id):
        project_id = external_id(project_id)
        if not project_id.isdigit():
            raise IntegrationError("The Maven artifact identifier is invalid.")
        artifact = MavenArtifact.get(int(project_id))
        if artifact is None:
            raise IntegrationError("The configured Maven artifact no longer exists.")
        return artifact

    @staticmethod
    def _repository(artifact):
        return MavenRepository(
            artifact.repository_id,
            artifact.repository_name,
            artifact.repository_url,
        )

    def get_project(self, project_id):
        artifact = self._artifact(project_id)
        return ExternalProject(
            provider=MAVEN,
            project_id=str(artifact.id),
            slug=artifact.slug,
            title=artifact.title,
            description=artifact.description,
            author=artifact.author,
            link=artifact.project_url,
            side=artifact.side,
        )

    @staticmethod
    def _external_version(artifact, mapping, hashes=None, download_url=None):
        download_url = download_url or artifact_file_url(
            artifact, mapping.upstream_version
        )
        filename = urlparse(download_url).path.rsplit("/", 1)[-1]
        loaders = (mapping.modloader,) if mapping.modloader else ()
        return ExternalVersion(
            provider=MAVEN,
            project_id=str(artifact.id),
            version_id=mapping.integration_version_id,
            name=mapping.upstream_version,
            version_number=mapping.mod_version,
            game_versions=(mapping.minecraft,),
            loaders=loaders,
            release_type="release",
            date_published=None,
            filename=filename,
            download_url=download_url,
            hashes=hashes or {},
            size=0,
            integration_label=artifact.repository_name,
        )

    def list_versions(self, project_id, minecraft, modloader=None, *, read_only=False):
        artifact = self._artifact(project_id)
        try:
            if read_only:
                versions = MavenCatalog.upstream_versions(artifact, http=self.http)
                mappings = MavenVersion.preview_compatible(artifact, versions, minecraft, modloader)
            else:
                MavenCatalog.refresh(artifact, http=self.http)
                mappings = MavenVersion.get_compatible(artifact.id, minecraft, modloader)
        except MavenError as error:
            raise IntegrationError(str(error)) from error
        return [self._external_version(artifact, mapping) for mapping in mappings]

    def list_all_versions(self, project_id):
        artifact = self._artifact(project_id)
        try:
            MavenCatalog.refresh(artifact, http=self.http)
        except MavenError as error:
            raise IntegrationError(str(error)) from error
        mappings = (
            mapping
            for mapping in MavenVersion.get_all(artifact.id)
            if mapping.enabled
            and mapping.available
            and mapping.minecraft
            and mapping.mod_version
        )
        return [self._external_version(artifact, mapping) for mapping in mappings]

    def _mapping(self, project_id, version_id):
        artifact = self._artifact(project_id)
        version_id = external_id(version_id)
        mapping = MavenVersion.get_by_integration_id(artifact.id, version_id)
        if mapping is None or not mapping.enabled or not mapping.available:
            raise IntegrationError("The selected Maven version is not available.")
        return artifact, mapping

    def get_version(self, project_id, version_id, minecraft, modloader=None):
        artifact, mapping = self._mapping(project_id, version_id)
        if mapping.minecraft != str(minecraft):
            raise IntegrationError(
                "The selected Maven version does not support this Minecraft version."
            )
        normalized_loader = normalize_modloader(modloader)
        if normalized_loader and mapping.modloader and normalized_loader != mapping.modloader:
            raise IntegrationError(
                "The selected Maven version does not support this modloader."
            )
        return self._resolve_file(artifact, mapping)

    def _resolve_file(self, artifact, mapping):
        metadata = MavenMetadataClient(
            self._repository(artifact), http=self.http
        )
        try:
            filename_version = metadata.snapshot_value(
                artifact, mapping.upstream_version
            )
            download_url = artifact_file_url(
                artifact, mapping.upstream_version, filename_version
            )
            checksums = metadata.checksums(download_url)
        except MavenError as error:
            raise IntegrationError(str(error)) from error
        self._download_origin = MavenMetadataClient._url_origin(download_url)
        return self._external_version(
            artifact, mapping, checksums, download_url=download_url
        )

    def match_existing_jar(self, mod, version_id, jar, *, force):
        artifact, mapping = self._mapping(mod["integration_project_id"], version_id)
        if artifact.mod_id != mod["id"]:
            raise IntegrationError("The selected artifact belongs to another mod.")
        release = self._resolve_file(artifact, mapping)
        # MavenMetadataClient selects the strongest published checksum.
        for algorithm, digest in release.hashes.items():
            return release, digest == jar.hashes[algorithm]
        if force:
            return release, False
        # Repositories without checksum sidecars still support verified linking.
        with tempfile.TemporaryDirectory(prefix=".solder-maven-") as directory:
            path = Path(directory, "upstream.jar")
            self.download(release, path)
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha512").hexdigest()
        return release, digest == jar.hashes["sha512"]

    def _download_host_allowed(self, hostname):
        return bool(
            self._download_origin
            and hostname.lower() == self._download_origin[1]
        )

    def _validate_download_url(self, url):
        if (
            not self._download_origin
            or MavenMetadataClient._url_origin(url) != self._download_origin
        ):
            raise IntegrationError("Maven returned an untrusted download URL.")


def provider_for_user(provider, user_id, *, http=None):
    provider = normalize_provider(provider)
    if provider == MAVEN:
        return MavenProvider(user_id=user_id, http=http)
    if provider == GITHUB:
        return GitHubProvider(http=http)
    return ModrinthProvider(http=http)


class ModIntegration:
    @staticmethod
    def _provider_download_source(external, *, md5=None, filesize=None):
        """Return verified immutable provider metadata stored for bootstrap."""
        provider = normalize_provider(external.provider)
        download_url = str(external.download_url or "")
        if (
            provider not in {MODRINTH, MAVEN}
            or urlparse(download_url).scheme.lower() != "https"
        ):
            # Private Maven origins may intentionally use HTTP. They can be
            # verified and packaged by management, but are not suitable as a
            # public bootstrap source; use the Solder-hosted JAR instead.
            return None
        return {
            "provider": provider,
            "url": download_url,
            "filename": external.filename,
            "md5": md5 or external.hashes.get("md5"),
            "sha1": external.hashes.get("sha1"),
            "sha512": external.hashes.get("sha512"),
            "filesize": filesize if filesize is not None else external.size,
        }

    # Kept as an internal compatibility alias for callers from older plugins.
    _modrinth_download_source = _provider_download_source

    @staticmethod
    def _slug(value):
        value = repository_slug_part(value)
        if not value:
            raise IntegrationError("The provider project has no usable mod slug.")
        return value[:255]

    @classmethod
    def _modrinth_slug(cls, project):
        slug = cls._slug(project.slug or project.title)
        # Stable paths regardless of which variant was added first.
        return plugin_slug(slug) if getattr(project, "modtype", None) == "PLUGIN" else slug

    @classmethod
    def configure_maven(
        cls, user_id, *, target_mod=None, can_link_existing=False,
        solderpy_loader_direct=False, **fields,
    ):
        """Fetch a new artifact's catalog before binding it to a library entry."""
        artifact = MavenArtifact.new(
            **fields, target_mod=target_mod, can_link_existing=can_link_existing,
        )
        try:
            if solderpy_loader_direct:
                artifact = MavenArtifact.update_solderpy_loader_direct(artifact.id, True)
            versions = MavenCatalog.refresh(artifact)
            _, created = cls.import_project(
                MAVEN, str(artifact.id), user_id,
                target_mod_id=target_mod["id"] if target_mod else None,
                can_link_existing=can_link_existing,
            )
            return MavenArtifact.get(artifact.id), versions, created
        except Exception:
            MavenArtifact.delete_unlinked(artifact.id)
            raise

    @classmethod
    def import_project(
        cls,
        provider_name,
        project_id,
        user_id,
        *,
        http=None,
        metadata=None,
        solder_slug=None,
        target_mod_id=None,
        can_link_existing=False,
        _bootstrap=False,
        _change_context=None,
    ):
        provider_name = normalize_provider(provider_name)
        if solder_slug is not None:
            if provider_name != MODRINTH:
                raise IntegrationError("Set the Maven slug when configuring the artifact.")
            solder_slug = validate_solder_slug(solder_slug)
        if provider_name == GITHUB:
            raise IntegrationError(
                "GitHub repositories must be linked from an existing CONFIG entry."
            )
        project_id = external_id(project_id)
        project = (_change_context or {}).get("projects", {}).get(project_id)
        if project is None:
            provider = provider_for_user(provider_name, user_id, http=http)
            project = provider.get_project(project_id)
        if not project.available:
            raise IntegrationError("This provider project is not currently available.")
        if not project.distribution_allowed:
            raise IntegrationError(
                "This project does not allow third-party distribution."
            )

        metadata = metadata or {}
        if provider_name == MODRINTH and (
            metadata.get("modtype") == "PLUGIN" or (_change_context or {}).get("plugin")
        ):
            project = ModrinthProvider.as_plugin(project)
        modtype = "PLUGIN" if getattr(project, "modtype", None) == "PLUGIN" else "MOD"
        if _bootstrap and modtype == "PLUGIN":
            raise IntegrationError("A server plugin cannot be a bootstrap mod.")
        existing = Mod.get_by_integration(project.provider, project.project_id, plugin=modtype == "PLUGIN")
        if existing:
            if solder_slug is not None and existing.name != solder_slug:
                raise IntegrationError("That Modrinth project is already linked to a different Solder slug.")
            if target_mod_id is not None and existing.id != target_mod_id:
                raise MavenConflict("The Maven artifact already belongs to another mod.")
            return existing, False

        title = str(metadata.get("name") or project.title)[:255]
        description = str(metadata.get("description") or project.description)[:255]
        author = str(metadata.get("author") or project.author)[:255]
        link = str(metadata.get("link") or project.link)[:255]
        side = "SERVER" if modtype == "PLUGIN" else str(metadata.get("side") or project.side).upper()
        # A configured Maven artifact already has a server-generated slug or
        # an explicitly selected local slug, which may contain underscores.
        slug = project.slug if project.provider == MAVEN else solder_slug or cls._modrinth_slug(project)

        if project.provider in {MODRINTH, MAVEN}:
            existing_slug = Mod.get_by_name_api(slug)
            if target_mod_id is not None and (
                existing_slug is None or existing_slug.id != target_mod_id
            ):
                raise MavenConflict("The selected mod changed while loading Maven metadata.")
            if existing_slug is not None:
                allowed = {None, MAVEN, MODRINTH} if project.provider == MAVEN else {None, MAVEN}
                # An indirect dependency must never claim a same-slug fork.
                # Use a Maven override only on a deliberately linked project.
                if _change_context is not None:
                    allowed = {None}
                if existing_slug.integration_provider not in allowed or (
                    not existing_slug.integration_provider and existing_slug.integration_project_id
                ):
                    raise IntegrationError(
                        f'The local mod slug "{slug}" is already managed by '
                        "another integration."
                    )
                if project.provider == MAVEN:
                    if not can_link_existing:
                        raise MavenLinkPermissionError()
                    if existing_slug.modtype != "MOD":
                        raise MavenConflict("Only MOD entries can be linked to Maven.")
                else:
                    if not can_link_existing:
                        raise IntegrationLinkPermissionError(
                            "Mod management permission is required to link another integration to an existing mod."
                        )
                    if existing_slug.modtype != modtype and not (
                        _bootstrap and existing_slug.modtype == "BOOTSTRAP"
                    ):
                        raise IntegrationError(f"Only {modtype} entries can be linked to this Modrinth project.")
                try:
                    linked = Mod.link_integration(
                        existing_slug.id,
                        project.provider,
                        project.project_id,
                        side=side if project.provider == MODRINTH else None,
                        expected_modtype=existing_slug.modtype,
                    )
                except DuplicateModError as error:
                    mapped = Mod.get_by_integration(
                        project.provider, project.project_id, plugin=modtype == "PLUGIN"
                    )
                    if mapped and (target_mod_id is None or mapped.id == target_mod_id) and (
                        solder_slug is None or mapped.name == solder_slug
                    ):
                        return mapped, False
                    raise IntegrationError(
                        "This project is already linked to another mod."
                    ) from error
                if linked is not None:
                    if _change_context is not None:
                        _change_context.setdefault("linked_mods", []).append(
                            (
                                linked.id, project_provider_key(project.provider, plugin=modtype == "PLUGIN"),
                                project.project_id,
                                existing_slug.side, side,
                            )
                        )
                    return linked, False

                refreshed = Mod.get_by_name_api(slug)
                if (
                    refreshed is not None
                    and refreshed.integration_provider == project.provider
                    and refreshed.integration_project_id == project.project_id
                ):
                    # A concurrent import linked this row. Its changes do not
                    # belong to our dependency rollback.
                    return refreshed, False
                raise IntegrationError(
                    f'The local mod slug "{slug}" could not be linked safely.'
                )

        try:
            mod = Mod.new(
                slug,
                description,
                author,
                link,
                title,
                side,
                modtype,
                f"Managed by {project.provider.title()} project {project.project_id}",
                integration_provider=project.provider,
                integration_project_id=project.project_id,
            )
        except DuplicateModError as error:
            existing = Mod.get_by_integration(
                project.provider, project.project_id, plugin=modtype == "PLUGIN"
            )
            if existing and (solder_slug is None or existing.name == solder_slug):
                return existing, False
            raise IntegrationError(
                f'The local mod slug "{slug}" is already in use.'
            ) from error
        if _change_context is not None:
            _change_context.setdefault("created_mods", set()).add(mod.id)
        return mod, True

    @classmethod
    def ensure_bootstrap_projects(
        cls, project_ids, user_id, *, http=None
    ):
        """Ensure required Modrinth bootstrap projects exist in the library."""
        project_ids = tuple(
            dict.fromkeys(external_id(value) for value in project_ids if value)
        )
        change_context = {
            "externals": {},
            "mods": {},
            "processed": set(),
            "created_mods": set(),
            "linked_mods": [],
            "created_versions": {},
            "dependency_edges": [],
        }
        imported = []
        created = 0
        try:
            for project_id in project_ids:
                mod = Mod.get_by_integration(MODRINTH, project_id)
                if mod is None:
                    mod, was_created = cls.import_project(
                        MODRINTH,
                        project_id,
                        user_id,
                        http=http,
                        can_link_existing=True,
                        _bootstrap=True,
                        _change_context=change_context,
                    )
                    created += int(was_created)
                imported.append(mod)
            Mod.set_modtypes(
                (mod.id for mod in imported), "BOOTSTRAP"
            )
        except Exception as error:
            if any(
                change_context.get(key)
                for key in ("created_mods", "linked_mods")
            ):
                cls._rollback_modrinth_materialization(change_context)
            if isinstance(error, IntegrationError):
                raise
            raise IntegrationError(
                "Downloader bootstrap projects could not be imported."
            ) from error
        return tuple(imported), created

    @classmethod
    def link_existing(cls, mod, provider_name, reference, user_id, *, http=None):
        """Attach a project, applying Modrinth's side and keeping local versions."""
        if mod is None:
            raise IntegrationError("The selected mod no longer exists.")
        provider_name = normalize_provider(provider_name)
        if (mod.integration_provider or mod.integration_project_id) and not (
            provider_name == MODRINTH and mod.integration_provider == MAVEN
        ):
            raise IntegrationError("This mod is already managed by an integration.")

        if provider_name == MAVEN:
            raise IntegrationError("Maven artifacts are configured from the Maven page.")
        if provider_name == GITHUB:
            if str(mod.modtype or "").upper() != "CONFIG":
                raise IntegrationError(
                    "GitHub config repositories can only be linked to CONFIG mods."
                )
            provider = GitHubProvider(http=http)
            project = provider.resolve_project(reference)
        else:
            if str(mod.modtype or "").upper() not in {"MOD", "PLUGIN"}:
                raise IntegrationError(
                    "Modrinth projects can only be linked to MOD or PLUGIN entries."
                )
            provider = ModrinthProvider(http=http)
            project = provider.get_project(
                ModrinthProvider.project_reference(reference)
            )
            if mod.modtype == "PLUGIN":
                project = ModrinthProvider.as_plugin(project)
            elif getattr(project, "modtype", None) == "PLUGIN":
                raise IntegrationError("Set this entry's type to PLUGIN before linking it.")

        if not project.available or not project.distribution_allowed:
            raise IntegrationError("That upstream project cannot be used by Solder.")
        existing = Mod.get_by_integration(project.provider, project.project_id, plugin=mod.modtype == "PLUGIN")
        if existing is not None and int(existing.id) != int(mod.id):
            raise IntegrationError(
                "That upstream project is already linked to another mod."
            )
        try:
            linked = Mod.link_integration(
                mod.id, project.provider, project.project_id,
                side=project.side if project.provider == MODRINTH else None,
                expected_modtype=mod.modtype,
            )
        except DuplicateModError as error:
            raise IntegrationError(
                "That upstream project is already linked to another mod."
            ) from error
        if linked is None:
            raise IntegrationError("The mod could not be linked safely.")
        return linked, project

    @classmethod
    def verify_version_link(cls, mod, row, version_id, jar, *, force=False, http=None):
        """Only identical, compatible releases may become upstream download sources."""
        try:
            if mod["integration_provider"] == MODRINTH:
                release, matches = ModrinthProvider(http=http).match_existing_jar(
                    mod["integration_project_id"], version_id, jar
                )
                if not ModrinthProvider.matches_type(release, mod.get("modtype")):
                    raise IntegrationError("The Modrinth release does not match this package type.")
            elif mod["integration_provider"] == MAVEN:
                release, matches = MavenProvider(http=http).match_existing_jar(
                    mod, version_id, jar, force=force
                )
            else:
                raise IntegrationError("This provider does not support manual version linking.")
            try:
                release.validate_compatibility(
                    Modversion.minecraft_values_from_row(row), row.get("modloader")
                )
                if not matches:
                    raise IntegrationError("The existing JAR does not match the upstream release.")
            except IntegrationError:
                if not force:
                    raise
                return release.version_id, None, True
            source = Modversion.normalize_download_source(
                cls._provider_download_source(release, md5=jar.hashes["md5"], filesize=jar.size)
            )
        except IntegrationError:
            raise
        except ValueError as error:
            logger.warning("Invalid metadata while verifying a provider release", exc_info=True)
            raise IntegrationError("The provider returned invalid metadata for this release.") from error
        return release.version_id, source, False

    @staticmethod
    def _maven_sources(mod, *, minecraft=None, http=None, read_only=False, refresh=True):
        """Group releases by Minecraft version before applying loader or import filters."""
        artifact_ids = getattr(mod, "maven_artifact_ids", ())
        if not artifact_ids:
            return {}
        artifacts = MavenArtifact.get_all_by_mod_id(mod.id)
        if set(artifact_ids) != {artifact.id for artifact in artifacts}:
            raise IntegrationError("The linked Maven artifacts changed. Reload the mod.")
        sources = {}
        try:
            for artifact in artifacts:
                refresh_artifact = refresh
                if not refresh or (
                    minecraft is not None and artifact.version_mode != "EMBEDDED"
                    and artifact.fixed_minecraft != minecraft
                ):
                    rows = MavenVersion.get_all(artifact.id)
                    # Fixed and manual mappings cannot acquire new Minecraft
                    # versions from a metadata refresh. Skip unrelated repositories.
                    if minecraft is not None and minecraft not in MavenVersion.covered_minecraft(artifact, rows):
                        refresh_artifact = False
                if refresh_artifact:
                    if read_only:
                        upstream = MavenCatalog.upstream_versions(artifact, http=http)
                        rows = MavenVersion.preview_versions(artifact, upstream)
                    else:
                        rows = MavenCatalog.refresh(artifact, http=http)
                for game in sorted(MavenVersion.covered_minecraft(artifact, rows)):
                    if game in sources:
                        raise IntegrationError(f"Multiple Maven artifacts cover Minecraft {game}.")
                    sources[game] = (artifact, [])
                for row in rows:
                    if row.enabled and row.available and row.minecraft and row.mod_version:
                        sources[row.minecraft][1].append(row)
        except MavenError as error:
            raise IntegrationError(str(error)) from error
        return sources

    @staticmethod
    def _maven_releases(source, modloader=None):
        artifact, rows = source
        loader = normalize_modloader(modloader)
        return [
            MavenProvider._external_version(artifact, row) for row in rows
            if not loader or not row.modloader or row.modloader == loader
        ]

    @staticmethod
    def _source_for_import(mod, minecraft, version_id, sources):
        """Scope an import to its mapped artifact even when the mod also has Modrinth."""
        games = compatibility_values(minecraft)
        if any(game in sources for game in games):
            if len(games) != 1:
                raise IntegrationError("Import each Maven-mapped Minecraft version separately.")
            artifact, rows = sources[games[0]]
            if not any(row.integration_version_id == version_id for row in rows):
                raise IntegrationError(f"Minecraft {games[0]} requires a release from {artifact.repository_name}.")
            return mod.for_maven(artifact.id)
        if mod.integration_provider == MAVEN or any(
            row.integration_version_id == version_id for _, rows in sources.values() for row in rows
        ):
            raise IntegrationError("There is no Maven mapping for the selected Minecraft version.")
        return mod

    @classmethod
    def list_versions(cls, mod, build, user_id, *, http=None, read_only=False):
        if not mod.integration_provider or not mod.integration_project_id:
            return []
        sources = {}
        if getattr(mod, "maven_artifact_ids", ()):
            sources = cls._maven_sources(mod, minecraft=build.minecraft, http=http, read_only=read_only)
            if build.minecraft in sources:
                return cls._maven_releases(sources[build.minecraft], build.modloader)
            if mod.integration_provider == MAVEN:
                return []
        provider = provider_for_user(mod.integration_provider, user_id, http=http)
        project = provider.get_project(mod.integration_project_id)
        if not project.available or not project.distribution_allowed:
            raise IntegrationError(
                "This provider no longer permits this project to be imported."
            )
        lookup = (mod.integration_project_id, build.minecraft, ModrinthProvider.release_loader(mod, build.modloader))
        if read_only and provider.provider == MAVEN:
            return provider.list_versions(*lookup, read_only=True)
        releases = provider.list_versions(*lookup)
        if mod.integration_provider == MODRINTH:
            releases = [v for v in releases if ModrinthProvider.matches_type(v, getattr(mod, "modtype", None))]
        if mod.integration_provider == MODRINTH and sources:
            return cls._without_maven_games(releases, sources)
        return releases

    @staticmethod
    def _without_maven_games(releases, sources):
        result = []
        for release in releases:
            games = tuple(game for game in release.game_versions if game not in sources)
            if games:
                result.append(replace(release, game_versions=games))
        return result

    @classmethod
    def list_unimported_versions(cls, mod, user_id, *, http=None):
        if not mod.integration_provider or not mod.integration_project_id:
            return []
        imported = Modversion.get_integration_version_ids(mod.id)
        sources = cls._maven_sources(mod, http=http)
        releases = [version for source in sources.values() for version in cls._maven_releases(source)]
        if mod.integration_provider != MAVEN or not getattr(mod, "maven_artifact_ids", ()):
            provider = provider_for_user(mod.integration_provider, user_id, http=http)
            versions = provider.list_all_versions(mod.integration_project_id)
            if mod.integration_provider == MODRINTH:
                versions = [v for v in versions if ModrinthProvider.matches_type(v, getattr(mod, "modtype", None))]
            releases.extend(cls._without_maven_games(versions, sources) if sources else versions)
        return [version for version in releases if version.version_id not in imported]

    @staticmethod
    def _import_compatibility(minecraft, modloader):
        try:
            minecraft = normalize_minecraft_versions(minecraft)
            minecraft_version_storage(minecraft)
            modloader = normalize_modloaders(modloader)
        except ValueError as error:
            raise IntegrationError(str(error)) from error
        if not minecraft:
            raise IntegrationError(
                "Select at least one Minecraft version for the upstream version."
            )
        lookup = SimpleNamespace(
            minecraft=minecraft.split(",", 1)[0],
            modloader=modloader.split(",", 1)[0] if modloader else None,
        )
        return lookup, minecraft, modloader

    @classmethod
    def materialize_for_management(
        cls,
        mod,
        integration_version_id,
        minecraft,
        modloader,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        installed_jar_filename=None,
        http=None,
        resolve_dependencies=True,
        dependency_overrides=None,
        _preview=False,
    ):
        build, minecraft, modloader = cls._import_compatibility(minecraft, modloader)
        return cls.materialize(
            mod,
            build,
            integration_version_id,
            user_id,
            upload_folder,
            r2_client=r2_client,
            r2_bucket=r2_bucket,
            installed_jar_filename=installed_jar_filename,
            http=http,
            _stored_minecraft=minecraft,
            _stored_modloader=modloader,
            resolve_dependencies=resolve_dependencies,
            dependency_overrides=dependency_overrides,
            _preview=_preview,
        )

    @classmethod
    def preview_for_management(
        cls, mod, integration_version_id, minecraft, modloader, user_id, *,
        resolve_dependencies=True, dependency_overrides=None, installed_jar_filename=None, http=None,
    ):
        """Resolve the same provider metadata as an import without creating any files or rows."""
        return cls.materialize_for_management(
            mod, integration_version_id, minecraft, modloader, user_id, None,
            resolve_dependencies=resolve_dependencies, dependency_overrides=dependency_overrides,
            installed_jar_filename=installed_jar_filename, http=http, _preview=True,
        )

    @staticmethod
    def _local_version(mod, external_version, minecraft):
        raw = f"{minecraft}-{external_version.version_number}"
        version = secure_filename(raw).replace("_", "-").strip("-.")
        if not version:
            version = f"external-{secure_filename(external_version.version_id)}"
        # Keep both <slug>-<version>.jar and .zip within the common 255-byte
        # filesystem component limit. Imported slugs and versions are ASCII.
        maximum_length = 250 - len(mod.name)
        if maximum_length < 14:
            raise IntegrationError(
                "The managed mod slug is too long to create repository files."
            )
        base = version[:maximum_length]
        version = base
        # Unlinking keeps both the local row and its files, including names
        # that already have a provider-ID suffix. Never reuse an occupied name.
        attempt = 0
        while Modversion.version_exists(mod.id, version):
            seed = external_version.version_id
            if attempt:
                seed = f"{seed}:{attempt}"
            suffix = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
            version = f"{base[:maximum_length - 13]}-{suffix}"
            attempt += 1
        return version

    @classmethod
    def _materialize_github_config(
        cls,
        mod,
        build,
        external,
        provider,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        stored_minecraft=None,
        stored_modloader=None,
    ):
        if str(mod.modtype or "").upper() != "CONFIG":
            raise IntegrationError(
                "GitHub repository versions can only be imported for CONFIG mods."
            )
        selected_loader = external.loader_for_build(build.modloader)
        if build.modloader and external.loaders and selected_loader is None:
            raise IntegrationError(
                "The selected config version does not support this modloader."
            )
        # A GitHub tag has no upstream compatibility restrictions. The user
        # can assign several versions and loaders to the same config ZIP.
        stored_minecraft = stored_minecraft or build.minecraft
        version_minecraft, _ = minecraft_version_storage(stored_minecraft)
        version_name = cls._local_version(mod, external, version_minecraft)
        destination_folder = Path(upload_folder, mod.name)
        destination_folder.mkdir(parents=True, exist_ok=True)
        zip_filename = f"{mod.name}-{version_name}.zip"
        final_zip = destination_folder / zip_filename
        artifacts = _ImportArtifacts()
        try:
            with tempfile.TemporaryDirectory(
                prefix=".solder-github-", dir=destination_folder
            ) as staging_directory:
                staged_zip = Path(staging_directory, zip_filename)
                provider.build_config_package(external, staged_zip)
                artifacts.publish(staged_zip, final_zip)
                package_md5 = Mod.file_md5(final_zip)
                package_size = final_zip.stat().st_size

            if r2_client is not None and r2_bucket:
                artifacts.upload(r2_client, r2_bucket, final_zip, "application/zip")

            version = Modversion.new(
                mod.id,
                version_name,
                stored_minecraft,
                package_md5,
                package_size,
                "0",
                "0",
                "0",
                modloader=stored_modloader or selected_loader,
                integration_version_id=external.version_id,
                integration_mod=mod,
            )
            return MaterializedVersion(version, True)
        except VersionNameTaken as error:
            # A competing writer committed the files at these paths.
            raced = Modversion.get_by_integration(mod.id, external.version_id)
            if raced:
                return MaterializedVersion(raced, False)
            raise IntegrationError(str(error)) from error
        except IntegrationChangedError:
            artifacts.rollback(r2_client, r2_bucket)
            raise
        except Exception:
            raced = Modversion.get_by_integration(mod.id, external.version_id)
            if raced:
                return MaterializedVersion(raced, False)
            artifacts.rollback(r2_client, r2_bucket)
            raise

    @classmethod
    def materialize_github_ref(
        cls,
        mod,
        minecraft,
        modloader,
        ref,
        version,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        http=None,
    ):
        if mod is None or mod.integration_provider != GITHUB:
            raise IntegrationError("This CONFIG mod is not linked to GitHub.")
        if not mod.name or secure_filename(mod.name) != mod.name:
            raise IntegrationError(
                "The managed mod slug contains unsafe filename characters."
            )
        build, minecraft, modloader = cls._import_compatibility(minecraft, modloader)
        provider = provider_for_user(GITHUB, user_id, http=http)
        external = provider.resolve_ref(
            mod.integration_project_id,
            ref,
            version,
            build.minecraft,
            build.modloader,
        )
        existing = Modversion.get_by_integration(mod.id, external.version_id)
        if existing:
            return MaterializedVersion(existing, False)
        return cls._materialize_github_config(
            mod,
            build,
            external,
            provider,
            upload_folder,
            r2_client=r2_client,
            r2_bucket=r2_bucket,
            stored_minecraft=minecraft,
            stored_modloader=modloader,
        )

    @classmethod
    def materialize_latest_github_tag(
        cls,
        mod,
        minecraft,
        modloader,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        http=None,
    ):
        if mod is None or mod.integration_provider != GITHUB:
            raise IntegrationError("This CONFIG mod is not linked to GitHub.")
        if not mod.name or secure_filename(mod.name) != mod.name:
            raise IntegrationError("The managed mod slug contains unsafe filename characters.")
        build, minecraft, modloader = cls._import_compatibility(minecraft, modloader)
        provider = provider_for_user(GITHUB, user_id, http=http)
        versions = provider.list_versions(
            mod.integration_project_id, build.minecraft, build.modloader
        )
        if not versions:
            raise IntegrationError("This GitHub repository has no tags to import.")
        external = versions[0]
        existing = Modversion.get_by_integration(mod.id, external.version_id)
        if existing:
            return MaterializedVersion(existing, False)
        return cls._materialize_github_config(
            mod,
            build,
            external,
            provider,
            upload_folder,
            r2_client=r2_client,
            r2_bucket=r2_bucket,
            stored_minecraft=minecraft,
            stored_modloader=modloader,
        )

    @classmethod
    def _preview_dependency_mod(cls, provider, project_id, context):
        """Describe a future mod row without importing or linking its project."""
        project = provider.get_project(project_id)
        if not project.available or not project.distribution_allowed:
            raise IntegrationError(f'Modrinth project "{project_id}" cannot be imported.')
        if context.get("plugin"):
            project = ModrinthProvider.as_plugin(project)
        modtype = "PLUGIN" if getattr(project, "modtype", None) == "PLUGIN" else "MOD"
        context["projects"][project_id] = project
        linked = Mod.get_by_integration(MODRINTH, project_id, plugin=modtype == "PLUGIN")
        if linked:
            return linked
        slug = cls._modrinth_slug(project)
        local = Mod.get_by_name_api(slug)
        if local and (local.integration_provider or local.integration_project_id):
            raise IntegrationError(f'The local mod slug "{slug}" already belongs to another integration.')
        if local and local.modtype != modtype:
            raise IntegrationError(f'Expected a {modtype} entry for "{slug}".')
        return SimpleNamespace(
            id=local.id if local else None, name=slug, pretty_name=project.title, modtype=modtype,
            integration_provider=MODRINTH, integration_project_id=project_id,
        )

    @staticmethod
    def _replacement_mod(slug, minecraft, modloader):
        replacement = Mod.get_by_name_api(slug)
        if not replacement:
            raise IntegrationError(f'Unknown local dependency replacement "{slug}".')
        versions = replacement.get_versions()
        for game in compatibility_values(minecraft):
            for loader in compatibility_values(modloader, modloaders=True) or (None,):
                if not any(
                    version_is_compatible(
                        row.get("mcversion"), row.get("modloader"), game, loader,
                        row.get("minecraft_versions"),
                    )
                    for row in versions
                ):
                    raise IntegrationError(
                        f'No compatible local version of "{slug}" for {game} {loader or ""}.'
                    )
        return replacement

    @staticmethod
    def _preferred_dependency_release(releases, minecraft):
        """Keep provider order unless a comparable release is clearly newer."""
        candidates = iter(releases)
        selected = next(candidates, None)
        for candidate in candidates:
            if is_upgrade(
                selected.version_number, candidate.version_number, minecraft,
                current_channel=selected.release_type, candidate_channel=candidate.release_type,
            ):
                selected = candidate
        return selected

    @classmethod
    def _dependency_release(cls, provider, project_id, version_id, build, mod):
        if version_id:
            return provider.get_version(
                project_id, version_id, build.minecraft, build.modloader
            )
        versions = provider.list_versions(project_id, build.minecraft, build.modloader)
        modtype = getattr(mod, "modtype", None)
        release = cls._preferred_dependency_release(
            (v for v in versions if ModrinthProvider.matches_type(v, modtype)), build.minecraft
        )
        if release is None:
            raise IntegrationError(
                f'Required dependency "{mod.pretty_name}" '
                "has no compatible Modrinth version for this build."
            )
        return release

    @classmethod
    def _maven_dependency(cls, mod, build, minecraft, *, http, read_only):
        """A linked Maven mapping replaces even a pinned Modrinth dependency."""
        sources = cls._maven_sources(mod, minecraft=build.minecraft, http=http, read_only=read_only)
        games = compatibility_values(minecraft or build.minecraft)
        if not any(game in sources for game in games):
            return None
        if len(games) != 1:
            raise IntegrationError("Import each Minecraft version with Maven dependencies separately.")
        releases = cls._maven_releases(sources[games[0]], build.modloader)
        release = cls._preferred_dependency_release(releases, games[0])
        if release is None:
            raise IntegrationError(f'No compatible Maven release for "{mod.name}".')
        return release

    @classmethod
    def _materialize_modrinth_dependencies(
        cls,
        mod,
        build,
        external,
        provider,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        dependency_path=(),
        dependency_context=None,
        stored_minecraft=None,
        stored_modloader=None,
    ):
        """Import, materialize and declare required Modrinth dependencies."""
        if len(dependency_path) > MAX_MODRINTH_DEPENDENCY_DEPTH:
            raise IntegrationError(
                "The Modrinth required dependency chain is too deep."
            )
        if len(external.dependencies) > MAX_MODRINTH_DEPENDENCIES_PER_VERSION:
            raise IntegrationError(
                "A Modrinth version declared too many required dependencies."
            )
        if dependency_context is None:
            dependency_context = {
                "externals": {},
                "mods": {},
                "processed": set(),
            }
        preview = dependency_context.get("preview")
        overrides = dependency_context.get("overrides", {})
        inherited = dependency_context.get("inherited", {})
        # A mod may also be upgraded as a dependency of another project.
        # Apply the saved rules for this branch without affecting siblings.
        for ancestor in dependency_path[1:]:
            settings = getattr(dependency_context["mods"][ancestor], "integration_settings", None)
            if settings and settings.dependency_overrides:
                overrides = settings.dependency_overrides | overrides
        dependencies = {}
        for dependency in external.dependencies:
            version_id = (
                external_id(dependency.version_id)
                if dependency.version_id
                else None
            )
            resolved_version = None
            if dependency.project_id:
                project_id = external_id(dependency.project_id)
            elif version_id:
                # A replacement may deliberately bypass an incompatible original.
                # Resolve its project identity before applying compatibility rules.
                if preview is not None or overrides or inherited:
                    versions = dependency_context.setdefault("by_id", {})
                    if version_id not in versions:
                        versions[version_id] = provider._exact_version(version_id)
                    resolved_version = versions[version_id]
                else:
                    resolved_version = provider.get_version_by_id(
                        version_id,
                        str(build.minecraft),
                        normalize_modloader(build.modloader)
                        or external.loader_for_build(None),
                    )
                project_id = external_id(resolved_version.project_id)
            else:
                continue
            previous = dependencies.get(project_id)
            if (
                project_id in dependencies
                and project_id not in overrides and project_id not in inherited
                and previous[0] != version_id
            ):
                raise IntegrationError(
                    "Modrinth returned conflicting required versions for "
                    f'project "{project_id}".'
                )
            dependencies[project_id] = (version_id, resolved_version)

        if not dependencies:
            return

        selected_loader = normalize_modloader(build.modloader)
        if selected_loader is None:
            selected_loader = external.loader_for_build(None)
        dependency_build = SimpleNamespace(
            minecraft=str(build.minecraft),
            modloader=selected_loader,
        )
        imported_dependencies = []
        for project_id, dependency_data in dependencies.items():
            version_id, resolved_version = dependency_data
            if preview is not None:
                entry = {
                    "parent_project_id": external.project_id,
                    "project_id": project_id, "version_id": version_id,
                    "action": "import", "mod_slug": None,
                }
                preview["dependencies"].append(entry)
            if project_id in overrides or project_id in inherited:
                choices = set(inherited.get(project_id, ()))
                if project_id in overrides:
                    choices.add(overrides[project_id])
                if len(choices) != 1:
                    raise IntegrationError(
                        f'Conflicting dependency overrides for Modrinth project "{project_id}" in this build.'
                    )
                slug = choices.pop()
                replacement = None
                if slug is not None:
                    replacements = dependency_context["replacements"]
                    if slug not in replacements:
                        replacements[slug] = cls._replacement_mod(
                            slug, stored_minecraft or dependency_build.minecraft,
                            stored_modloader or dependency_build.modloader,
                        )
                    replacement = replacements[slug]
                    if any(
                        dependency_context["mods"][ancestor].id == replacement.id
                        for ancestor in dependency_path
                    ):
                        raise IntegrationError(f'Replacement "{slug}" would create a dependency cycle.')
                    imported_dependencies.append(replacement)
                if preview is not None:
                    entry.update(action="replace" if replacement else "skip", mod_slug=slug)
                continue
            if project_id in dependency_path:
                chain = " -> ".join((*dependency_path, project_id))
                raise IntegrationError(
                    f"Modrinth returned a circular required dependency: {chain}."
                )

            mods = dependency_context["mods"]
            if project_id not in mods and len(mods) >= MAX_MODRINTH_DEPENDENCY_PROJECTS:
                raise IntegrationError(
                    "The Modrinth dependency graph contains too many projects."
                )
            # Count unsuccessful lookups toward the project limit as well.
            dependency_mod = mods.setdefault(project_id, None)
            dependency_version = dependency_context["externals"].get(project_id)
            if (
                dependency_version is not None and dependency_version.provider != MAVEN
                and version_id
                and dependency_version.version_id != version_id
            ):
                raise IntegrationError(
                    "Modrinth required two different versions of "
                    f'project "{project_id}" in the same dependency graph.'
                )
            try:
                if dependency_mod is None:
                    if preview is not None:
                        dependency_mod = cls._preview_dependency_mod(
                            provider, project_id, dependency_context
                        )
                    else:
                        dependency_mod, _created = cls.import_project(
                            MODRINTH, project_id, user_id, http=provider.http,
                            can_link_existing=True,
                            _change_context=dependency_context,
                        )
                    mapped = cls._maven_dependency(
                        dependency_mod, dependency_build, stored_minecraft,
                        http=provider.http, read_only=preview is not None,
                    )
                    if dependency_version and (mapped or dependency_version.provider == MAVEN):
                        if not mapped or dependency_version.version_id != mapped.version_id:
                            raise IntegrationError("The Maven dependency mapping changed. Try again.")
                    dependency_version = mapped or dependency_version
                    mods[project_id] = dependency_mod
                if dependency_version is None:
                    dependency_version = resolved_version or cls._dependency_release(
                        provider, project_id, version_id, dependency_build, dependency_mod
                    )
                if preview is not None:
                    if dependency_version.provider == MODRINTH and not ModrinthProvider.matches_type(
                        dependency_version, getattr(dependency_mod, "modtype", None)
                    ):
                        raise IntegrationError("The selected Modrinth release does not match this package type.")
                    dependency_version.validate_compatibility(
                        stored_minecraft or dependency_build.minecraft,
                        stored_modloader or dependency_build.modloader,
                    )
            except IntegrationError as error:
                if preview is None:
                    raise
                # Return the project ID so the caller can replace or skip
                # this branch even when its original release cannot load.
                entry.update(action="conflict", mod_slug=getattr(dependency_mod, "name", None))
                preview["conflicts"].append(f"{project_id}: {error}")
                continue
            dependency_context["externals"][project_id] = dependency_version
            from_maven = dependency_version.provider == MAVEN
            if preview is not None:
                entry.update(
                    mod_slug=dependency_mod.name, version_id=dependency_version.version_id,
                )
                if from_maven:
                    entry.update(provider=MAVEN, maven_artifact_id=int(dependency_version.project_id))

            dependency_key = (project_id, dependency_version.version_id)
            if dependency_key not in dependency_context["processed"]:
                # The catalog row is sufficient for a preview. Resolve the
                # Maven URL and checksums through its own provider on apply.
                selected_mod = dependency_mod.for_maven(int(dependency_version.project_id)) if from_maven else dependency_mod
                cls.materialize(
                    selected_mod,
                    dependency_build,
                    dependency_version.version_id,
                    user_id,
                    upload_folder,
                    r2_client=r2_client,
                    r2_bucket=r2_bucket,
                    http=provider.http,
                    _provider=None if from_maven else provider,
                    _external=None if from_maven and preview is None else dependency_version,
                    _dependency_path=dependency_path,
                    _dependency_context=dependency_context,
                    _stored_minecraft=stored_minecraft,
                    _stored_modloader=stored_modloader,
                )
                dependency_context["processed"].add(dependency_key)
            if preview is not None and dependency_version.project_id in dependency_context["reused"]:
                entry["action"] = "reuse"
            imported_dependencies.append(dependency_mod)

        if preview is not None:
            return
        for dependency_mod in imported_dependencies:
            try:
                created = ModDependency.ensure(mod.id, dependency_mod.id)
                if created:
                    dependency_context.setdefault("dependency_edges", []).append(
                        (mod.id, dependency_mod.id)
                    )
            except DependencyError as error:
                raise IntegrationError(
                    f'Could not declare "{dependency_mod.pretty_name}" as a '
                    "required dependency."
                ) from error

    @staticmethod
    def _rollback_candidates(cur, context):
        """Lock imported releases and retain any adopted by another build."""
        ids = tuple(sorted(context.get("created_versions", ())))
        if not ids:
            return (), set()
        placeholders = ", ".join(["%s"] * len(ids))
        cur.execute(
            f"""SELECT v.id, v.mod_id, b.id AS membership, d.mod_id AS parent
                FROM modversions AS v
                LEFT JOIN build_modversion AS b ON b.modversion_id = v.id
                LEFT JOIN mod_dependencies AS d ON d.dependency_mod_id = v.mod_id
                WHERE v.id IN ({placeholders}) FOR UPDATE""",  # nosec B608
            ids,
        )
        releases = {}
        retained = set()
        created_mods = context.get("created_mods", ())
        edges = set(context.get("dependency_edges", ()))
        children = {}
        for row in cur.fetchall():
            mod_id, parent = row["mod_id"], row["parent"]
            releases[row["id"]] = mod_id
            if row["membership"] is not None:
                retained.add(mod_id)
            if parent is not None:
                children.setdefault(parent, set()).add(mod_id)
                if mod_id in created_mods and (parent, mod_id) not in edges:
                    retained.add(mod_id)

        # A build can adopt a release without automatically adding its children.
        # Keep its entire dependency chain and the edges that describe it.
        for parent, child in edges:
            children.setdefault(parent, set()).add(child)
        pending = list(retained)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in retained:
                    retained.add(child)
                    pending.append(child)
        return tuple(v for v in ids if v in releases and releases[v] not in retained), retained

    @classmethod
    def _rollback_modrinth_materialization(
        cls, context, *, r2_client=None, r2_bucket=None
    ):
        """Undo only the parts of a failed import that still belong to it."""
        try:
            with transaction() as cursor:
                unused, retained = cls._rollback_candidates(cursor, context)
                for parent, child in reversed(context.get("dependency_edges", ())):
                    if parent not in retained:
                        cursor.execute(
                            """DELETE FROM mod_dependencies
                               WHERE mod_id = %s AND dependency_mod_id = %s""",
                            (parent, child),
                        )
                Modversion.delete_rows(cursor, unused, delete_memberships=False)
                mod_ids = tuple(sorted(set(context.get("created_mods", ())) - retained))
                if mod_ids:
                    placeholders = ", ".join(["%s"] * len(mod_ids))
                    cursor.execute(
                        f"""DELETE FROM mods
                            WHERE id IN ({placeholders})
                              AND NOT EXISTS (
                                  SELECT 1 FROM modversions
                                  WHERE modversions.mod_id = mods.id
                              )
                              AND NOT EXISTS (
                                  SELECT 1 FROM maven_artifacts
                                  WHERE maven_artifacts.mod_id = mods.id
                              )
                              AND NOT EXISTS (
                                  SELECT 1 FROM mod_dependencies
                                  WHERE mod_dependencies.mod_id = mods.id
                                     OR mod_dependencies.dependency_mod_id = mods.id
                              )""",  # nosec B608
                        mod_ids,
                    )
                for mod_id, provider, project_id, old_side, linked_side in reversed(
                    context.get("linked_mods", ())
                ):
                    if mod_id in retained:
                        continue
                    cursor.execute(
                        """UPDATE mods
                           SET integration_provider = NULL,
                               integration_project_id = NULL,
                               side = IF(side = %s, %s, side)
                            WHERE id = %s
                              AND integration_provider = %s
                              AND integration_project_id = %s
                              AND NOT EXISTS (
                                  SELECT 1 FROM modversions
                                  WHERE modversions.mod_id = mods.id
                                    AND modversions.integration_version_id IS NOT NULL
                              )""",
                        (linked_side, old_side, mod_id, provider, project_id),
                    )
        except Exception:
            logger.exception("Unable to roll back a failed Modrinth dependency import.")
            return

        for version_id in reversed(unused):
            context["created_versions"][version_id].rollback(r2_client, r2_bucket)

    @classmethod
    def materialize(
        cls,
        mod,
        build,
        integration_version_id,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        installed_jar_filename=None,
        http=None,
        _provider=None,
        _external=None,
        _dependency_path=(),
        _dependency_context=None,
        _stored_minecraft=None,
        _stored_modloader=None,
        _build_rules=None,
        resolve_dependencies=True,
        dependency_overrides=None,
        _preview=False,
    ):
        """Materialize one graph and remove newly created rows on failure."""
        sources = {}
        if _external is None and _dependency_context is None and getattr(mod, "maven_artifact_ids", ()):
            sources = cls._maven_sources(mod, refresh=False)
            mod = cls._source_for_import(mod, _stored_minecraft or build.minecraft, integration_version_id, sources)
        root_graph = (
            _dependency_context is None
            and str(getattr(mod, "integration_provider", "") or "").upper()
            == MODRINTH
        )
        if not isinstance(resolve_dependencies, bool):
            raise IntegrationError("resolve_dependencies must be true or false.")
        saved = getattr(mod, "integration_settings", None) or ModIntegrationSettings()
        explicit_overrides = dependency_overrides is not None
        if explicit_overrides and mod.integration_provider == MAVEN:
            raise IntegrationError("Dependency overrides require Modrinth dependency resolution.")
        if dependency_overrides is None:
            dependency_overrides = saved.dependency_overrides if root_graph and resolve_dependencies else {}
        if (
            not isinstance(dependency_overrides, dict)
            or len(dependency_overrides) > MAX_MODRINTH_DEPENDENCY_PROJECTS
            or any(
                not isinstance(key, str) or external_id(key) != key
                or (slug is not None and (not isinstance(slug, str) or not slug.strip()))
                for key, slug in dependency_overrides.items()
            )
        ):
            raise IntegrationError("Map Modrinth project IDs to local mod slugs or null.")
        if dependency_overrides and not (root_graph and resolve_dependencies):
            raise IntegrationError("Dependency overrides require Modrinth dependency resolution.")
        if root_graph or _preview:
            # A library can be updated independently of the parent that chose
            # its fork. Inherited choices belong to this build, never to the
            # library's own persistent settings.
            if root_graph and resolve_dependencies and getattr(build, "id", None) is not None:
                if _build_rules is None:
                    _build_rules = ModDependency.inherited_for_build(build.id)
            _dependency_context = {
                "plugin": getattr(mod, "modtype", None) == "PLUGIN",
                "resolve": resolve_dependencies,
                "overrides": dependency_overrides,
                "inherited": (_build_rules or {}).get(mod.id, {}),
                "explicit_overrides": explicit_overrides,
                "replacements": {},
                "externals": {},
                "mods": {},
                "processed": set(),
                "created_mods": set(),
                "linked_mods": [],
                "created_versions": {},
                "dependency_edges": [],
            }
        if _preview or dependency_overrides:
            # Validate the complete graph before an override can cause an import.
            # The apply pass reuses the exact releases resolved in this pass.
            plan = {"dependencies": [], "conflicts": []}
            _dependency_context["preview"] = plan
            _dependency_context["reused"] = set()
            _dependency_context["projects"] = {}
            reused = cls._materialize(
                mod, build, integration_version_id, user_id, None, http=http,
                installed_jar_filename=installed_jar_filename,
                _provider=_provider, _external=_external, _dependency_context=_dependency_context,
                _stored_minecraft=_stored_minecraft, _stored_modloader=_stored_modloader,
            )
            unknown = dependency_overrides.keys() - {
                item["project_id"] for item in plan["dependencies"]
            }
            if unknown and explicit_overrides:
                raise IntegrationError("Unknown dependency project IDs: " + ", ".join(sorted(unknown)))
            old_replacements = {
                slug for project, slug in saved.dependency_overrides.items()
                if slug and _preview and explicit_overrides and dependency_overrides.get(project) != slug
            }
            if old_replacements or (dependency_overrides and not reused):
                graph = ModDependency.graph()
            if old_replacements:
                retained = old_replacements.intersection(
                    edge["name"] for edge in ModDependency.reachable_edges(graph, [mod.id])
                )
                if retained:
                    plan["warnings"] = [
                        f'The previous replacement "{slug}" is still required by a saved Solder dependency. '
                        "Changing the override will keep this dependency."
                        for slug in sorted(retained)
                    ]
            if dependency_overrides and not reused:
                # The build editor also walks previously declared edges, even
                # those attached to a local replacement or a nested dependency.
                roots = {
                    item.id for group in ("mods", "replacements")
                    for item in _dependency_context[group].values() if item and item.id
                }
                plan["conflicts"].extend(
                    ModDependency.conflicts(graph, roots, dependency_overrides)
                )
            if _preview:
                if root_graph and sources and "minecraft" in plan.get("version", {}):
                    version = plan["version"]
                    version["minecraft"] = [game for game in version["minecraft"] if game not in sources]
                return plan
            if reused:
                return reused
            if plan["conflicts"]:
                raise IntegrationError(" ".join(plan["conflicts"]))
            del _dependency_context["preview"]
            _dependency_context["mods"].clear()
            _dependency_context["processed"].clear()
            _external = _dependency_context["externals"][mod.integration_project_id]
        try:
            return cls._materialize(
                mod,
                build,
                integration_version_id,
                user_id,
                upload_folder,
                r2_client=r2_client,
                r2_bucket=r2_bucket,
                installed_jar_filename=installed_jar_filename,
                http=http,
                _provider=_provider,
                _external=_external,
                _dependency_path=_dependency_path,
                _dependency_context=_dependency_context,
                _stored_minecraft=_stored_minecraft,
                _stored_modloader=_stored_modloader,
            )
        except Exception:
            changed_graph = root_graph and any(
                _dependency_context.get(key)
                for key in (
                    "created_mods",
                    "linked_mods",
                    "created_versions",
                    "dependency_edges",
                )
            )
            if changed_graph:
                cls._rollback_modrinth_materialization(
                    _dependency_context,
                    r2_client=r2_client,
                    r2_bucket=r2_bucket,
                )
            raise

    @classmethod
    def _materialize(
        cls,
        mod,
        build,
        integration_version_id,
        user_id,
        upload_folder,
        *,
        r2_client=None,
        r2_bucket=None,
        installed_jar_filename=None,
        http=None,
        _provider=None,
        _external=None,
        _dependency_path=(),
        _dependency_context=None,
        _stored_minecraft=None,
        _stored_modloader=None,
    ):
        if not mod.integration_provider or not mod.integration_project_id:
            raise IntegrationError("This mod is not managed by an integration.")
        inherit_filename = installed_jar_filename is None
        try:
            installed_jar_filename = Modversion.normalize_installed_jar_filename(installed_jar_filename)
        except ValueError as error:
            raise IntegrationError(str(error)) from error
        if installed_jar_filename and mod.integration_provider not in {MODRINTH, MAVEN}:
            raise IntegrationError("An installed JAR filename requires a Modrinth or Maven release.")
        if not mod.name or secure_filename(mod.name) != mod.name:
            raise IntegrationError(
                "The managed mod slug contains unsafe filename characters."
            )

        preview = (_dependency_context or {}).get("preview")
        existing = Modversion.get_by_integration(mod.id, integration_version_id) if mod.id else None
        saved = getattr(mod, "integration_settings", None) or ModIntegrationSettings()
        if inherit_filename and not existing:
            installed_jar_filename = saved.installed_jar_filename
        if existing and installed_jar_filename and installed_jar_filename != (
            getattr(existing, "installed_jar_filename", None) or f"{mod.name}-{existing.version}.jar"
        ):
            raise IntegrationError("This version is already stored with a different installed JAR filename.")
        if preview is not None and not _dependency_path:
            preview["installed_jar_filename"] = (
                getattr(existing, "installed_jar_filename", None) if existing else installed_jar_filename
            )
        if existing and _external is None and not (
            (_dependency_context or {}).get("explicit_overrides") and _dependency_context["overrides"]
        ):
            # Existing roots are a no-op in both modes. In particular, a dry
            # run must not promise to import dependencies of a reused release.
            if preview is not None:
                preview.update(already_imported=True, version={
                    "id": integration_version_id, "version": existing.version,
                })
            elif (_dependency_context or {}).get("explicit_overrides") and saved.dependency_overrides:
                with transaction() as cur:
                    saved.lock_project(cur, mod)
                    ModIntegrationSettings(saved.installed_jar_filename).save(cur, mod.id)
            return MaterializedVersion(existing, False)

        provider = _provider or provider_for_user(
            mod.integration_provider, user_id, http=http
        )
        modtype = getattr(mod, "modtype", "MOD")
        if modtype == "PLUGIN":
            if mod.integration_provider != MODRINTH:
                raise IntegrationError("Only Modrinth can import plugin versions.")
            build = SimpleNamespace(
                minecraft=build.minecraft, modloader=ModrinthProvider.release_loader(mod, build.modloader)
            )
        external = _external
        if external is None:
            project = provider.get_project(mod.integration_project_id)
            if not project.available or not project.distribution_allowed:
                raise IntegrationError(
                    "This provider no longer permits this project to be imported."
                )
            external = provider.get_version(
                mod.integration_project_id,
                str(integration_version_id),
                build.minecraft,
                build.modloader,
            )
        if (
            normalize_provider(external.provider) != mod.integration_provider
            or external_id(external.project_id)
            != external_id(mod.integration_project_id)
            or external_id(external.version_id)
            != external_id(integration_version_id)
        ):
            raise IntegrationError(
                "The resolved provider version does not belong to this mod."
            )
        if mod.integration_provider == MODRINTH and not ModrinthProvider.matches_type(external, modtype):
            raise IntegrationError("The selected Modrinth release does not match this package type.")
        if preview is not None:
            if not _dependency_path:
                preview.update(version=external.management_json(), already_imported=bool(existing))
            elif existing:
                _dependency_context["reused"].add(external.project_id)
        if mod.integration_provider == GITHUB:
            if preview is not None:
                if str(mod.modtype or "").upper() != "CONFIG":
                    raise IntegrationError("GitHub versions require a CONFIG mod.")
                return
            return cls._materialize_github_config(
                mod,
                build,
                external,
                provider,
                upload_folder,
                r2_client=r2_client,
                r2_bucket=r2_bucket,
                stored_minecraft=_stored_minecraft,
                stored_modloader=_stored_modloader,
            )
        selected_loader = external.loader_for_build(build.modloader)
        if build.modloader and external.loaders and selected_loader is None:
            raise IntegrationError("The selected version does not support this modloader.")
        stored_minecraft = _stored_minecraft or build.minecraft
        stored_modloader = _stored_modloader or selected_loader
        external.validate_compatibility(stored_minecraft, stored_modloader)
        if modtype == "PLUGIN":
            # The modloader column filters builds. A plugin platform is
            # independent of the modpack's loader.
            stored_modloader = None

        if mod.integration_provider == MODRINTH and (_dependency_context or {}).get("resolve", True):
            project_id = external_id(mod.integration_project_id)
            if project_id in _dependency_path:
                chain = " -> ".join((*_dependency_path, project_id))
                raise IntegrationError(
                    f"Modrinth returned a circular required dependency: {chain}."
                )
            dependency_path = (*_dependency_path, project_id)
            if _dependency_context is None:
                _dependency_context = {
                    "externals": {},
                    "mods": {},
                    "processed": set(),
                }
            previous_external = _dependency_context["externals"].get(project_id)
            if (
                previous_external is not None
                and previous_external.version_id != external.version_id
            ):
                raise IntegrationError(
                    "Modrinth required two different versions of "
                    f'project "{project_id}" in the same dependency graph.'
                )
            _dependency_context["externals"][project_id] = external
            _dependency_context["mods"][project_id] = mod
            cls._materialize_modrinth_dependencies(
                mod,
                build,
                external,
                provider,
                user_id,
                upload_folder,
                r2_client=r2_client,
                r2_bucket=r2_bucket,
                dependency_path=dependency_path,
                dependency_context=_dependency_context,
                stored_minecraft=stored_minecraft,
                stored_modloader=stored_modloader,
            )

        if preview is not None:
            return
        if existing:
            if not _dependency_path and (_dependency_context or {}).get("explicit_overrides"):
                settings = ModIntegrationSettings(saved.installed_jar_filename, _dependency_context["overrides"])
                if settings != saved:
                    with transaction() as cur:
                        settings.lock_project(cur, mod)
                        settings.save(cur, mod.id)
            return MaterializedVersion(existing, False)

        settings = None
        if not _dependency_path:
            rules = saved.dependency_overrides
            if (_dependency_context or {}).get("explicit_overrides"):
                rules = _dependency_context["overrides"]
            candidate = ModIntegrationSettings(installed_jar_filename, rules)
            if candidate != saved:
                settings = candidate
        version_minecraft, _minecraft_versions = minecraft_version_storage(
            stored_minecraft
        )
        version_name = cls._local_version(
            mod, external, version_minecraft or build.minecraft
        )
        destination_folder = Path(upload_folder, mod.name)
        destination_folder.mkdir(parents=True, exist_ok=True)
        jar_filename = f"{mod.name}-{version_name}.jar"
        zip_filename = f"{mod.name}-{version_name}.zip"
        final_jar = destination_folder / jar_filename
        final_zip = destination_folder / zip_filename

        artifacts = _ImportArtifacts()
        try:
            with tempfile.TemporaryDirectory(
                prefix=".solder-integration-", dir=destination_folder
            ) as staging_directory:
                staged_jar = Path(staging_directory, jar_filename)
                staged_zip = Path(staging_directory, zip_filename)
                _downloaded_size, jar_md5 = provider.download(
                    external, staged_jar
                )
                jar_filesize = staged_jar.stat().st_size
                Mod.package_jar(staged_zip, staged_jar, installed_jar_filename or jar_filename, modtype)
                artifacts.publish(staged_jar, final_jar)
                artifacts.publish(staged_zip, final_zip)
                package_md5 = Mod.file_md5(final_zip)
                package_size = final_zip.stat().st_size

            if r2_client is not None and r2_bucket:
                artifacts.upload(r2_client, r2_bucket, final_zip, "application/zip")
                artifacts.upload(r2_client, r2_bucket, final_jar, "application/java-archive")

            version = Modversion.new(
                mod.id,
                version_name,
                stored_minecraft,
                package_md5,
                package_size,
                "0",
                "0",
                jar_md5,
                modloader=stored_modloader,
                integration_version_id=external.version_id,
                jarfilesize=jar_filesize,
                installed_jar_filename=installed_jar_filename,
                archive_jar_path=installed_jar_filename or jar_filename,
                integration_mod=mod,
                integration_settings=settings,
                download_source=cls._provider_download_source(
                    external, md5=jar_md5, filesize=jar_filesize
                ),
            )
            if _dependency_context is not None:
                _dependency_context.setdefault("created_versions", {})[version.id] = artifacts
            return MaterializedVersion(version, True)
        except VersionNameTaken as error:
            raced = Modversion.get_by_integration(mod.id, external.version_id)
            if raced:
                return MaterializedVersion(raced, False)
            raise IntegrationError(str(error)) from error
        except IntegrationChangedError:
            artifacts.rollback(r2_client, r2_bucket)
            raise
        except Exception:
            raced = Modversion.get_by_integration(mod.id, integration_version_id)
            if raced:
                if mod.integration_provider in {MODRINTH, MAVEN}:
                    provider._validate_download_url(external.download_url)
                    source = cls._provider_download_source(
                        external,
                        md5=raced.jarmd5,
                        filesize=raced.jarfilesize,
                    )
                    if source is not None:
                        Modversion.store_download_source(raced.id, source)
                return MaterializedVersion(raced, False)
            artifacts.rollback(r2_client, r2_bucket)
            raise
