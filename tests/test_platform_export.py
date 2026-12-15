import io
import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from tests.environment import configure_test_environment


configure_test_environment()

from models.integration import ExternalVersion, IntegrationError, ModrinthProvider  # noqa: E402
from models.advanced_optional import AdvancedOptionalGroup, AdvancedOptionalItem  # noqa: E402
from models.mcinstance import MCInstanceBuild, MCInstancePackage  # noqa: E402
from models.platform_export import (  # noqa: E402
    CurseForgeDownloaderAPI,
    CurseForgeFile,
    NativeModrinthFile,
    PlatformExportError,
    PlatformPackExport,
)


SHA1 = "1" * 40
SHA512 = "2" * 128
REPOSITORY = "https://cdn.example.test/mods/"
APPLICATION = "https://solder.example.test/"
SIGNING_CONFIG = {
    "required": True,
    "algorithm": "SHA256withECDSA",
    "curve": "secp256r1",
    "publicKeyFormat": "X.509",
    "encoding": "base64",
    "keyId": "sha256:test",
    "publicKey": "test-public-key",
}


class FakeResponse:
    def __init__(self, payload, status_code=200, body=b""):
        self.payload = payload
        self.status_code = status_code
        self.body = body
        self.headers = {"content-length": str(len(body))} if body else {}
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("request failed")

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start : start + chunk_size]

    def close(self):
        self.closed = True


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def build(minecraft="1.7.10", loader="FORGE"):
    return MCInstanceBuild(
        id=7,
        version="2.0",
        minecraft=minecraft,
        forge=f"{minecraft}-10.13.4.1614",
        modpack_id=3,
        modpack_name="Example Pack",
        modpack_slug="example-pack",
        modloader=loader,
        is_published=True,
        private=False,
    )


def package(slug="manual-mod", **changes):
    values = {
        "mod_id": 11,
        "name": slug,
        "pretty_name": slug.replace("-", " ").title(),
        "description": "Example package",
        "version": "1.0",
        "md5": "a" * 32,
        "jarmd5": "b" * 32,
        "side": "BOTH",
        "modtype": "MOD",
        "optional": False,
        "modloader": "FORGE",
        "minecraft": "1.7.10",
        "integration_provider": None,
        "integration_project_id": None,
        "integration_version_id": None,
    }
    values.update(changes)
    values.setdefault("id", values["mod_id"] + 1000)
    values.setdefault("membership_id", {11: 45, 12: 44}.get(values["mod_id"], values["mod_id"] + 33))
    return MCInstancePackage(**values)


def modrinth_package():
    return package(
        "native-mod",
        mod_id=12,
        side="CLIENT",
        optional=True,
        integration_provider="MODRINTH",
        integration_project_id="project123",
        integration_version_id="version123",
    )


def manifest_package(selected, membership_id):
    """The persisted API read model, including metadata absent from export rows."""
    values = asdict(selected)
    values.update(
        id=selected.id or selected.mod_id + 1000,
        membership_id=membership_id,
        modname=selected.name,
        mcversion=selected.minecraft,
        optional=selected.optional_state,
        filesize=5678,
        jarfilesize=1234,
        enforce=True,
        author="Example Author",
        link="https://example.test/mod",
    )
    return SimpleNamespace(**values)


def external_version():
    return ExternalVersion(
        provider="MODRINTH",
        project_id="project123",
        version_id="version123",
        name="Native Mod",
        version_number="1.0",
        game_versions=("1.7.10",),
        loaders=("FORGE",),
        release_type="release",
        date_published=None,
        filename="native-mod.jar",
        download_url=(
            "https://cdn.modrinth.com/data/project123/versions/"
            "version123/native-mod.jar"
        ),
        hashes={"sha1": SHA1, "sha512": SHA512},
        size=1234,
    )


def override_version():
    return ExternalVersion(
        provider="MODRINTH",
        project_id="eh8us8FY",
        version_id="tx-version",
        name="TX Loader",
        version_number="1.0",
        game_versions=("1.7.10",),
        loaders=("FORGE",),
        release_type="release",
        date_published="2025-01-01T00:00:00Z",
        filename="txloader.jar",
        download_url=(
            "https://cdn.modrinth.com/data/eh8us8FY/versions/"
            "tx-version/txloader.jar"
        ),
        hashes={"sha1": SHA1, "sha512": SHA512},
        size=4321,
    )


def export_override():
    return SimpleNamespace(
        id=1,
        name="TX Loader",
        modrinth_project_id="eh8us8FY",
        curseforge_project_id=706505,
        side="CLIENT",
        enabled=True,
        built_in=True,
    )


def overridden_package():
    return package(
        "native-mod",
        mod_id=12,
        side="CLIENT",
        optional=True,
        integration_provider="MODRINTH",
        integration_project_id="eh8us8FY",
        integration_version_id="tx-version",
    )


def manually_synced_package():
    return replace(
        overridden_package(),
        curseforge_project_id="706505",
        curseforge_file_id="7000001",
    )


def downloader_version(project_id, version_id):
    versions = {
        ("5LpwENAj", "loader-version"): (
            "0.1.0",
            "solderpy-loader-0.1.0.jar",
        ),
        ("zCFNaupz", "relauncher-version"): (
            "1.1.1",
            "relauncher-universal-1.1.1.jar",
        ),
        ("cUtsYbG5", "6Qimuf4A"): ("2.7", "mcinstanceloader-2.7.jar"),
        ("cUtsYbG5", "ett5hobb"): ("2.6", "mcinstanceloader-2.6.jar"),
        ("4dRu1OUz", "V3i1l5tv"): (
            "1.9.1",
            "!mod-director-launchwrapper-1.9.1.jar",
        ),
    }
    version, filename = versions[(project_id, version_id)]
    return ExternalVersion(
        provider="MODRINTH",
        project_id=project_id,
        version_id=version_id,
        name=version,
        version_number=version,
        game_versions=("1.7.10",),
        loaders=("FORGE",),
        release_type="release",
        date_published="2025-01-01T00:00:00Z",
        filename=filename,
        download_url=(
            f"https://cdn.modrinth.com/data/{project_id}/versions/"
            f"{version_id}/{filename}"
        ),
        hashes={"sha1": SHA1, "sha512": SHA512},
        size=1234,
    )


def curseforge_file(project_id, file_id):
    names = {
        (1702825, 7000000): "SolderPy Modpack Loader 0.1.0",
        (1491728, 7100000): "Relauncher 1.1.1",
        (576287, 4920730): "1.7.10 - 2.7",
        (576287, 4428492): "1.7.10-2.6",
        (650242, 6436962): "1.9.1",
        (969109, 5071845): "1.0-pre1",
    }
    return CurseForgeFile(
        project_id=project_id,
        file_id=file_id,
        display_name=names[(project_id, file_id)],
        filename=f"downloader-{file_id}.jar",
        game_versions=("1.7.10", "Forge"),
        published="2025-01-01T00:00:00Z",
    )


