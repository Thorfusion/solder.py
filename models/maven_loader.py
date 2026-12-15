"""Published SolderPy Modpack Loader artifacts from Thorfusion Maven."""

from dataclasses import dataclass
import re

from .maven import MavenError, MavenMetadataClient, MavenRepository, artifact_directory_url


_GROUP = "com.thorfusion"
_ARTIFACT = "solderpy-loader"
_REPOSITORY = MavenRepository(0, "Thorfusion", "https://mavenfiles.thorfusion.com/thorfusion/")
_DIRECTORY = artifact_directory_url(_REPOSITORY.base_url, _GROUP, _ARTIFACT)
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,49}")


@dataclass(frozen=True)
class MavenLoaderFile:
    version: str
    file_only: bool
    sha512: str

    def __post_init__(self):
        if not _VERSION.fullmatch(self.version):
            raise MavenError("Invalid Thorfusion Maven Loader coordinate.")
        if not re.fullmatch("[0-9a-f]{128}", self.sha512):
            raise MavenError("The Maven Loader has an invalid SHA-512 checksum.")

    @property
    def filename(self):
        classifier = "-file-only" if self.file_only else ""
        return f"{_ARTIFACT}-{self.version}{classifier}.jar"

    @property
    def download_url(self):
        return f"{_DIRECTORY}{self.version}/{self.filename}"


def loader_versions(*, http=None):
    client = MavenMetadataClient(_REPOSITORY, http=http)
    versions = client.versions(_GROUP, _ARTIFACT)
    return tuple(
        version for version in reversed(versions)
        if _VERSION.fullmatch(version) and version != "latest" and not version.upper().endswith("-SNAPSHOT")
    )


def resolve_loader_file(selector, *, file_only=False, local_manifest=False, http=None):
    source, _, version = str(selector).partition(":")
    if source != "maven" or not _VERSION.fullmatch(version):
        raise MavenError("Invalid Thorfusion Maven Loader selection.")
    client = MavenMetadataClient(_REPOSITORY, http=http)
    if version == "latest":
        version = client.latest_release(_GROUP, _ARTIFACT)
        if not _VERSION.fullmatch(version):
            raise MavenError("The Maven repository returned an invalid Loader release.")
    elif version not in loader_versions(http=client.http):
        raise MavenError("The selected Loader version is not published on Thorfusion Maven.")
    jar = f"{_DIRECTORY}{version}/{_ARTIFACT}-{version}"
    if file_only or local_manifest:
        # Releases predating the file-only distribution cannot read bundled manifests.
        local_checksum = client.sha512(jar + "-file-only.jar")
        if local_checksum is None:
            raise MavenError(
                f"The selected Maven Loader release ({version}) has no file-only distribution "
                "with a published SHA-512 checksum. Included manifests require that distribution."
            )
    checksum = local_checksum if file_only else client.sha512(jar + ".jar")
    if checksum is None:
        raise MavenError("The selected Maven Loader JAR is missing its SHA-512 checksum.")
    return MavenLoaderFile(version, file_only, checksum)