class PlatformPackExportTests(unittest.TestCase):
    def setUp(self):
        modrinth = patch(
            "models.platform_export.ModrinthProvider.get_version",
            side_effect=lambda project_id, version_id, _minecraft, _loader: (
                downloader_version(project_id, version_id)
            ),
        )
        curseforge = patch(
            "models.platform_export.CurseForgeDownloaderAPI.get_file",
            side_effect=lambda project_id, file_id, _minecraft, _loader=None: (
                curseforge_file(project_id, int(file_id))
            ),
        )
        self.get_downloader_version = modrinth.start()
        self.get_curseforge_file = curseforge.start()
        signing = patch(
            "models.platform_export.BootstrapSigning.public_config",
            return_value=dict(SIGNING_CONFIG),
        )
        self.get_signing_config = signing.start()
        self.addCleanup(modrinth.stop)
        self.addCleanup(curseforge.stop)
        self.addCleanup(signing.stop)
        self.manifest_packages = [
            manifest_package(modrinth_package(), 44),
            manifest_package(package(), 45),
        ]
        self.manifest_groups = []
        self.manifest_dependencies = {}
        self.manifest_modpack = SimpleNamespace(
            id=3, slug="example-pack", name="Example Pack", optional_mode=0,
            remove_unlisted_mod_files=True, always_hash_files=True,
        )

        def stored_build(_id):
            values = asdict(build())
            values.update(java_runtime="jre-legacy", min_memory=2048)
            values["get_modversions_api"] = lambda **kwargs: [
                item for item in self.manifest_packages
                if item.side in {"BOTH", kwargs.get("target", "client").upper()}
            ]
            return SimpleNamespace(**values)

        for target, effect in (
            ("models.build.Build.get_by_id", stored_build),
            ("models.modpack.Modpack.get_by_id", lambda _id: self.manifest_modpack),
            ("models.advanced_optional.AdvancedOptional.get_active_groups", lambda _id: self.manifest_groups),
            ("models.mod_dependency.ModDependency.get_for_build_api", lambda _id: self.manifest_dependencies),
        ):
            stub = patch(target, side_effect=effect)
            stub.start()
            self.addCleanup(stub.stop)

    def test_downloader_native_project_mappings_include_dependencies(self):
        loader = PlatformPackExport.native_project_mapping("5LpwENAj")
        relauncher = PlatformPackExport.native_project_mapping("zCFNaupz")
        mcil = PlatformPackExport.native_project_mapping("cUtsYbG5")
        filedirector = PlatformPackExport.native_project_mapping("4dRu1OUz")

        self.assertEqual(loader.curseforge_project_id, 1702825)
        self.assertEqual(relauncher.curseforge_project_id, 1491728)
        self.assertEqual(mcil.curseforge_project_id, 576287)
        self.assertEqual(filedirector.curseforge_project_id, 650242)
        self.assertIsNone(
            PlatformPackExport.native_project_mapping("not-a-downloader")
        )

    def test_enabled_downloaders_collect_unique_bootstrap_projects(self):
        self.assertEqual(
            PlatformPackExport.bootstrap_project_ids(
                ("solderpyloader", "mcil", "filedirector")
            ),
            ("5LpwENAj", "zCFNaupz", "cUtsYbG5", "4dRu1OUz"),
        )

    def test_curseforge_api_lists_compatible_files_with_secret_header(self):
        response = FakeResponse(
            {
                "data": [
                    {
                        "id": 4920730,
                        "modId": 576287,
                        "isAvailable": True,
                        "displayName": "1.7.10 - 2.7",
                        "fileName": "mcinstanceloader-2.7.jar",
                        "fileDate": "2023-12-02T00:00:00Z",
                        "fileLength": 4321,
                        "hashes": [
                            {"algo": 2, "value": "a" * 32},
                            {"algo": 1, "value": SHA1},
                        ],
                        "gameVersions": ["1.7.10", "Forge"],
                    }
                ],
                "pagination": {"resultCount": 1, "totalCount": 1},
            }
        )
        http = FakeHTTP([response])

        files = CurseForgeDownloaderAPI("secret", http=http).list_files(
            576287, "1.7.10"
        )

        self.assertEqual([file.file_id for file in files], [4920730])
        self.assertEqual(files[0].sha1, SHA1)
        self.assertEqual(files[0].size, 4321)
        url, request_data = http.calls[0]
        self.assertEqual(
            url, "https://api.curseforge.com/v1/mods/576287/files"
        )
        self.assertEqual(request_data["headers"]["x-api-key"], "secret")
        self.assertEqual(request_data["params"]["gameVersion"], "1.7.10")
        self.assertFalse(request_data["allow_redirects"])
        self.assertTrue(response.closed)

    def test_curseforge_sync_prefers_an_exact_sha1_match(self):
        hash_match = CurseForgeFile(
            project_id=706505,
            file_id=10,
            display_name="Unrelated display name",
            filename="different.jar",
            game_versions=("1.7.10", "Forge"),
            published="2025-01-01T00:00:00Z",
            sha1=SHA1,
            size=999,
        )
        filename_match = replace(
            hash_match,
            file_id=11,
            filename=override_version().filename,
            sha1=None,
            size=override_version().size,
        )

        matched = PlatformPackExport._matching_curseforge_file(
            export_override(),
            override_version(),
            (filename_match, hash_match),
        )

        self.assertEqual(matched.file_id, 10)

    def test_curseforge_sync_matches_filename_and_filesize(self):
        matching = CurseForgeFile(
            project_id=706505,
            file_id=12,
            display_name="Unrelated display name",
            filename=override_version().filename.upper(),
            game_versions=("1.7.10", "Forge"),
            published="2025-01-01T00:00:00Z",
            size=override_version().size,
        )

        matched = PlatformPackExport._matching_curseforge_file(
            export_override(), override_version(), (matching,)
        )

        self.assertEqual(matched.file_id, 12)

    def test_curseforge_sync_matches_modrinth_version_number(self):
        matching = CurseForgeFile(
            project_id=706505,
            file_id=13,
            display_name="TX Loader v1.0 for legacy Minecraft",
            filename="tx-loader-release.jar",
            game_versions=("1.7.10", "Forge"),
            published="2025-01-01T00:00:00Z",
        )

        matched = PlatformPackExport._matching_curseforge_file(
            export_override(), override_version(), (matching,)
        )

        self.assertEqual(matched.file_id, 13)

    def test_curseforge_sync_does_not_match_a_longer_version_number(self):
        wrong_version = CurseForgeFile(
            project_id=706505,
            file_id=14,
            display_name="TX Loader 1.0.1",
            filename="tx-loader-1.0.1.jar",
            game_versions=("1.7.10", "Forge"),
            published="2025-01-01T00:00:00Z",
        )

        with self.assertRaisesRegex(
            PlatformExportError, "no CurseForge file matching"
        ):
            PlatformPackExport._matching_curseforge_file(
                export_override(), override_version(), (wrong_version,)
            )

    def test_curseforge_api_rejects_files_for_another_modloader(self):
        response = FakeResponse(
            {
                "data": [
                    {
                        "id": 4920730,
                        "modId": 576287,
                        "isAvailable": True,
                        "fileName": "downloader.jar",
                        "gameVersions": ["1.7.10", "Fabric"],
                    }
                ],
                "pagination": {"resultCount": 1, "totalCount": 1},
            }
        )
        files = CurseForgeDownloaderAPI(
            "secret", http=FakeHTTP([response])
        ).list_files(576287, "1.7.10", "FORGE")

        self.assertEqual(files, ())

    def test_curseforge_api_requires_an_installation_key(self):
        with self.assertRaisesRegex(PlatformExportError, "CURSEFORGE_API_KEY"):
            CurseForgeDownloaderAPI(None)

    def test_default_solderpy_loader_export_contains_only_api_config(self):
        archive = PlatformPackExport.render_solderpy_loader(
            build(), APPLICATION, selector="recommended"
        )

        with archive, zipfile.ZipFile(archive) as result:
            self.assertEqual(
                set(result.namelist()),
                {"config/solderpy-loader.json"},
            )
            config = json.loads(result.read("config/solderpy-loader.json"))
        self.assertEqual(config["api"], "https://solder.example.test/api/")
        self.assertEqual(config["modpack"], "example-pack")
        self.assertEqual(config["build"], "recommended")
        self.assertEqual(config["manifestVerification"], SIGNING_CONFIG)
        self.assertNotIn("privateKey", json.dumps(config))

    def test_solderpy_loader_export_adds_relauncher_java_policy(self):
        archive = PlatformPackExport.render_solderpy_loader(
            replace(build(), min_java="1.8.0_422"), APPLICATION,
            public_repo_url=REPOSITORY, delivery="bundled",
        )

        with archive, zipfile.ZipFile(archive) as result:
            self.assertEqual(
                set(result.namelist()),
                {
                    "config/solderpy-loader.json",
                    "config/solderpy-loader/client.json",
                    "config/solderpy-loader/server.json",
                    "config/relauncher/config.cfg",
                },
            )
            relauncher = result.read(
                "config/relauncher/config.cfg"
            ).decode("utf-8")

        self.assertIn("java.versions = 8\n", relauncher)
        self.assertIn("enabled = false\n", relauncher)

    def test_local_loader_export_accepts_legacy_unset_java(self):
        archive = PlatformPackExport.render_solderpy_loader(
            replace(build(), min_java="None"), None, public_repo_url=REPOSITORY, delivery="bundled",
        )
        with archive, zipfile.ZipFile(archive) as result:
            self.assertIn("config/solderpy-loader/client.json", result.namelist())
            self.assertNotIn("config/relauncher/config.cfg", result.namelist())

    def test_local_loader_archive_preserves_repository_directory_for_jars_and_zips(self):
        self.manifest_packages[0].jarmd5 = None
        for repository in (REPOSITORY, REPOSITORY.rstrip("/")):
            with self.subTest(repository=repository):
                archive = PlatformPackExport.render_solderpy_loader(
                    build(), None, public_repo_url=repository, delivery="bundled",
                )
                with archive, zipfile.ZipFile(archive) as result:
                    manifest = json.loads(result.read("config/solderpy-loader/client.json"))
                urls = {entry["name"]: entry["download"]["url"] for entry in manifest["packages"]}
                self.assertEqual(urls, {
                    "native-mod": REPOSITORY + "native-mod/native-mod-1.0.zip",
                    "manual-mod": REPOSITORY + "manual-mod/manual-mod-1.0.jar",
                })

    def test_solderpy_loader_rejects_invalid_minimum_java(self):
        with self.assertRaisesRegex(
            PlatformExportError, "Minimum Java Version"
        ):
            PlatformPackExport.render_solderpy_loader(
                replace(build(), min_java="newest"), APPLICATION,
                public_repo_url=REPOSITORY,
            )

    def test_solderpy_loader_export_fails_without_installation_signing_key(self):
        from models.bootstrap_signing import BootstrapSigningError

        self.get_signing_config.side_effect = BootstrapSigningError("missing")

        with self.assertRaisesRegex(
            PlatformExportError, "bootstrap signing key is unavailable"
        ):
            PlatformPackExport.render_solderpy_loader(
                build(), APPLICATION, delivery="hosted"
            )

    def test_local_loader_manifest_preserves_choices_dependencies_and_fallbacks(self):
        self.manifest_modpack.optional_mode = 1
        self.manifest_groups = [AdvancedOptionalGroup(
            id=8, build_id=7, name="Client extras", description="Optional additions",
            selection_type=0, sort_order=1,
            items=[AdvancedOptionalItem(
                id=1, group_id=8, build_modversion_id=44,
                selected_by_default=True, sort_order=0, optional_state=1,
                modversion_id=1012, mod_slug="native-mod",
                pretty_name="Native Mod", version="1.0",
            )],
        )]
        self.manifest_packages[0].optional = 1
        self.manifest_packages[1].jar_url_override = "https://override.example.test/mod.jar"
        self.manifest_packages[1].download_source_provider = "MAVEN"
        self.manifest_packages[1].download_source_url = "https://maven.example.test/mod.jar"
        self.manifest_dependencies = {11: [{"id": 12, "name": "native-mod"}]}
        self.manifest_packages.append(manifest_package(
            package("server-config", mod_id=13, modtype="CONFIG", side="SERVER", jarmd5=None), 46
        ))
        self.get_signing_config.side_effect = AssertionError("Local manifests must not need signing keys")
        archive = PlatformPackExport.render_solderpy_loader(
            replace(build(), private=True, is_published=False), None,
            delivery="bundled", public_repo_url=REPOSITORY,
            source_mode="solder", selector="latest",
        )
        with archive, zipfile.ZipFile(archive) as result:
            config = json.loads(result.read("config/solderpy-loader.json"))
            self.assertEqual(config["manifestFile"], "config/solderpy-loader/{target}.json")
            client = json.loads(result.read(config["manifestFile"].replace("{target}", "client")))
            server = json.loads(result.read(config["manifestFile"].replace("{target}", "server")))
        self.assertNotIn("api", config)
        self.assertNotIn("clientId", config)
        self.assertNotIn("manifestVerification", config)
        self.assertEqual(config["build"], "2.0")
        self.assertEqual(client["source"], "solder")
        self.assertEqual(client["groups"][0]["key"], "Client extras")
        self.assertEqual(client["groups"][0]["choices"][0]["membership_id"], 44)
        self.assertEqual(client["optional_mode"]["name"], "advanced")
        entries = {entry["membership_id"]: entry for entry in client["packages"]}
        self.assertEqual(entries[45]["download"]["format"], "jar")
        self.assertEqual(entries[45]["download"]["md5"], "b" * 32)
        self.assertEqual(entries[45]["download"]["filesize"], 1234)
        self.assertEqual(
            [source["provider"] for source in entries[45]["download"]["sources"]],
            ["override", "maven", "solder"],
        )
        self.assertEqual(entries[45]["dependencies"][0]["membership_id"], 44)
        self.assertTrue(entries[45]["dependencies"][0]["present"])
        self.assertTrue(client["update_policy"]["remove_unlisted_mod_files"])
        self.assertTrue(client["update_policy"]["always_hash_files"])
        self.assertNotIn(46, entries)
        self.assertEqual({entry["membership_id"] for entry in server["packages"]}, {45, 46})
        self.assertEqual(server["target"], "server")

    def test_platform_local_manifests_need_no_public_api_or_signing_key(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        self.get_signing_config.side_effect = AssertionError("Platform packs must be file-only compatible")
        for provider in ("modrinth", "curseforge"):
            with (
                self.subTest(provider=provider),
                patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                patch("models.platform_export.CurseForgeDownloaderAPI.list_files", return_value=(curseforge_file(1491728, 7100000),)),
            ):
                selected_build = replace(build(), version="2.0-Patch-1", private=True, is_published=False)
                renderer = PlatformPackExport.render_mrpack if provider == "modrinth" else PlatformPackExport.render_curseforge
                options = {} if provider == "modrinth" else {"curseforge_api_key": "test-key"}
                downloader = "solderpyloader:loader-version" if provider == "modrinth" else "solderpyloader:7000000"
                archive = renderer(
                    selected_build, [package()], downloader, REPOSITORY, "./mods/", None,
                    source_mode="solder", selector="2.0", **options,
                )
                with archive, zipfile.ZipFile(archive) as result:
                    config = json.loads(result.read("overrides/config/solderpy-loader.json"))
                    bootstrap = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
                self.assertEqual(config["build"], "2.0-Patch-1")
                self.assertEqual(bootstrap["build"]["version"], "2.0-Patch-1")
                self.assertEqual(config["platform"], provider)
                self.assertEqual(config["target"], "auto" if provider == "modrinth" else "client")
                self.assertNotIn("api", config)
                self.assertNotIn("manifestVerification", config)
                self.assertNotIn("clientId", config)

    def test_platform_exports_always_include_local_manifest_even_if_hosted_requested(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        for provider in ("modrinth", "curseforge"):
            for source in ("solder", "hybrid"):
                with (
                    self.subTest(provider=provider, source=source),
                    patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                    patch("models.platform_export.CurseForgeDownloaderAPI.list_files", return_value=(curseforge_file(1491728, 7100000),)),
                ):
                    renderer = PlatformPackExport.render_mrpack if provider == "modrinth" else PlatformPackExport.render_curseforge
                    options = {} if provider == "modrinth" else {"curseforge_api_key": "test-key"}
                    downloader = "solderpyloader:loader-version" if provider == "modrinth" else "solderpyloader:7000000"
                    archive = renderer(
                        replace(build(), version="2.0-Patch-1"), [package()], downloader,
                        REPOSITORY, "./mods/", APPLICATION,
                        source_mode=source, delivery="hosted", selector="2.0", **options,
                    )
                    with archive, zipfile.ZipFile(archive) as result:
                        config = json.loads(result.read("overrides/config/solderpy-loader.json"))
                        manifest = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
                    self.assertNotIn("api", config)
                    self.assertNotIn("manifestVerification", config)
                    self.assertEqual(manifest["build"]["version"], "2.0-Patch-1")
                    self.assertEqual(config["build"], "2.0-Patch-1")
                    self.assertEqual(config["platform"], provider)
                    self.assertEqual(config["source"], source)

    def test_mrpack_loader_manages_basic_optional_instead_of_requiring_native_file(self):
        selected = replace(modrinth_package(), optional_state=1, membership_id=44)
        self.manifest_packages[0].optional = 1
        with (
            patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
            patch("models.platform_export.ModrinthProvider.get_versions", return_value={"version123": external_version()}) as native_versions,
        ):
            archive = PlatformPackExport.render_mrpack(
                build(), [selected, package()], "solderpyloader:loader-version",
                REPOSITORY, "./mods/", APPLICATION, source_mode="hybrid",
            )
        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))
            config = json.loads(result.read("overrides/config/solderpy-loader.json"))
            manifest = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
        self.assertNotIn("mods/native-mod.jar", [entry["path"] for entry in index["files"]])
        self.assertFalse(config.get("launcherOwnedMemberships"))
        selected_manifest = next(item for item in manifest["packages"] if item["membership_id"] == 44)
        self.assertEqual(selected_manifest["install_owner"], "loader")
        self.assertEqual(selected_manifest["selection"]["state"], 1)
        self.assertNotIn(44, manifest["selection_policy"]["default_memberships"])
        native_versions.assert_not_called()

    def test_native_only_mrpack_preserves_platform_optional_choice(self):
        selected = replace(modrinth_package(), optional_state=1, membership_id=44)
        with patch("models.platform_export.ModrinthProvider.get_versions", return_value={"version123": external_version()}):
            archive = PlatformPackExport.render_mrpack(
                build(), [selected], "none", REPOSITORY, "./mods/", APPLICATION,
                source_mode="hybrid",
            )
        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))
        self.assertEqual(len(index["files"]), 1)
        self.assertEqual(index["files"][0]["env"]["client"], "optional")

    def test_native_sync_mapping_keeps_basic_optionals_under_loader_control(self):
        selected = replace(manually_synced_package(), optional_state=1)
        self.manifest_packages = [manifest_package(selected, selected.membership_id)]
        for platform in ("modrinth", "curseforge"):
            for source in ("hybrid", "solder"):
                with (
                    self.subTest(platform=platform, source=source),
                    patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                    patch("models.platform_export.ModrinthProvider.get_versions", return_value={"tx-version": override_version()}) as native_versions,
                    patch("models.platform_export.CurseForgeDownloaderAPI.list_files", return_value=(curseforge_file(1491728, 7100000),)),
                ):
                    render = PlatformPackExport.render_mrpack if platform == "modrinth" else PlatformPackExport.render_curseforge
                    options = {} if platform == "modrinth" else {"curseforge_api_key": "test-key"}
                    downloader = "solderpyloader:loader-version" if platform == "modrinth" else "solderpyloader:7000000"
                    archive = render(
                        build(), [selected], downloader, REPOSITORY, "./mods/", APPLICATION,
                        source_mode=source, export_overrides=[export_override()], **options,
                    )
                    with archive, zipfile.ZipFile(archive) as result:
                        config = json.loads(result.read("overrides/config/solderpy-loader.json"))
                        snapshot = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
                        native = json.loads(result.read("modrinth.index.json" if platform == "modrinth" else "manifest.json"))
                    self.assertFalse(config.get("launcherOwnedMemberships"))
                    self.assertEqual(snapshot["packages"][0]["install_owner"], "loader")
                    self.assertEqual(snapshot["packages"][0]["selection"]["state"], 1)
                    self.assertNotIn(selected.membership_id, snapshot["selection_policy"]["default_memberships"])
                    if platform == "modrinth":
                        self.assertNotIn("mods/txloader.jar", [item["path"] for item in native["files"]])
                    else:
                        self.assertNotIn(706505, [item["projectID"] for item in native["files"]])
                    if platform == "modrinth" or source == "solder":
                        native_versions.assert_not_called()

    def test_optional_mapping_filter_preserves_other_downloaders_and_standalone_mappings(self):
        mapping = export_override()
        selected = replace(manually_synced_package(), optional_state=1)
        for packages, launcher_handles_optional in (([selected], True), ([], False)):
            with self.subTest(packages=bool(packages), native_optional=launcher_handles_optional):
                self.assertEqual(
                    PlatformPackExport._active_export_overrides(
                        [mapping], "hybrid", packages,
                        launcher_handles_optional=launcher_handles_optional,
                    ),
                    (mapping,),
                )

    def test_local_mrpack_rejects_a_version_changed_during_native_resolution(self):
        selected = replace(modrinth_package(), optional=False)
        originals = [selected, package()]
        self.manifest_packages = [manifest_package(item, item.membership_id) for item in originals]

        def resolve_then_update(*_args, **_kwargs):
            self.manifest_packages[0].id += 1
            self.manifest_packages[0].version = "2.0"
            self.manifest_packages[0].jarmd5 = "c" * 32
            return {"version123": external_version()}

        with (
            patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
            patch("models.platform_export.ModrinthProvider.get_versions", side_effect=resolve_then_update),
            self.assertRaisesRegex(PlatformExportError, "build changed.*Try exporting again"),
        ):
            PlatformPackExport.render_mrpack(
                build(), originals, "solderpyloader:loader-version", REPOSITORY,
                "./mods/", APPLICATION, source_mode="hybrid",
            )

    def test_local_platform_snapshot_rejects_changed_group_selection(self):
        from copy import deepcopy
        from tests.test_bootstrap_manifest import group

        selected = replace(modrinth_package(), optional_state=2)
        originals = [selected, package()]
        self.manifest_packages = [manifest_package(item, item.membership_id) for item in originals]
        original_groups = [group(7, selected.membership_id)]
        for changed_field, value in (("selection_type", 0), ("selected_by_default", False)):
            with self.subTest(changed=changed_field):
                self.manifest_groups = deepcopy(original_groups)
                changed = self.manifest_groups[0] if changed_field == "selection_type" else self.manifest_groups[0].items[0]
                setattr(changed, changed_field, value)
                with (
                    patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                    self.assertRaisesRegex(PlatformExportError, "build changed.*Try exporting again"),
                ):
                    PlatformPackExport.render_mrpack(
                        build(), originals, "solderpyloader:loader-version", REPOSITORY,
                        "./mods/", APPLICATION, source_mode="solder", optional_groups=original_groups,
                    )

    def test_native_sync_mapping_does_not_bypass_advanced_optional_choices(self):
        from tests.test_bootstrap_manifest import group

        selected = replace(manually_synced_package(), optional_state=2)
        self.manifest_packages = [manifest_package(selected, selected.membership_id)]
        self.manifest_groups = [group(7, selected.membership_id)]
        for platform in ("modrinth", "curseforge"):
            with (
                self.subTest(platform=platform),
                patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                patch("models.platform_export.ModrinthProvider.get_versions", return_value={"tx-version": override_version()}),
                patch("models.platform_export.CurseForgeDownloaderAPI.list_files", return_value=(curseforge_file(1491728, 7100000),)),
            ):
                render = PlatformPackExport.render_mrpack if platform == "modrinth" else PlatformPackExport.render_curseforge
                options = {} if platform == "modrinth" else {"curseforge_api_key": "test-key"}
                downloader = "solderpyloader:loader-version" if platform == "modrinth" else "solderpyloader:7000000"
                archive = render(
                    build(), [selected], downloader, REPOSITORY, "./mods/", APPLICATION,
                    source_mode="hybrid", optional_groups=self.manifest_groups,
                    export_overrides=[export_override()], **options,
                )
                with archive, zipfile.ZipFile(archive) as result:
                    config = json.loads(result.read("overrides/config/solderpy-loader.json"))
                    snapshot = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
                    native = json.loads(result.read("modrinth.index.json" if platform == "modrinth" else "manifest.json"))
                self.assertFalse(config.get("launcherOwnedMemberships"))
                self.assertEqual(snapshot["packages"][0]["install_owner"], "loader")
                self.assertEqual(snapshot["groups"][0]["choices"][0]["membership_id"], selected.membership_id)
                if platform == "modrinth":
                    self.assertNotIn("mods/txloader.jar", [item["path"] for item in native["files"]])
                else:
                    self.assertNotIn(706505, [item["projectID"] for item in native["files"]])

    def test_local_server_and_prism_manifests_match_the_export_target(self):
        packages = [
            modrinth_package(), package(),
            package("server-config", mod_id=13, modtype="CONFIG", side="SERVER", jarmd5=None),
            package("crucible", mod_id=14, modtype="LAUNCHER", side="SERVER"),
        ]
        self.manifest_packages = [manifest_package(item, item.membership_id) for item in packages]

        def write_downloader(target, _file, destination, **_kwargs):
            target.writestr(destination, b"bootstrap jar")

        for platform in ("server", "prism"):
            with (
                self.subTest(platform=platform),
                patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
                patch.object(PlatformPackExport, "_write_native_file", side_effect=write_downloader),
                patch.object(PlatformPackExport, "_write_server_launcher", side_effect=lambda archive, *_args: archive.writestr("server.jar", b"server")),
            ):
                if platform == "server":
                    archive = PlatformPackExport.render_server(
                        build(), packages,
                        "solderpyloader:loader-version", REPOSITORY, "./mods/", None,
                        delivery="bundled", source_mode="solder",
                    )
                    prefix = ""
                    expected_target = "server"
                    expected_members = {45, 46, 47}
                else:
                    archive = PlatformPackExport.render_prism(
                        build(), packages, REPOSITORY, "./mods/",
                        downloader="solderpyloader:loader-version", application_url=None,
                        delivery="bundled", source_mode="solder",
                    )
                    prefix = ".minecraft/"
                    expected_target = "client"
                    expected_members = {44, 45}
                with archive, zipfile.ZipFile(archive) as result:
                    config = json.loads(result.read(prefix + "config/solderpy-loader.json"))
                    manifest = json.loads(result.read(prefix + config["manifestFile"]))
                self.assertNotIn("api", config)
                self.assertEqual(config["target"], expected_target)
                self.assertEqual(manifest["target"], expected_target)
                self.assertEqual(manifest["source"], "solder")
                self.assertEqual({item["membership_id"] for item in manifest["packages"]}, expected_members)

    def test_server_export_bundles_loader_relauncher_and_server_launcher(self):
        for selector in ("recommended", "latest"):
            with self.subTest(selector=selector):
                self._check_hosted_server_export(selector)

    def _check_hosted_server_export(self, selector):
        loader_body = b"verified solderpy loader"
        relauncher_body = b"verified relauncher"
        launcher_body = b"verified crucible server"

        def native(project_id, version_id, filename, body):
            return NativeModrinthFile(
                project_id=project_id,
                version_id=version_id,
                filename=filename,
                download_url=(
                    f"https://cdn.modrinth.com/data/{project_id}/versions/"
                    f"{version_id}/{filename}"
                ),
                sha1=hashlib.sha1(body, usedforsecurity=False).hexdigest(),
                sha512=hashlib.sha512(body).hexdigest(),
                size=len(body),
            )

        selected = SimpleNamespace(
            key="solderpyloader",
            modrinth=native(
                "5LpwENAj",
                "loader-version",
                "solderpy-loader.jar",
                loader_body,
            ),
            modrinth_dependencies=(
                native(
                    "zCFNaupz",
                    "relauncher-version",
                    "relauncher.jar",
                    relauncher_body,
                ),
            ),
        )
        launcher = package(
            "crucible",
            modtype="LAUNCHER",
            side="SERVER",
            version="1.7.10-5.4",
            jarmd5=hashlib.md5(
                launcher_body, usedforsecurity=False
            ).hexdigest(),
        )

        with tempfile.TemporaryDirectory() as repository:
            launcher_path = Path(repository, "crucible")
            launcher_path.mkdir()
            Path(launcher_path, launcher.jar_filename).write_bytes(
                launcher_body
            )
            with patch.object(
                PlatformPackExport,
                "resolve_downloader",
                return_value=selected,
            ):
                archive = PlatformPackExport.render_server(
                    replace(build(), min_java="1.8.0_422"),
                    [package(), launcher],
                    "solderpyloader:loader-version",
                    REPOSITORY,
                    repository,
                    APPLICATION,
                    selector=selector,
                    http=FakeHTTP(
                        [
                            FakeResponse({}, body=loader_body),
                            FakeResponse({}, body=relauncher_body),
                        ]
                    ),
                )

            with archive, zipfile.ZipFile(archive) as result:
                self.assertEqual(
                    set(result.namelist()),
                    {
                        "mods/!solderpy-loader.jar",
                        "mods/!relauncher.jar",
                        "config/solderpy-loader.json",
                        "config/relauncher/config.cfg",
                        launcher.jar_filename,
                    },
                )
                config = json.loads(
                    result.read("config/solderpy-loader.json")
                )
                self.assertEqual(
                    result.read("mods/!solderpy-loader.jar"), loader_body
                )
                self.assertEqual(
                    result.read("mods/!relauncher.jar"), relauncher_body
                )
                self.assertEqual(
                    result.read(launcher.jar_filename), launcher_body
                )

        self.assertEqual(config["target"], "server")
        self.assertEqual(config["build"], selector)
        self.assertEqual(config["api"], APPLICATION + "api/")
        self.assertEqual(config["manifestVerification"], SIGNING_CONFIG)
        self.assertNotIn("manifestFile", config)

    def test_server_export_requires_one_server_side_launcher(self):
        with self.assertRaisesRegex(
            PlatformExportError, "server-side LAUNCHER"
        ):
            PlatformPackExport.render_server(
                build(),
                [package(modtype="LAUNCHER", side="BOTH")],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
            )

    def test_server_export_requires_a_verified_launcher_jar(self):
        with self.assertRaisesRegex(PlatformExportError, "verified raw JAR"):
            PlatformPackExport.render_server(
                build(),
                [
                    package(
                        "crucible",
                        modtype="LAUNCHER",
                        side="SERVER",
                        jarmd5="0",
                    )
                ],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
            )

    def test_mrpack_routes_native_modrinth_and_solder_fallback_separately(self):
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"version123": external_version()},
        ):
            archive = PlatformPackExport.render_mrpack(
                build(),
                [modrinth_package(), package()],
                "filedirector:V3i1l5tv",
                REPOSITORY,
                "./mods/",
                APPLICATION,
            )

        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))
            remote = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.remote.json"
                )
            )

        self.assertEqual(index["dependencies"]["minecraft"], "1.7.10")
        self.assertEqual(index["dependencies"]["forge"], "10.13.4.1614")
        paths = {entry["path"] for entry in index["files"]}
        self.assertIn("mods/native-mod.jar", paths)
        self.assertIn(
            "mods/!mod-director-launchwrapper-1.9.1.jar", paths
        )
        self.assertFalse(any("manual-mod" in path for path in paths))
        native = next(
            entry for entry in index["files"]
            if entry["path"] == "mods/native-mod.jar"
        )
        self.assertEqual(
            native["env"],
            {"client": "optional", "server": "unsupported"},
        )
        self.assertEqual(
            remote["url"],
            "https://solder.example.test/filedirector/example-pack/2.0/"
            "modrinth-fallback.bundle.json?launcher_project=project123",
        )
        self.assertNotIn(REPOSITORY, json.dumps(index))
        self.get_downloader_version.assert_called_with(
            "4dRu1OUz", "V3i1l5tv", "1.7.10", "FORGE"
        )

    def test_mrpack_missing_native_release_stays_in_filedirector_fallback(self):
        for optional_state in (0, 1):
            selected = replace(
                modrinth_package(),
                optional=optional_state == 1,
                optional_state=optional_state,
                membership_id=44,
            )
            with (
                self.subTest(optional_state=optional_state),
                patch.object(ModrinthProvider, "_request_json", return_value=[]),
            ):
                arguments = (
                    build(), [selected], "filedirector:V3i1l5tv",
                    REPOSITORY, "./mods/", APPLICATION,
                )
                hosted = PlatformPackExport.render_mrpack(
                    *arguments, source_mode="hybrid", delivery="hosted"
                )
                with hosted, zipfile.ZipFile(hosted) as result:
                    remote = json.loads(result.read("overrides/config/mod-director/solder.remote.json"))
                self.assertTrue(remote["url"].endswith("modrinth-fallback.bundle.json?launcher_project="))

                archive = PlatformPackExport.render_mrpack(
                    *arguments, source_mode="hybrid", delivery="bundled"
                )
                with archive, zipfile.ZipFile(archive) as result:
                    index = json.loads(result.read("modrinth.index.json"))
                    bundle = json.loads(result.read(
                        "overrides/config/mod-director/solder.bundle.json"
                    ))
                self.assertNotIn(
                    "mods/native-mod.jar",
                    [entry["path"] for entry in index["files"]],
                )
                self.assertEqual(
                    [entry["url"] for entry in bundle["url"]],
                    [REPOSITORY + "native-mod/native-mod-1.0.jar"],
                )

    def test_missing_modrinth_versions_are_allowed_only_for_download_fallback(self):
        project_versions = [("project123", "version123")]
        with patch.object(ModrinthProvider, "_request_json", return_value=[]):
            with self.assertRaisesRegex(IntegrationError, "no longer available"):
                ModrinthProvider().get_versions(project_versions, "1.7.10", "FORGE")
        with patch.object(ModrinthProvider, "_request_json", return_value={}):
            with self.assertRaisesRegex(PlatformExportError, "could not be verified"):
                PlatformPackExport.native_modrinth_files(build(), [modrinth_package()])

    def test_partial_batch_keeps_available_native_files_and_checks_project_identity(self):
        available = modrinth_package()
        missing = replace(available, integration_project_id="other", integration_version_id="absent")
        response = {
            "id": "version123", "project_id": "project123",
            "game_versions": ["1.7.10"], "loaders": ["forge"],
            "files": [{"filename": "native.jar", "url": "https://cdn.modrinth.com/data/native.jar",
                       "hashes": {"sha1": SHA1, "sha512": SHA512}, "size": 10}],
        }
        with patch.object(ModrinthProvider, "_request_json", return_value=[response]):
            files = PlatformPackExport.native_modrinth_files(build(), [available, missing])
            self.assertEqual(list(files), ["version123"])
            response["project_id"] = "unrelated"
            with self.assertRaisesRegex(PlatformExportError, "could not be verified"):
                PlatformPackExport.native_modrinth_files(build(), [available, missing])

    def test_mrpack_hosted_filedirector_keeps_advanced_choices(self):
        for optional_state in (0, 1, 2):
            selected = replace(
                modrinth_package(),
                optional_state=optional_state,
                membership_id=44,
            )
            group = SimpleNamespace(
                items=(SimpleNamespace(build_modversion_id=44),)
            )
            with self.subTest(optional_state=optional_state):
                archive = PlatformPackExport.render_mrpack(
                    build(), [selected], "filedirector:V3i1l5tv",
                    REPOSITORY, "./mods/", APPLICATION,
                    source_mode="hybrid", delivery="hosted",
                    optional_groups=(group,),
                )
                with archive, zipfile.ZipFile(archive) as result:
                    remote = json.loads(result.read(
                        "overrides/config/mod-director/solder.remote.json"
                    ))
                self.assertEqual(
                    remote["url"],
                    APPLICATION + "filedirector/example-pack/2.0/"
                    "modrinth-fallback.bundle.json?launcher_project=",
                )

    def test_mrpack_defaults_to_bundled_solderpy_loader_manifest(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        with patch(
            "models.platform_export.ModrinthProvider.list_versions",
            return_value=[
                downloader_version("zCFNaupz", "relauncher-version")
            ],
        ):
            archive = PlatformPackExport.render_mrpack(
                replace(build(), min_java="1.8.0_422"),
                [package()],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="solder",
                selector="recommended",
            )

        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))
            config = json.loads(
                result.read("overrides/config/solderpy-loader.json")
            )
            relauncher = result.read(
                "overrides/config/relauncher/config.cfg"
            ).decode("utf-8")
            bootstrap = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))

        self.assertEqual(
            [entry["path"] for entry in index["files"]],
            [
                "mods/solderpy-loader-0.1.0.jar",
                "mods/relauncher-universal-1.1.1.jar",
            ],
        )
        self.assertEqual(
            config,
            {
                "enabled": True,
                "manifestFile": "config/solderpy-loader/{target}.json",
                "modpack": "example-pack",
                "build": "2.0",
                "target": "auto",
                "source": "solder",
                "platform": "modrinth",
            },
        )
        self.assertIn("java.versions = 8\n", relauncher)
        self.assertEqual(bootstrap["schema"], "solder.py/bootstrap")
        self.assertEqual(bootstrap["build"]["version"], "2.0")
        self.assertEqual(bootstrap["build"]["java"], "1.8.0_422")
        self.assertEqual(bootstrap["target"], "client")
        self.assertEqual(bootstrap["source"], "solder")
        self.get_signing_config.assert_not_called()

    def test_solderpy_loader_supports_hybrid_source(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        with patch(
            "models.platform_export.ModrinthProvider.list_versions",
            return_value=[
                downloader_version("zCFNaupz", "relauncher-version")
            ],
        ):
            archive = PlatformPackExport.render_mrpack(
                build(),
                [package()],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="hybrid",
            )

        with archive, zipfile.ZipFile(archive) as result:
            config = json.loads(
                result.read("overrides/config/solderpy-loader.json")
            )
        self.assertEqual(config["source"], "hybrid")
        self.assertEqual(config["platform"], "modrinth")
        self.assertFalse(config.get("launcherOwnedMemberships"))

    def test_solderpy_loader_config_records_only_files_native_export_owns(self):
        selected = replace(modrinth_package(), membership_id=44)
        with (
            patch(
                "models.platform_export.ModrinthProvider.list_versions",
                return_value=[
                    downloader_version("zCFNaupz", "relauncher-version")
                ],
            ),
            patch(
                "models.platform_export.ModrinthProvider.get_versions",
                return_value={"version123": external_version()},
            ),
        ):
            archive = PlatformPackExport.render_mrpack(
                build(),
                [selected, package()],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="hybrid",
            )

        with archive, zipfile.ZipFile(archive) as result:
            config = json.loads(
                result.read("overrides/config/solderpy-loader.json")
            )
            bootstrap = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))

        self.assertNotIn("launcherOwnedMemberships", config)
        entries = {entry["membership_id"]: entry for entry in bootstrap["packages"]}
        self.assertEqual(entries[44]["install_owner"], "launcher")
        self.assertFalse(entries[44]["bootstrap_managed"])
        self.assertEqual(entries[45]["install_owner"], "loader")

    def test_solderpy_loader_owns_native_mapping_when_export_falls_back(self):
        selected = replace(modrinth_package(), membership_id=44)
        self.manifest_packages = [manifest_package(selected, 44)]
        with (
            patch(
                "models.platform_export.ModrinthProvider.list_versions",
                return_value=[
                    downloader_version("zCFNaupz", "relauncher-version")
                ],
            ),
            patch(
                "models.platform_export.ModrinthProvider.get_versions",
                return_value={},
            ),
        ):
            archive = PlatformPackExport.render_mrpack(
                build(),
                [selected],
                "solderpyloader:loader-version",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="hybrid",
            )

        with archive, zipfile.ZipFile(archive) as result:
            config = json.loads(
                result.read("overrides/config/solderpy-loader.json")
            )

        self.assertFalse(config.get("launcherOwnedMemberships"))

    def test_mrpack_uses_separate_client_and_server_native_ownership(self):
        selected = replace(modrinth_package(), membership_id=44, side="SERVER")
        self.manifest_packages[0].side = "SERVER"
        with (
            patch("models.platform_export.ModrinthProvider.list_versions", return_value=[downloader_version("zCFNaupz", "relauncher-version")]),
            patch("models.platform_export.ModrinthProvider.get_versions", return_value={"version123": external_version()}),
        ):
            archive = PlatformPackExport.render_mrpack(
                build(), [selected, package()], "solderpyloader:loader-version",
                REPOSITORY, "./mods/", APPLICATION, source_mode="hybrid",
            )
        with archive, zipfile.ZipFile(archive) as result:
            config = json.loads(result.read("overrides/config/solderpy-loader.json"))
            manifest = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "client")))
            server = json.loads(result.read("overrides/" + config["manifestFile"].replace("{target}", "server")))
            index = json.loads(result.read("modrinth.index.json"))
        self.assertIn("mods/native-mod.jar", [item["path"] for item in index["files"]])
        self.assertFalse(config.get("launcherOwnedMemberships"))
        self.assertEqual({item["membership_id"] for item in manifest["packages"]}, {45})
        self.assertEqual(server["target"], "server")
        self.assertEqual({item["membership_id"]: item["install_owner"] for item in server["packages"]},
                         {44: "launcher", 45: "loader"})

    def test_modrinth_loader_file_selection_respects_manifest_delivery(self):
        universal = "solderpy-loader-1.jar"
        file_only = "solderpy-loader-1-file-only.jar"

        def version(files):
            return ModrinthProvider._version({
                "id": "loader-version", "project_id": "5LpwENAj", "version_number": "1",
                "files": [
                    {"filename": name, "url": "https://cdn.modrinth.com/" + name,
                     "hashes": {"sha1": SHA1, "sha512": SHA512}, "size": 100, "primary": i == 0}
                    for i, name in enumerate(files)
                ],
            })

        self.get_downloader_version.side_effect = None
        with patch.object(PlatformPackExport, "_modrinth_downloader_dependencies", return_value=()):
            for primary, alternate in ((universal, file_only), (file_only, universal)):
                self.get_downloader_version.return_value = version((primary, alternate))
                for local, expected in ((False, universal), (True, file_only)):
                    with self.subTest(primary=primary, local=local):
                        selected = PlatformPackExport.resolve_downloader(
                            "solderpyloader:loader-version", build(), "modrinth", local_manifest=local,
                        )
                        self.assertEqual(selected.modrinth.filename, expected)
            self.get_downloader_version.return_value = version((file_only,))
            with self.assertRaisesRegex(PlatformExportError, "only supports included manifests"):
                PlatformPackExport.resolve_downloader("solderpyloader:loader-version", build(), "modrinth")

    def test_curseforge_manifest_contains_only_the_downloader(self):
        archive = PlatformPackExport.render_curseforge(
            build(),
            [modrinth_package(), package()],
            "filedirector:6436962",
            REPOSITORY,
            "./mods/",
            APPLICATION,
            curseforge_api_key="test-key",
            source_mode="solder",
        )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))
            remote = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.remote.json"
                )
            )

        self.assertEqual(
            manifest["files"],
            [{"projectID": 650242, "fileID": 6436962, "required": True}],
        )
        self.assertEqual(
            manifest["minecraft"]["modLoaders"],
            [{"id": "forge-10.13.4.1614", "primary": True}],
        )
        self.assertEqual(
            remote["url"],
            "https://solder.example.test/filedirector/example-pack/2.0/"
            "mods.bundle.json",
        )

    def test_curseforge_solderpy_loader_includes_relauncher(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        with patch(
            "models.platform_export.CurseForgeDownloaderAPI.list_files",
            return_value=(curseforge_file(1491728, 7100000),),
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [package()],
                "solderpyloader:7000000",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
                source_mode="solder",
                selector="latest",
            )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))
            config = json.loads(
                result.read("overrides/config/solderpy-loader.json")
            )

        self.assertEqual(
            manifest["files"],
            [
                {"projectID": 1702825, "fileID": 7000000, "required": True},
                {"projectID": 1491728, "fileID": 7100000, "required": True},
            ],
        )
        self.assertEqual(config["build"], "2.0")
        self.assertEqual(config["target"], "client")
        self.assertEqual(config["manifestFile"], "config/solderpy-loader/manifest.json")
        self.assertNotIn("api", config)
        self.assertNotIn("manifestVerification", config)

    def test_curseforge_can_bundle_verified_modrinth_loader_and_use_manual_relauncher_id(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        content = b"modrinth file-only distribution"
        version = replace(
            downloader_version("5LpwENAj", "loader-version"),
            filename="solderpy-loader-1.0-file-only.jar", size=len(content),
            hashes={"sha1": hashlib.sha1(content, usedforsecurity=False).hexdigest(),
                    "sha512": hashlib.sha512(content).hexdigest()},
        )
        self.get_downloader_version.side_effect = None
        self.get_downloader_version.return_value = version
        with patch.object(
            PlatformPackExport, "_manual_curseforge_files", return_value=(curseforge_file(1491728, 7100000),)
        ) as manual:
            archive = PlatformPackExport.render_curseforge(
                build(), [package()], "solderpyloader:modrinth:loader-version", REPOSITORY,
                "./mods/", APPLICATION, http=FakeHTTP([FakeResponse(None, body=content)]), source_mode="solder",
            )
        manual.assert_called_once_with("zCFNaupz", 1491728, build())
        self.get_curseforge_file.assert_not_called()
        with archive, zipfile.ZipFile(archive) as exported:
            self.assertEqual(exported.read("overrides/mods/!solderpy-loader.jar"), content)
            self.assertEqual(json.loads(exported.read("manifest.json"))["files"], [
                {"projectID": 1491728, "fileID": 7100000, "required": True}
            ])
            self.assertIn("overrides/config/solderpy-loader/manifest.json", exported.namelist())

    def test_mrpack_always_installs_enabled_override_natively(self):
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"tx-version": override_version()},
        ) as versions:
            archive = PlatformPackExport.render_mrpack(
                build(),
                [overridden_package()],
                "none",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="solder",
                export_overrides=[export_override()],
            )

        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))

        self.assertEqual(
            [entry["path"] for entry in index["files"]],
            ["mods/txloader.jar"],
        )
        self.assertEqual(
            index["files"][0]["env"],
            {"client": "required", "server": "unsupported"},
        )
        versions.assert_called_once_with(
            [("eh8us8FY", "tx-version")], "1.7.10", "FORGE"
        )

    def test_hosted_filedirector_keeps_native_sync_files_out_of_followed_builds(self):
        from urllib.parse import parse_qs, urlsplit
        from flask import Flask
        import distribution_api as routes
        from tests.test_distribution import build as public_build

        app = Flask(__name__)
        app.register_blueprint(routes.distribution_api)
        for renderer, downloader, source in (
            (PlatformPackExport.render_curseforge, "filedirector:6436962", "solder"),
            (PlatformPackExport.render_curseforge, "filedirector:6436962", "hybrid"),
            (PlatformPackExport.render_mrpack, "filedirector:V3i1l5tv", "solder"),
        ):
            native = replace(manually_synced_package(), membership_id=44)
            manual = package(membership_id=45)
            options = {"curseforge_api_key": "test-key"} if renderer == PlatformPackExport.render_curseforge else {}
            with (
                self.subTest(format=renderer.__name__, source=source),
                patch("models.platform_export.ModrinthProvider.get_versions", return_value={"tx-version": override_version()}),
            ):
                archive = renderer(
                    build(), [native, manual], downloader, REPOSITORY, "./mods/", APPLICATION,
                    delivery="hosted", selector="latest", source_mode=source,
                    export_overrides=[export_override()], **options,
                )
                with archive, zipfile.ZipFile(archive) as result:
                    remote = json.loads(result.read("overrides/config/mod-director/solder.remote.json"))
                query = parse_qs(urlsplit(remote["url"]).query)
                self.assertEqual(query["launcher_project"], ["eh8us8FY"])
                # A new build has new membership IDs but the same native project.
                with (
                    patch.object(routes.DistributionSettings, "is_enabled", return_value=True),
                    patch.object(routes.DistributionExport, "load_build", return_value=public_build("latest")),
                    patch.object(routes.DistributionExport, "load_packages", return_value=[replace(native, membership_id=901), replace(manual, membership_id=902)]),
                    patch.object(routes.AdvancedOptional, "get_active_groups_for_packages", return_value=[]),
                ):
                    response = app.test_client().get(remote["url"])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [entry["fileName"] for entry in response.get_json()["url"]],
                    ["manual-mod-1.0.jar"],
                )

    def test_curseforge_always_installs_enabled_override_natively(self):
        tx_file = CurseForgeFile(
            project_id=706505,
            file_id=7000001,
            display_name="TX Loader 1.0",
            filename="txloader.jar",
            game_versions=("1.7.10", "Forge"),
            published="2025-01-01T00:00:00Z",
        )
        with (
            patch(
                "models.platform_export.ModrinthProvider.get_versions",
                return_value={"tx-version": override_version()},
            ),
            patch(
                "models.platform_export.CurseForgeDownloaderAPI.list_files",
                return_value=(tx_file,),
            ) as files,
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [overridden_package()],
                "filedirector:6436962",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
                source_mode="solder",
                delivery="bundled",
                export_overrides=[export_override()],
            )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))
            bundle = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.bundle.json"
                )
            )

        self.assertEqual(
            manifest["files"],
            [
                {"projectID": 650242, "fileID": 6436962, "required": True},
                {"projectID": 706505, "fileID": 7000001, "required": True},
            ],
        )
        self.assertEqual(bundle["url"], [])
        files.assert_called_once_with(706505, "1.7.10", "FORGE")

    def test_manual_curseforge_file_id_skips_provider_lookups(self):
        with (
            patch(
                "models.platform_export.ModrinthProvider.get_versions"
            ) as modrinth_versions,
            patch(
                "models.platform_export.CurseForgeDownloaderAPI"
            ) as curseforge_api,
        ):
            versions = PlatformPackExport._override_modrinth_versions(
                build(),
                [export_override()],
                [manually_synced_package()],
                allow_manual_curseforge=True,
            )
            files = PlatformPackExport._curseforge_override_files(
                build(), versions
            )

        modrinth_versions.assert_not_called()
        curseforge_api.assert_not_called()
        self.assertEqual(files[0][0], export_override())
        self.assertEqual(files[0][1].project_id, 706505)
        self.assertEqual(files[0][1].file_id, 7000001)

    def test_standalone_sync_can_use_an_imported_manual_version(self):
        rows = [
            {
                "version": "1.0",
                "mcversion": "1.7.10",
                "minecraft_versions": None,
                "modloader": "FORGE",
                "provider_version_id": "7000001",
            }
        ]
        with (
            patch(
                "models.platform_export.ModversionProviderId."
                "get_modrinth_project_versions",
                return_value=rows,
            ),
            patch(
                "models.platform_export.ModrinthProvider.list_versions"
            ) as modrinth_versions,
        ):
            versions = PlatformPackExport._override_modrinth_versions(
                build(),
                [export_override()],
                [],
                allow_manual_curseforge=True,
            )

        modrinth_versions.assert_not_called()
        self.assertEqual(versions[0].curseforge_file_id, 7000001)

    def test_curseforge_export_uses_only_manual_ids_without_api_key(self):
        selected = manually_synced_package()
        self.manifest_packages = [manifest_package(selected, selected.membership_id)]
        def manual_versions(project_id, _provider, _provider_project_id):
            file_ids = {
                "5LpwENAj": ("0.1.0", "7000000"),
                "zCFNaupz": ("1.1.1", "7100000"),
            }
            version, file_id = file_ids[project_id]
            return [
                {
                    "version": version,
                    "mcversion": "1.7.10",
                    "minecraft_versions": None,
                    "modloader": "FORGE",
                    "provider_version_id": file_id,
                }
            ]

        with (
            patch(
                "models.platform_export.ModversionProviderId."
                "get_modrinth_project_versions",
                side_effect=manual_versions,
            ),
            patch(
                "models.platform_export.CurseForgeDownloaderAPI"
            ) as curseforge_api,
            patch(
                "models.platform_export.ModrinthProvider.get_versions"
            ) as modrinth_versions,
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [manually_synced_package()],
                "solderpyloader:7000000",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                source_mode="solder",
                export_overrides=[export_override()],
            )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))

        curseforge_api.assert_not_called()
        modrinth_versions.assert_not_called()
        self.assertEqual(
            manifest["files"],
            [
                {"projectID": 1702825, "fileID": 7000000, "required": True},
                {"projectID": 1491728, "fileID": 7100000, "required": True},
                {"projectID": 706505, "fileID": 7000001, "required": True},
            ],
        )

    def test_curseforge_hybrid_bundle_uses_modrinth_and_solder_urls(self):
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"version123": external_version()},
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [modrinth_package(), package()],
                "filedirector:6436962",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
                source_mode="hybrid",
                delivery="bundled",
            )

        with archive, zipfile.ZipFile(archive) as result:
            bundle = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.bundle.json"
                )
            )

        urls = [entry["url"] for entry in bundle["url"]]
        self.assertIn(external_version().download_url, urls)
        self.assertTrue(any(url.startswith(REPOSITORY) for url in urls))

    def test_common_package_plan_filters_downloaders_and_native_files(self):
        packages = [
            modrinth_package(),
            package(),
            package("legacy-mcil", modtype="MCIL"),
            package("legacy-launcher", modtype="LAUNCHER"),
        ]
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"version123": external_version()},
        ):
            mrpack = PlatformPackExport._package_plan(
                build(),
                packages,
                "hybrid",
                launcher_handles_modrinth=True,
            )
            curseforge = PlatformPackExport._package_plan(
                build(),
                packages,
                "hybrid",
            )

        self.assertEqual(
            [item.name for item in mrpack.packages],
            ["native-mod", "manual-mod"],
        )
        self.assertEqual(
            [item.name for item in mrpack.downloader_packages],
            ["manual-mod"],
        )
        self.assertEqual(
            [entry["path"] for entry in mrpack.native_entries],
            ["mods/native-mod.jar"],
        )
        self.assertEqual(set(mrpack.native_files), {"version123"})
        self.assertEqual(
            [item.name for item in curseforge.downloader_packages],
            ["native-mod", "manual-mod"],
        )

    def test_basic_excluded_modrinth_choice_stays_with_downloader(self):
        selected = replace(
            modrinth_package(), optional_state=2, membership_id=44
        )
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"version123": external_version()},
        ):
            plan = PlatformPackExport._package_plan(
                build(),
                [selected],
                "hybrid",
                launcher_handles_modrinth=True,
            )

        self.assertEqual(plan.native_entries, ())
        self.assertEqual(plan.downloader_packages, (selected,))
        self.assertEqual(set(plan.native_files), {"version123"})

    def test_advanced_group_choice_stays_with_downloader_in_hybrid_pack(self):
        selected = replace(
            modrinth_package(), optional_state=2, membership_id=44
        )
        group = SimpleNamespace(
            items=(SimpleNamespace(build_modversion_id=44),)
        )

        with patch.object(
            PlatformPackExport, "native_modrinth_files"
        ) as native_files:
            plan = PlatformPackExport._package_plan(
                build(),
                [selected],
                "hybrid",
                launcher_handles_modrinth=True,
                optional_groups=(group,),
            )

        native_files.assert_not_called()
        self.assertEqual(plan.native_entries, ())
        self.assertEqual(plan.native_files, {})
        self.assertEqual(plan.downloader_packages, (selected,))

    def test_packwiz_omits_basic_excluded_choices(self):
        with patch.object(
            PlatformPackExport, "native_modrinth_files"
        ) as native_files:
            archive = PlatformPackExport.render_packwiz(
                build(),
                [
                    replace(
                        modrinth_package(),
                        optional_state=2,
                        membership_id=44,
                    )
                ],
                REPOSITORY,
                source_mode="hybrid",
            )
        with archive, zipfile.ZipFile(archive) as result:
            self.assertEqual(
                sorted(result.namelist()), ["index.toml", "pack.toml"]
            )
        native_files.assert_not_called()

    def test_solder_only_override_checkbox_controls_native_override(self):
        disabled_for_solder = SimpleNamespace(override_solder_only=False)
        enabled_for_solder = SimpleNamespace(override_solder_only=True)

        self.assertEqual(
            PlatformPackExport._active_export_overrides(
                [disabled_for_solder, enabled_for_solder], "solder"
            ),
            (enabled_for_solder,),
        )
        self.assertEqual(
            PlatformPackExport._active_export_overrides(
                [disabled_for_solder], "hybrid"
            ),
            (disabled_for_solder,),
        )

    def test_forced_version_uses_local_file_even_with_global_sync_enabled(self):
        selected = package(tracking_modrinth_project_id="unverified")
        blocked = SimpleNamespace(modrinth_project_id="unverified")
        other = SimpleNamespace(modrinth_project_id="another")
        for mode in ("hybrid", "solder"):
            with self.subTest(mode=mode):
                active = PlatformPackExport._active_export_overrides(
                    [blocked, other], mode, [selected]
                )
                self.assertEqual(active, (other,))
                plan = PlatformPackExport._package_plan(
                    build(), [selected], mode, launcher_handles_modrinth=True
                )
                self.assertEqual(plan.downloader_packages, (selected,))
                self.assertEqual(plan.native_entries, ())

    def test_unlinked_release_keeps_local_delivery_with_sync_enabled(self):
        selected = replace(manually_synced_package(), integration_version_id=None)
        for mode in ("hybrid", "solder"):
            for render, downloader, kwargs in (
                (PlatformPackExport.render_mrpack, "filedirector:V3i1l5tv", {}),
                (PlatformPackExport.render_curseforge, "filedirector:6436962", {"curseforge_api_key": "test"}),
            ):
                with self.subTest(mode=mode, export=render.__name__), patch.object(
                    ModrinthProvider, "get_versions", side_effect=AssertionError("Unlinked lookup"),
                ):
                    archive = render(
                        build(), [selected], downloader, REPOSITORY, "./mods/", APPLICATION,
                        delivery="bundled", source_mode=mode, export_overrides=[export_override()], **kwargs,
                    )
                    with archive, zipfile.ZipFile(archive) as result:
                        bundle = json.loads(result.read("overrides/config/mod-director/solder.bundle.json"))
                        self.assertEqual([row["url"] for row in bundle["url"]],
                                         [REPOSITORY + "native-mod/native-mod-1.0.jar"])
                        if "manifest.json" in result.namelist():
                            files = json.loads(result.read("manifest.json"))["files"]
                            self.assertNotIn(706505, [row["projectID"] for row in files])

    def test_mrpack_compares_downloader_and_native_destinations_case_insensitively(self):
        for filename in ("NATIVE-mod.jar", "!MOD-director-launchwrapper-1.9.1.jar"):
            with self.subTest(filename=filename), patch.object(
                ModrinthProvider, "get_versions", return_value={"version123": external_version()},
            ), self.assertRaisesRegex(PlatformExportError, "installed JAR filename"):
                PlatformPackExport.render_mrpack(
                    build(), [modrinth_package(), package(installed_jar_filename=filename)],
                    "filedirector:V3i1l5tv", REPOSITORY, "./mods/", APPLICATION,
                )

    def test_curseforge_downloader_filename_is_reserved_when_known(self):
        with self.assertRaisesRegex(PlatformExportError, "installed JAR filename"):
            PlatformPackExport.render_curseforge(
                build(), [package(installed_jar_filename="DOWNLOADER-6436962.jar")],
                "filedirector:6436962", REPOSITORY, "./mods/", APPLICATION,
                curseforge_api_key="test",
            )

    def test_hosted_loader_config_rejects_a_reserved_filename(self):
        with self.assertRaisesRegex(PlatformExportError, "installed JAR filename"):
            PlatformPackExport.render_solderpy_loader(
                build(), APPLICATION, packages=[package(installed_jar_filename="!RELAUNCHER.jar")],
            )

    def test_mrpack_solder_only_routes_every_mod_through_bundled_config(self):
        archive = PlatformPackExport.render_mrpack(
            build(),
            [modrinth_package(), package()],
            "filedirector:V3i1l5tv",
            REPOSITORY,
            "./mods/",
            APPLICATION,
            source_mode="solder",
            delivery="bundled",
        )

        with archive, zipfile.ZipFile(archive) as result:
            index = json.loads(result.read("modrinth.index.json"))
            bundle = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.bundle.json"
                )
            )

        self.assertEqual(
            [entry["path"] for entry in index["files"]],
            ["mods/!mod-director-launchwrapper-1.9.1.jar"],
        )
        urls = [entry["url"] for entry in bundle["url"]]
        self.assertEqual(len(urls), 2)
        self.assertTrue(all(url.startswith(REPOSITORY) for url in urls))

    def test_hybrid_hosted_filedirector_can_follow_latest(self):
        with patch(
            "models.platform_export.ModrinthProvider.get_versions",
            return_value={"version123": external_version()},
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [modrinth_package()],
                "filedirector:6436962",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
                source_mode="hybrid",
                delivery="hosted",
                selector="latest",
            )

        with archive, zipfile.ZipFile(archive) as result:
            remote = json.loads(
                result.read(
                    "overrides/config/mod-director/solder.remote.json"
                )
            )
        self.assertEqual(
            remote["url"],
            "https://solder.example.test/filedirector/example-pack/latest/"
            "mods.bundle.json?source=hybrid",
        )

    def test_mcil_is_bootstrapped_without_becoming_a_solder_package(self):
        nested = io.BytesIO(b"mcinstance archive")
        with patch(
            "models.platform_export.MCInstanceExport.render",
            return_value=nested,
        ) as render:
            archive = PlatformPackExport.render_curseforge(
                build(),
                [package(), package("old-loader", modtype="LAUNCHER")],
                "mcil:4920730",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
            )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))
            embedded = result.read(
                "overrides/config/mcinstanceloader/pack.mcinstance"
            )

        self.assertEqual(embedded, b"mcinstance archive")
        self.assertEqual(
            manifest["files"],
            [{"projectID": 576287, "fileID": 4920730, "required": True}],
        )
        rendered_packages = render.call_args.args[1]
        self.assertEqual([item.name for item in rendered_packages], ["manual-mod"])
        self.assertFalse(render.call_args.kwargs["include_modloader"])

    def test_mcil_always_bundles_config_with_shared_delivery_setting(self):
        archive = PlatformPackExport.render_curseforge(
            build(),
            [package()],
            "mcil:4920730",
            REPOSITORY,
            "./mods/",
            APPLICATION,
            curseforge_api_key="test-key",
            delivery="hosted",
        )

        with archive, zipfile.ZipFile(archive) as result:
            self.assertIn(
                "overrides/config/mcinstanceloader/pack.mcinstance",
                result.namelist(),
            )

    def test_config_delivery_uses_downloader_capabilities(self):
        mcil = PlatformPackExport.resolve_downloader(
            "mcil:4920730", build(), "curseforge", curseforge_api_key="test-key"
        )
        filedirector = PlatformPackExport.resolve_downloader(
            "filedirector:6436962",
            build(),
            "curseforge",
            curseforge_api_key="test-key",
        )

        self.assertEqual(PlatformPackExport.config_delivery(mcil, None), "bundled")
        self.assertEqual(
            PlatformPackExport.config_delivery(filedirector, None), "hosted"
        )
        self.assertEqual(
            PlatformPackExport.config_delivery(mcil, "hosted"), "bundled"
        )

    def test_standalone_config_archives_contain_expected_files(self):
        packwiz = PlatformPackExport.render_packwiz(
            build(), [package()], REPOSITORY
        )
        filedirector = PlatformPackExport.render_filedirector(
            build(), [package()], REPOSITORY
        )

        with packwiz, zipfile.ZipFile(packwiz) as result:
            self.assertEqual(
                set(result.namelist()),
                {"pack.toml", "index.toml", "mods/manual-mod.pw.toml"},
            )
        with filedirector, zipfile.ZipFile(filedirector) as result:
            self.assertEqual(
                result.namelist(),
                ["config/mod-director/solder.bundle.json"],
            )

    def test_prism_export_is_a_self_contained_instance_using_optional_defaults(self):
        packages = [
            package("required", membership_id=1),
            package(
                "selected-choice",
                membership_id=2,
                optional_state=2,
            ),
            package("unselected-choice", membership_id=3),
            package("basic-optional", optional=True, optional_state=1),
            package("server-only", side="SERVER"),
            package("legacy-loader", modtype="LAUNCHER"),
        ]
        group = SimpleNamespace(
            items=(
                SimpleNamespace(
                    build_modversion_id=2, selected_by_default=True
                ),
                SimpleNamespace(
                    build_modversion_id=3, selected_by_default=False
                ),
            )
        )

        with tempfile.TemporaryDirectory() as repository:
            rendered = []
            for item in packages:
                folder = Path(repository, item.name)
                folder.mkdir()
                path = folder / item.zip_filename
                with zipfile.ZipFile(path, "w") as package_zip:
                    package_zip.writestr(
                        f"config/{item.name}.cfg", item.name.encode("utf-8")
                    )
                digest = hashlib.md5(
                    path.read_bytes(), usedforsecurity=False
                ).hexdigest()
                rendered.append(replace(item, md5=digest))

            archive = PlatformPackExport.render_prism(
                build(),
                rendered,
                REPOSITORY,
                repository,
                optional_groups=(group,),
            )

            with archive, zipfile.ZipFile(archive) as result:
                manifest = json.loads(result.read("mmc-pack.json"))
                config = result.read("instance.cfg").decode("utf-8")
                names = set(result.namelist())

        self.assertEqual(
            manifest,
            {
                "formatVersion": 1,
                "components": [
                    {
                        "uid": "net.minecraft",
                        "version": "1.7.10",
                        "important": True,
                    },
                    {
                        "uid": "net.minecraftforge",
                        "version": "10.13.4.1614",
                    },
                ],
            },
        )
        self.assertIn("InstanceType=OneSix", config)
        self.assertIn("name=Example Pack", config)
        self.assertIn(".minecraft/config/required.cfg", names)
        self.assertIn(".minecraft/config/selected-choice.cfg", names)
        self.assertNotIn(".minecraft/config/unselected-choice.cfg", names)
        self.assertNotIn(".minecraft/config/basic-optional.cfg", names)
        self.assertNotIn(".minecraft/config/server-only.cfg", names)
        self.assertNotIn(".minecraft/config/legacy-loader.cfg", names)

    def test_prism_component_ids_match_each_supported_loader(self):
        cases = (
            (
                "FORGE",
                "1.7.10-10.13.4.1614",
                "net.minecraftforge",
                "10.13.4.1614",
            ),
            (
                "NEOFORGE",
                "1.21.1-21.1.1",
                "net.neoforged",
                "21.1.1",
            ),
            (
                "FABRIC",
                "1.21.1-0.16.10",
                "net.fabricmc.fabric-loader",
                "0.16.10",
            ),
            (
                "QUILT",
                "1.21.1-0.27.1",
                "org.quiltmc.quilt-loader",
                "0.27.1",
            ),
            (
                "LITELOADER",
                "1.7.10_04",
                "com.mumfrey.liteloader",
                "1.7.10_04",
            ),
        )
        for loader, version, uid, expected_version in cases:
            with self.subTest(loader=loader):
                selected = replace(
                    build(
                        minecraft=(
                            "1.7.10"
                            if loader in {"FORGE", "LITELOADER"}
                            else "1.21.1"
                        )
                    ),
                    modloader=loader,
                    forge=version,
                )
                components = PlatformPackExport._prism_components(selected)
                self.assertEqual(components[1]["uid"], uid)
                self.assertEqual(components[1]["version"], expected_version)

    def test_prism_filedirector_export_contains_only_bootstrap_and_config(self):
        def write_downloader(target, _file, destination, **_kwargs):
            target.writestr(destination, b"filedirector jar")

        with patch.object(
            PlatformPackExport,
            "_write_native_file",
            side_effect=write_downloader,
        ):
            archive = PlatformPackExport.render_prism(
                build(),
                [package()],
                REPOSITORY,
                "./mods/",
                downloader="filedirector:V3i1l5tv",
                application_url=APPLICATION,
                source_mode="solder",
                delivery="bundled",
            )

        with archive, zipfile.ZipFile(archive) as result:
            names = set(result.namelist())
            bundle = json.loads(
                result.read(
                    ".minecraft/config/mod-director/solder.bundle.json"
                )
            )

        self.assertIn(
            ".minecraft/mods/!mod-director-launchwrapper-1.9.1.jar",
            names,
        )
        self.assertNotIn(".minecraft/config/manual-mod.cfg", names)
        self.assertTrue(bundle["url"][0]["url"].startswith(REPOSITORY))

    def test_prism_solderpy_loader_bundles_relauncher(self):
        self.manifest_packages = [manifest_package(package(), 45)]
        def write_downloader(target, _file, destination, **_kwargs):
            target.writestr(destination, b"bootstrap jar")

        with (
            patch(
                "models.platform_export.ModrinthProvider.list_versions",
                return_value=[
                    downloader_version("zCFNaupz", "relauncher-version")
                ],
            ),
            patch.object(
                PlatformPackExport,
                "_write_native_file",
                side_effect=write_downloader,
            ),
        ):
            archive = PlatformPackExport.render_prism(
                build(),
                [package()],
                REPOSITORY,
                "./mods/",
                downloader="solderpyloader:loader-version",
                application_url=APPLICATION,
                source_mode="solder",
            )

        with archive, zipfile.ZipFile(archive) as result:
            names = set(result.namelist())

            loader_config = json.loads(result.read(".minecraft/config/solderpy-loader.json"))
            self.assertEqual(loader_config["api"], APPLICATION + "api/")
        self.assertIn(".minecraft/mods/solderpy-loader-0.1.0.jar", names)
        self.assertIn(
            ".minecraft/mods/relauncher-universal-1.1.1.jar", names
        )
        self.assertIn(
            ".minecraft/config/solderpy-loader.json", names
        )

    def test_prism_mcil_export_contains_bootstrap_and_nested_config(self):
        def write_downloader(target, _file, destination, **_kwargs):
            target.writestr(destination, b"mcil jar")

        with (
            patch.object(
                PlatformPackExport,
                "_write_native_file",
                side_effect=write_downloader,
            ),
            patch(
                "models.platform_export.MCInstanceExport.render",
                return_value=io.BytesIO(b"mcinstance config"),
            ) as render,
        ):
            archive = PlatformPackExport.render_prism(
                build(),
                [package()],
                REPOSITORY,
                "./mods/",
                downloader="mcil:6Qimuf4A",
                application_url=APPLICATION,
                source_mode="solder",
                delivery="hosted",
            )

        with archive, zipfile.ZipFile(archive) as result:
            names = set(result.namelist())
            config = result.read(
                ".minecraft/config/mcinstanceloader/pack.mcinstance"
            )

        self.assertIn(
            ".minecraft/mods/mcinstanceloader-2.7.jar", names
        )
        self.assertEqual(config, b"mcinstance config")
        self.assertFalse(render.call_args.kwargs["include_modloader"])

    def test_prism_filedirector_can_use_a_hosted_channel(self):
        def write_downloader(target, _file, destination, **_kwargs):
            target.writestr(destination, b"filedirector jar")

        with patch.object(
            PlatformPackExport,
            "_write_native_file",
            side_effect=write_downloader,
        ):
            archive = PlatformPackExport.render_prism(
                build(),
                [package()],
                REPOSITORY,
                "./mods/",
                downloader="filedirector:V3i1l5tv",
                application_url=APPLICATION,
                source_mode="hybrid",
                delivery="hosted",
                selector="latest",
            )

        with archive, zipfile.ZipFile(archive) as result:
            remote = json.loads(
                result.read(
                    ".minecraft/config/mod-director/solder.remote.json"
                )
            )
        self.assertEqual(
            remote["url"],
            "https://solder.example.test/filedirector/example-pack/latest/"
            "mods.bundle.json?source=hybrid",
        )

    def test_prism_downloader_download_is_verified_before_export(self):
        body = b"verified downloader jar"
        native_file = NativeModrinthFile(
            project_id="project",
            version_id="version",
            filename="downloader.jar",
            download_url=(
                "https://cdn.modrinth.com/data/project/versions/"
                "version/downloader.jar"
            ),
            sha1=hashlib.sha1(body, usedforsecurity=False).hexdigest(),
            sha512=hashlib.sha512(body).hexdigest(),
            size=len(body),
        )
        response = FakeResponse(None, body=body)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as target:
            PlatformPackExport._write_native_file(
                target,
                native_file,
                ".minecraft/mods/downloader.jar",
                http=FakeHTTP([response]),
            )

        with zipfile.ZipFile(output) as result:
            self.assertEqual(
                result.read(".minecraft/mods/downloader.jar"), body
            )
        self.assertTrue(response.closed)

    def test_mrpack_requires_a_downloader_for_non_modrinth_files(self):
        with self.assertRaisesRegex(PlatformExportError, "Select a compatible"):
            PlatformPackExport.render_mrpack(
                build(),
                [package()],
                "none",
                REPOSITORY,
                "./mods/",
                APPLICATION,
            )

    def test_modrinth_downloader_versions_are_loaded_from_the_api(self):
        def versions(project_id, _minecraft, _loader):
            if project_id == "5LpwENAj":
                return [downloader_version(project_id, "loader-version")]
            if project_id == "zCFNaupz":
                return [
                    downloader_version(project_id, "relauncher-version")
                ]
            if project_id == "cUtsYbG5":
                return [
                    downloader_version(project_id, "6Qimuf4A"),
                    downloader_version(project_id, "ett5hobb"),
                ]
            return [downloader_version(project_id, "V3i1l5tv")]

        with patch(
            "models.platform_export.ModrinthProvider.list_versions",
            side_effect=versions,
        ) as list_versions:
            available = PlatformPackExport.available_downloaders(
                build(), "modrinth"
            )

        self.assertEqual(
            [
                (downloader.key, release.selector, release.version)
                for downloader in available
                for release in downloader.releases
            ],
            [
                ("solderpyloader", "loader-version", "0.1.0"),
                ("mcil", "6Qimuf4A", "2.7"),
                ("mcil", "ett5hobb", "2.6"),
                ("filedirector", "V3i1l5tv", "1.9.1"),
            ],
        )
        self.assertEqual(list_versions.call_count, 4)

    def test_unavailable_modrinth_downloader_does_not_hide_other_families(self):
        solderpy_loader = PlatformPackExport.downloader_spec("solderpyloader")
        mcil = PlatformPackExport.downloader_spec("mcil")

        def versions(project_id, _minecraft, _loader):
            if project_id == "5LpwENAj":
                raise IntegrationError("project is not public")
            return [downloader_version(project_id, "6Qimuf4A")]

        with patch(
            "models.platform_export.ModrinthProvider.list_versions",
            side_effect=versions,
        ):
            available = PlatformPackExport.available_downloaders(
                build(),
                "modrinth",
                specs=(solderpy_loader, mcil),
            )

        self.assertEqual([downloader.key for downloader in available], ["mcil"])

    def test_single_unavailable_modrinth_downloader_still_reports_error(self):
        solderpy_loader = PlatformPackExport.downloader_spec("solderpyloader")

        with (
            patch(
                "models.platform_export.ModrinthProvider.list_versions",
                side_effect=IntegrationError("project is not public"),
            ),
            self.assertRaisesRegex(
                PlatformExportError,
                "SolderPy Modpack Loader downloader versions could not be loaded",
            ),
        ):
            PlatformPackExport.available_downloaders(
                build(), "modrinth", specs=(solderpy_loader,)
            )

    def test_curseforge_downloader_versions_are_loaded_from_the_api(self):
        def files(project_id, _minecraft, _loader):
            if project_id == 1702825:
                return (curseforge_file(project_id, 7000000),)
            if project_id == 1491728:
                return (curseforge_file(project_id, 7100000),)
            if project_id == 576287:
                return (
                    curseforge_file(project_id, 4920730),
                    curseforge_file(project_id, 4428492),
                )
            if project_id == 650242:
                return (curseforge_file(project_id, 6436962),)
            return (curseforge_file(project_id, 5071845),)

        with patch(
            "models.platform_export.CurseForgeDownloaderAPI.list_files",
            side_effect=files,
        ) as list_files:
            available = PlatformPackExport.available_downloaders(
                build(), "curseforge", curseforge_api_key="test-key"
            )

        self.assertEqual(
            [
                (downloader.key, release.selector)
                for downloader in available
                for release in downloader.releases
            ],
            [
                ("solderpyloader", "7000000"),
                ("mcil", "4920730"),
                ("mcil", "4428492"),
                ("filedirector", "6436962"),
            ],
        )
        self.assertEqual(list_files.call_count, 4)

    def test_selected_downloader_version_controls_curseforge_file(self):
        with patch(
            "models.platform_export.MCInstanceExport.render",
            return_value=io.BytesIO(b"mcinstance archive"),
        ):
            archive = PlatformPackExport.render_curseforge(
                build(),
                [package()],
                "mcil:4428492",
                REPOSITORY,
                "./mods/",
                APPLICATION,
                curseforge_api_key="test-key",
                source_mode="solder",
            )

        with archive, zipfile.ZipFile(archive) as result:
            manifest = json.loads(result.read("manifest.json"))
        self.assertEqual(
            manifest["files"],
            [{"projectID": 576287, "fileID": 4428492, "required": True}],
        )
        self.get_curseforge_file.assert_called_with(
            576287, "4428492", "1.7.10", "FORGE"
        )

    def test_modloader_override_changes_only_export_copy(self):
        original = build()
        overridden = PlatformPackExport.override_modloader_version(
            original, "1.7.10-10.13.4.1558"
        )

        self.assertEqual(original.forge, "1.7.10-10.13.4.1614")
        self.assertEqual(overridden.forge, "1.7.10-10.13.4.1558")
