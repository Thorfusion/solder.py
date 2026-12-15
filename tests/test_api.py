import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from flask import Flask

from tests.environment import configure_test_environment


configure_test_environment()

import api as api_module  # noqa: E402 - settings must exist before this import
from models.advanced_optional import AdvancedOptional
from models.api_token import ApiPrincipal


class ApiTests(unittest.TestCase):
    def setUp(self):
        application = Flask(__name__)
        application.config.update(TESTING=True)
        application.register_blueprint(api_module.api)
        self.client = application.test_client()
        self.get_build_dependencies = patch.object(
            api_module.ModDependency, "get_for_build_api", return_value={}
        ).start()
        self.get_mod_dependencies = patch.object(
            api_module.ModDependency, "get_by_mod_api", return_value=[]
        ).start()
        self.get_technic_loader = patch.object(
            api_module.TechnicSolderPyLoader,
            "get_active",
            return_value=None,
        ).start()
        self.sign_bootstrap_manifest = patch.object(
            api_module.BootstrapSigning,
            "sign_manifest",
            side_effect=lambda manifest: manifest.update(
                {
                    "signature": {
                        "algorithm": "SHA256withECDSA",
                        "key_id": "sha256:test",
                        "encoding": "base64",
                        "value": "test-signature",
                    }
                }
            ) or manifest,
        ).start()
        self.addCleanup(patch.stopall)

        # cachetools caches route responses at module scope. Clearing between
        # tests prevents one mocked data set from leaking into another test.
        for view in (
            api_module.modpack,
            api_module.modpack_slug,
            api_module.modpack_slug_build,
            api_module.mod,
            api_module.mod_name,
            api_module.mod_name_version,
        ):
            view.cache.clear()

    def _authorized_get(self, path, principal=None):
        principal = principal or ApiPrincipal(3, 7, {"mods_manage": True})
        with patch.object(api_module.ApiToken, "authenticate", return_value=principal) as authenticate:
            response = self.client.get(path, headers={"Authorization": "Bearer 3|secret"})
        authenticate.assert_called_once_with("Bearer 3|secret", touch=False)
        return response

    def test_api_info_reports_name_and_version(self):
        response = self.client.get("/api/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "api": "solder.py",
                "version": "v1.11.1",
                "stream": "STABLE",
                "capabilities": {
                    "advanced_optionals": True,
                    "bootstrap_manifest": True,
                    "bootstrap_signatures": True,
                    "bootstrap_schema": 1,
                    "build_channels": True,
                    "build_comparison": True,
                    "optional_manifests": True,
                    "server_manifests": True,
                    "write_api": False,
                },
            },
        )

    def test_verify_requires_an_api_key(self):
        response = self.client.get("/api/verify")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"error": "No API key provided."})

    @patch.object(api_module.Key, "get_key")
    def test_verify_rejects_an_unknown_api_key(self, get_key):
        get_key.return_value = None

        response = self.client.get("/api/verify/not-valid")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"error": "Invalid key provided."})

    @patch.object(api_module.Key, "get_key")
    def test_verify_accepts_a_known_api_key(self, get_key):
        get_key.return_value = SimpleNamespace(name="CI key")

        response = self.client.get("/api/verify/valid-key")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["valid"], "Key validated.")
        self.assertEqual(response.get_json()["name"], "CI key")

    @patch.object(api_module.Modpack, "get_by_cid_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_modpack_list_is_filtered_by_client(self, _get_key, get_modpacks):
        get_modpacks.return_value = [
            SimpleNamespace(slug="stable", name="Stable Pack"),
            SimpleNamespace(slug="testing", name="Testing Pack"),
        ]

        response = self.client.get("/api/modpack?cid=client-123")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "modpacks": {
                    "stable": "Stable Pack",
                    "testing": "Testing Pack",
                },
                "mirror_url": "https://cdn.example.test/mods/",
            },
        )
        get_modpacks.assert_called_once_with("client-123")

    @patch.object(api_module.Modpack, "get_by_cid_api", return_value=[])
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_empty_modpack_list_is_valid(self, _get_key, _get_modpacks):
        response = self.client.get("/api/modpack?cid=new-client")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["modpacks"], {})

    @patch.object(api_module, "write_api", True)
    @patch.object(api_module.Key, "get_key", return_value=None)
    @patch.object(api_module.Modpack, "get_by_cid_api", return_value=[])
    @patch.object(api_module.Modpack, "get_all_api")
    @patch.object(api_module.ApiToken, "authenticate")
    def test_bearer_read_lists_only_the_users_private_modpacks(
        self, authenticate, get_all, _get_by_cid, _get_key
    ):
        authenticate.return_value = ApiPrincipal(
            3, 7, {"modpacks": "2"}, frozenset()
        )
        get_all.return_value = [
            SimpleNamespace(
                id=1, slug="public", name="Public", hidden=0, private=0
            ),
            SimpleNamespace(
                id=2, slug="assigned", name="Assigned", hidden=1, private=1
            ),
            SimpleNamespace(
                id=3, slug="other", name="Other", hidden=1, private=1
            ),
        ]

        response = self.client.get(
            "/api/modpack", headers={"Authorization": "Bearer 3|secret"}
        )

        self.assertEqual(
            response.get_json()["modpacks"],
            {"assigned": "Assigned"},
        )
        authenticate.assert_called_once_with("Bearer 3|secret", touch=False)

    @patch.object(api_module, "write_api", True)
    @patch.object(api_module.Key, "get_key", return_value=None)
    @patch.object(api_module.Modpack, "get_by_cid_slug_api", return_value=None)
    @patch.object(api_module.Modpack, "get_all_by_slug_api")
    @patch.object(api_module.ApiToken, "authenticate")
    def test_bearer_read_can_fetch_an_assigned_private_build(
        self, authenticate, get_modpack, _get_by_cid, _get_key
    ):
        authenticate.return_value = ApiPrincipal(
            3, 7, {}, frozenset({2})
        )
        build = Mock(
            id=7,
            minecraft="1.21.1",
            min_java="1.8.0_51",
            java_runtime="java-runtime-delta",
            min_memory=4096,
            forge=None,
        )
        build.get_modversions_api.return_value = []
        modpack = Mock(id=2, private=1)
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/private/42",
            headers={"Authorization": "Bearer 3|secret"},
        )

        self.assertEqual(response.status_code, 200)
        modpack.get_build_api.assert_called_once_with(
            "42", cid=None, api_key=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_full_modpack_list_uses_already_loaded_packs(
        self, _get_key, get_modpacks
    ):
        modpack = Mock(slug="stable")
        modpack.get_builds_api.return_value = [SimpleNamespace(version="42")]
        modpack.to_json.return_value = {
            "id": 1,
            "name": "stable",
            "display_name": "Stable Pack",
            "builds": ["42"],
        }
        get_modpacks.return_value = [modpack]

        response = self.client.get(
            "/api/modpack?cid=client-123&include=full"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["modpacks"]["stable"]["builds"], ["42"])
        modpack.get_builds_api.assert_called_once_with(
            cid="client-123", api_key=False
        )
        modpack.to_json.assert_called_once_with()

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_modpack_details_include_client_visible_builds(
        self, _get_key, get_modpack
    ):
        modpack = Mock()
        modpack.get_builds_cid_api.return_value = [SimpleNamespace(version="42")]
        modpack.to_json.return_value = {
            "name": "stable",
            "display_name": "Stable Pack",
            "builds": ["42"],
        }
        get_modpack.return_value = modpack

        response = self.client.get("/api/modpack/stable?cid=client-123")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["builds"], ["42"])
        modpack.get_builds_api.assert_called_once_with(
            cid="client-123", api_key=False
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api", return_value=None)
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_missing_modpack_returns_404(self, _get_key, _get_modpack):
        response = self.client.get("/api/modpack/missing?cid=client-123")

        self.assertEqual(response.status_code, 404)
        self.assertIn("does not exist", response.get_json()["error"])

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Modpack, "get_all_by_slug_api")
    @patch.object(api_module.Key, "get_key")
    def test_api_key_is_enforced_on_build_requests(
        self, get_key, get_by_key, get_by_cid
    ):
        get_key.return_value = SimpleNamespace(name="CI key")
        modpack = Mock()
        build = Mock(
            id=7,
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge=None,
        )
        build.get_modversions_api.return_value = []
        modpack.get_build_api.return_value = build
        get_by_key.return_value = modpack

        response = self.client.get(
            "/api/modpack/private/42?k=valid-api-key"
        )

        self.assertEqual(response.status_code, 200)
        get_by_key.assert_called_once_with("private")
        get_by_cid.assert_not_called()
        modpack.get_build_api.assert_called_once_with(
            "42", cid=None, api_key=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    def test_technic_checks_only_known_zip_members_not_raw_jar_names(self, get_modpack):
        build = Mock(id=7, minecraft="1.7.10", min_java=None, min_memory=None, forge=None)
        get_modpack.return_value.get_build_api.return_value = build
        legacy = SimpleNamespace(id=1, modname="legacy", modtype="MOD", version="2",
                                 md5="b" * 32, jarmd5="a" * 32, filesize=40)
        other = SimpleNamespace(id=2, modname="other", modtype="MOD", version="1",
                                md5="c" * 32, filesize=42)
        build.get_modversions_api.return_value = [legacy, other]
        for member, other_path, expected in (
            (None, "legacy-2.jar", 200),
            ("original.jar", "legacy-2.jar", 200),
            ("original.jar", "ORIGINAL.jar", 422),
            ("legacy-2.jar", "LEGACY-2.jar", 422),
        ):
            with self.subTest(member=member, other=other_path):
                api_module.modpack_slug_build.cache.clear()
                legacy.archive_jar_path = member
                other.archive_jar_path = other_path
                response = self.client.get("/api/modpack/stable/42")
                self.assertEqual(response.status_code, expected, response.data)
                if expected == 422:
                    self.assertIn("JAR filename", response.get_json()["error"])

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_build_manifest_contains_download_information(
        self, _get_key, get_modpack
    ):
        modpack = Mock()
        build = Mock(
            id=7,
            minecraft="1.21.1",
            min_java="1.8.0_51",
            java_runtime="java-runtime-delta",
            min_memory=4096,
            forge="52.0.1",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = [
            SimpleNamespace(
                id=9,
                mod_id=3,
                modname="example",
                version="2.0",
                md5="abc123",
                filesize=1234,
            )
        ]
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/42?cid=client-123"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["minecraft"], "1.21.1")
        self.assertEqual(response.get_json()["java"], "1.8.0_51")
        self.assertEqual(
            response.get_json()["java_runtime"], "java-runtime-delta"
        )
        self.assertEqual(
            response.get_json()["mods"],
            [
                {
                    "id": 9,
                    "name": "example",
                    "version": "2.0",
                    "md5": "abc123",
                    "filesize": 1234,
                    "url": "https://cdn.example.test/mods/example/example-2.0.zip",
                }
            ],
        )
        self.assertEqual(response.get_json()["id"], 7)
        self.assertEqual(response.get_json()["forge"], "52.0.1")
        modpack.get_build_api.assert_called_once_with(
            "42", cid="client-123", api_key=False
        )
        build.get_modversions_api.assert_called_once_with(
            target="client", include_optional=False, include_download_overrides=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_technic_manifest_keeps_launcher_modpack_jar_package(
        self, _get_key, get_modpack
    ):
        modpack = Mock()
        build = Mock(
            id=7,
            minecraft="1.7.10",
            min_java="1.8",
            java_runtime=None,
            min_memory=2048,
            forge="10.13.4.1614",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = [
            SimpleNamespace(
                id=9,
                mod_id=3,
                modname="modpack",
                version="1.0",
                md5="abc123",
                filesize=1234,
                modtype="LAUNCHER",
            )
        ]
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/legacy-pack/1.0?cid=client-123"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["forge"], "10.13.4.1614")
        self.assertEqual(payload["mods"][0]["name"], "modpack")
        self.assertEqual(
            payload["mods"][0]["url"],
            "https://cdn.example.test/mods/modpack/modpack-1.0.zip",
        )

    @patch.object(api_module.TechnicSolderPyLoader, "get_active")
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_technic_solderpy_loader_delegates_all_managed_packages(
        self, _get_key, get_modpack, get_loader
    ):
        grouped = SimpleNamespace(
            id=9,
            mod_id=3,
            modname="choice",
            version="1.0",
            md5="a" * 32,
            filesize=100,
            membership_id=41,
            modtype="MOD",
        )
        ordinary = SimpleNamespace(
            id=10,
            mod_id=4,
            modname="ordinary",
            version="2.0",
            md5="b" * 32,
            filesize=200,
            membership_id=42,
            modtype="MOD",
        )
        modloader = SimpleNamespace(
            id=11,
            mod_id=5,
            modname="modpack",
            version="forge",
            md5="d" * 32,
            filesize=400,
            membership_id=43,
            modtype="LAUNCHER",
        )
        build = Mock(
            id=7,
            minecraft="1.7.10",
            min_java="1.8",
            java_runtime=None,
            min_memory=2048,
            forge="10.13.4.1614",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = [grouped, ordinary, modloader]
        modpack = Mock(optional_mode=1)
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack
        configuration = Mock()
        configuration.delivery_mode = (
            api_module.TechnicSolderPyLoader.LOADER_DELIVERY
        )
        configuration.manifest_entries.return_value = [
            {
                "id": -14,
                "name": "solderpy-loader-bootstrap",
                "version": "0.1.0",
                "md5": "c" * 32,
                "filesize": 300,
                "url": "https://cdn.example.test/mods/_solderpy/bootstrap.zip",
            }
        ]
        get_loader.return_value = configuration

        response = self.client.get("/api/modpack/legacy-pack/1.0")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [entry["name"] for entry in response.get_json()["mods"]],
            ["modpack", "solderpy-loader-bootstrap"],
        )
        configuration.manifest_entries.assert_called_once_with(
            "https://cdn.example.test/mods/",
            expanded=False,
            extended=False,
        )

    @patch.object(AdvancedOptional, "listed_ids", return_value={41, 43})
    @patch.object(api_module.TechnicSolderPyLoader, "get_active")
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_technic_delivery_keeps_only_unlisted_required_packages(
        self, _get_key, get_modpack, get_loader, listed_ids
    ):
        grouped = SimpleNamespace(
            id=9,
            mod_id=3,
            modname="choice",
            version="1.0",
            md5="a" * 32,
            filesize=100,
            membership_id=41,
            modtype="MOD",
            jarmd5="c" * 32,
            optional=0,
        )
        ungrouped = SimpleNamespace(**{**vars(grouped), "membership_id": 43, "modname": "listed"})
        required = SimpleNamespace(
            membership_id=42,
            optional=0,
            id=10,
            mod_id=4,
            modname="ordinary",
            version="2.0",
            md5="b" * 32,
            jarmd5="a" * 32,
            filesize=200,
            modtype="MOD",
        )
        modloader = SimpleNamespace(
            id=11,
            mod_id=5,
            modname="modpack",
            version="forge",
            md5="d" * 32,
            filesize=400,
            modtype="LAUNCHER",
        )
        build = Mock(
            id=7,
            minecraft="1.7.10",
            min_java="1.8",
            java_runtime=None,
            min_memory=2048,
            forge="10.13.4.1614",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = [grouped, ungrouped, required, modloader]
        modpack = Mock(optional_mode=1)
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack
        configuration = Mock(
            delivery_mode=(
                api_module.TechnicSolderPyLoader.TECHNIC_DELIVERY
            )
        )
        configuration.manifest_entries.return_value = [
            {
                "id": -14,
                "name": "solderpy-loader-bootstrap",
                "version": "0.1.0",
                "md5": "c" * 32,
                "filesize": 300,
                "url": "https://cdn.example.test/mods/_solderpy/bootstrap.zip",
            }
        ]
        get_loader.return_value = configuration

        response = self.client.get("/api/modpack/legacy-pack/1.0")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [entry["name"] for entry in response.get_json()["mods"]],
            ["ordinary", "modpack", "solderpy-loader-bootstrap"],
        )
        listed_ids.assert_called_once_with(build.id)

    @patch.object(AdvancedOptional, "get_active_groups", return_value=[])
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    def test_technic_delegates_zip_only_mods_to_signed_bootstrap(self, get_modpack, _groups):
        # A legacy Solder ZIP can contain multiple JARs and have no raw JAR hash.
        packages = [
            SimpleNamespace(
                id=i, mod_id=i, membership_id=i, modname=name, version="1.0",
                optional=0, modtype=kind, md5=str(i) * 32, jarmd5=jar_md5, filesize=100,
            )
            for i, (name, kind, jar_md5) in enumerate([
                ("ordinary", "MOD", "A" * 32), ("amunra", "MOD", None),
                ("galacticraft", "MOD", "0"), ("settings", "CONFIG", None),
            ], start=1)
        ]
        build = SimpleNamespace(
            id=7, version="2.10.3", minecraft="1.7.10", min_java="8",
            min_memory=2048, forge="10.13.4.1614", java_runtime=None,
            get_modversions_api=Mock(return_value=packages),
        )
        get_modpack.return_value = SimpleNamespace(
            id=2, slug="pack", name="Pack", get_build_api=Mock(return_value=build),
        )
        configuration = Mock(delivery_mode=api_module.TechnicSolderPyLoader.TECHNIC_DELIVERY)
        configuration.manifest_entries.return_value = []
        self.get_technic_loader.return_value = configuration
        url = "/api/modpack/pack/2.10.3"
        native = self.client.get(url)
        self.assertEqual(native.status_code, 200)
        self.assertEqual([p["name"] for p in native.get_json()["mods"]], ["ordinary", "settings"])

        response = self.client.get(url + "/bootstrap?target=client&source=hybrid&platform=technic")
        self.assertEqual(response.status_code, 200)
        manifest = response.get_json()
        self.assertIn("signature", manifest)
        self.assertEqual(manifest["selection_policy"]["required_memberships"], [2, 3])
        self.assertEqual(manifest["selection_policy"]["default_memberships"], [2, 3])
        self.assertEqual(
            [p["install_owner"] for p in manifest["packages"]],
            ["launcher", "loader", "loader", "launcher"],
        )
        for item in manifest["packages"][1:3]:
            self.assertEqual(item["download"]["format"], "solder_zip")
            self.assertEqual(item["download"]["md5"], str(item["id"]) * 32)

    @patch.object(api_module.BootstrapManifest, "render")
    @patch.object(api_module.TechnicSolderPyLoader, "get_active")
    @patch.object(
        AdvancedOptional, "get_active_groups", return_value=[]
    )
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_technic_bootstrap_manifest_keeps_the_complete_package_graph(
        self, _get_key, get_modpack, _get_groups, get_loader, render
    ):
        packages = [
            SimpleNamespace(optional=0, membership_id=1, modtype="MOD", jarmd5="a" * 32),
            SimpleNamespace(optional=1, membership_id=2, modtype="MOD"),
            SimpleNamespace(optional=2, membership_id=3, modtype="MOD"),
        ]
        build = Mock(id=7, minecraft="1.20.1", modloader="FORGE")
        build.get_modversions_api.return_value = packages
        modpack = SimpleNamespace(
            enable_server=1,
            get_build_api=Mock(return_value=build),
        )
        get_modpack.return_value = modpack
        get_loader.return_value = SimpleNamespace(
            delivery_mode=api_module.TechnicSolderPyLoader.TECHNIC_DELIVERY
        )
        render.return_value = {"manifest_hash": "a" * 64}

        response = self.client.get(
            "/api/modpack/stable/42/bootstrap?platform=technic&source=solder"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [package.optional for package in render.call_args.args[2]],
            [0, 1, 2],
        )
        self.assertEqual(
            render.call_args.kwargs["install_owners"],
            {1: "launcher", 2: "loader", 3: "loader"},
        )

    @patch.object(api_module.BootstrapManifest, "render")
    @patch.object(
        AdvancedOptional, "get_active_groups", return_value=[]
    )
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_explicit_export_ownership_does_not_guess_native_files(
        self, _get_key, get_modpack, _get_groups, render
    ):
        package = SimpleNamespace(
            optional=0,
            membership_id=1,
            modtype="MOD",
            integration_provider="MODRINTH",
            integration_project_id="project",
            integration_version_id="version",
        )
        build = Mock(id=7, minecraft="1.20.1", modloader="FORGE")
        build.get_modversions_api.return_value = [package]
        get_modpack.return_value = SimpleNamespace(
            enable_server=1,
            get_build_api=Mock(return_value=build),
        )
        render.return_value = {"manifest_hash": "a" * 64}

        response = self.client.get(
            "/api/modpack/stable/42/bootstrap"
            "?platform=modrinth&source=hybrid&ownership=explicit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            render.call_args.kwargs["install_owners"], {1: "loader"}
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_optional_build_can_include_full_mod_metadata(
        self, _get_key, get_modpack
    ):
        modpack = Mock(enable_optionals=1, enable_server=0)
        build = Mock(
            id=7,
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge=None,
        )
        build.get_modversions_api.return_value = [
            SimpleNamespace(
                id=9,
                mod_id=3,
                modname="example",
                version="2.0",
                md5="abc123",
                filesize=1234,
                pretty_name="Example Mod",
                author="Example Author",
                description="Example description",
                link="https://example.test/mod",
                side="BOTH",
                modtype="MOD",
                modloader="FORGE",
                optional=1,
            )
        ]
        self.get_build_dependencies.return_value = {
            3: [
                {
                    "id": 4,
                    "name": "library",
                    "pretty_name": "Library",
                    "side": "BOTH",
                    "modtype": "MOD",
                }
            ]
        }
        modpack.get_build_api.side_effect = [None, build]
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/42-optional?cid=client-123&include=mods"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["mods"][0]["pretty_name"], "Example Mod")
        self.assertEqual(response.get_json()["mods"][0]["author"], "Example Author")
        self.assertEqual(response.get_json()["mods"][0]["side"], "BOTH")
        self.assertEqual(response.get_json()["mods"][0]["modtype"], "MOD")
        self.assertTrue(response.get_json()["mods"][0]["optional"])
        self.assertEqual(
            response.get_json()["mods"][0]["dependencies"][0]["name"],
            "library",
        )
        self.assertEqual(
            modpack.get_build_api.call_args_list,
            [
                call("42-optional", cid="client-123", api_key=False),
                call("42", cid="client-123", api_key=False),
            ],
        )
        build.get_modversions_api.assert_called_once_with(
            target="client", include_optional=True, include_download_overrides=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_hyphenated_build_name_is_not_truncated(self, _get_key, get_modpack):
        modpack = Mock()
        build = Mock(
            id=8,
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge=None,
        )
        build.get_modversions_api.return_value = []
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/1.20.1-beta-2?cid=client-123"
        )

        self.assertEqual(response.status_code, 200)
        modpack.get_build_api.assert_called_once_with(
            "1.20.1-beta-2", cid="client-123", api_key=False
        )
        build.get_modversions_api.assert_called_once_with(
            target="client", include_optional=False, include_download_overrides=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_server_manifest_query_has_deployment_metadata(
        self, _get_key, get_modpack
    ):
        modpack = Mock(
            slug="stable",
            enable_server=1,
            enable_optionals=1,
        )
        build = Mock(
            id=7,
            version="42",
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge="52.0.1",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = [
            SimpleNamespace(
                id=9,
                mod_id=3,
                modname="example",
                version="2.0",
                md5="abc123",
                filesize=1234,
                side="BOTH",
                modtype="MOD",
                modloader="FORGE",
                optional=0,
            )
        ]
        self.get_build_dependencies.return_value = {
            3: [
                {
                    "id": 4,
                    "name": "library",
                    "pretty_name": "Library",
                    "side": "BOTH",
                    "modtype": "MOD",
                }
            ]
        }
        modpack.get_build_api.return_value = build
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/42?target=server&optional=true"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["modpack"], "stable")
        self.assertEqual(payload["version"], "42")
        self.assertEqual(payload["modloader"], "FORGE")
        self.assertEqual(payload["target"], "server")
        self.assertTrue(payload["optional"])
        self.assertEqual(payload["mods"][0]["side"], "BOTH")
        self.assertEqual(payload["mods"][0]["modtype"], "MOD")
        self.assertEqual(payload["mods"][0]["modloader"], "FORGE")
        self.assertFalse(payload["mods"][0]["optional"])
        self.assertEqual(payload["mods"][0]["dependencies"][0]["id"], 4)
        self.assertEqual(len(payload["manifest_hash"]), 64)
        self.assertEqual(
            response.headers["ETag"], f'"{payload["manifest_hash"]}"'
        )
        build.get_modversions_api.assert_called_once_with(
            target="server", include_optional=True, include_download_overrides=True
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_recommended_channel_resolves_to_real_build(
        self, _get_key, get_modpack
    ):
        modpack = Mock(
            slug="stable",
            recommended="42",
            latest="43",
            enable_server=1,
            enable_optionals=0,
        )
        build = Mock(
            id=7,
            version="42",
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge=None,
        )
        build.get_modversions_api.return_value = []
        modpack.get_build_api.side_effect = [None, build]
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/recommended?target=server"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["version"], "42")
        self.assertEqual(
            modpack.get_build_api.call_args_list,
            [
                call("recommended", cid=None, api_key=False),
                call("42", cid=None, api_key=False),
            ],
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_server_manifest_can_compare_with_an_installed_build(
        self, _get_key, get_modpack
    ):
        modpack = Mock(
            id=2,
            slug="stable",
            enable_server=1,
            enable_optionals=0,
        )
        current = Mock(
            id=2,
            version="2",
            minecraft="1.21.1",
            min_java="21",
            min_memory=4096,
            forge=None,
        )
        previous = Mock(id=1, version="1")

        def version(identifier, name, release, checksum):
            return SimpleNamespace(
                id=identifier,
                mod_id=identifier,
                modname=name,
                version=release,
                md5=checksum,
                filesize=1024,
                side="SERVER",
                modtype="MOD",
                optional=0,
            )

        current.get_modversions_api.return_value = [
            version(2, "added", "1.0", "a"),
            version(3, "updated", "2.0", "b"),
        ]
        previous.get_modversions_api.return_value = [
            version(4, "removed", "1.0", "c"),
            version(5, "updated", "1.0", "d"),
        ]
        modpack.get_build_api.side_effect = [current, previous]
        get_modpack.return_value = modpack

        response = self._authorized_get(
            "/api/modpack/stable/2?target=server&from=1",
            ApiPrincipal(3, 7, {"modpacks_manage": True}, frozenset({2})),
        )

        self.assertEqual(response.status_code, 200)
        changes = response.get_json()["changes"]
        self.assertEqual(changes["from"], "1")
        self.assertEqual(changes["to"], "2")
        self.assertEqual([mod["name"] for mod in changes["added"]], ["added"])
        self.assertEqual(
            [change["to"]["name"] for change in changes["updated"]],
            ["updated"],
        )
        self.assertEqual(
            [mod["name"] for mod in changes["removed"]], ["removed"]
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_invalid_manifest_options_are_rejected(
        self, _get_key, get_modpack
    ):
        modpack = Mock(
            enable_server=1,
            enable_optionals=1,
        )
        modpack.get_build_api.return_value = Mock()
        get_modpack.return_value = modpack

        target_response = self.client.get(
            "/api/modpack/stable/42?target=dedicated"
        )
        optional_response = self.client.get(
            "/api/modpack/stable/42?optional=perhaps"
        )

        self.assertEqual(target_response.status_code, 400)
        self.assertEqual(optional_response.status_code, 400)
        self.assertEqual(
            target_response.get_json(), {"error": "Invalid manifest options"}
        )
        self.assertEqual(
            optional_response.get_json(), {"error": "Invalid manifest options"}
        )

    @patch.object(AdvancedOptional, "get_active_groups")
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_bootstrap_manifest_exposes_complete_advanced_selection_model(
        self,
        _get_key,
        get_modpack,
        get_groups,
    ):
        def package(
            identifier,
            membership_id,
            slug,
            state,
            modtype="MOD",
        ):
            return SimpleNamespace(
                id=identifier,
                mod_id=identifier,
                membership_id=membership_id,
                modname=slug,
                pretty_name=slug.title(),
                author="CI",
                description=f"{slug} description",
                link=f"https://example.test/{slug}",
                version="1.0",
                mcversion="1.20.1",
                modloader="FORGE",
                side="BOTH",
                modtype=modtype,
                md5=str(identifier) * 32,
                jarmd5=str(identifier) * 32,
                jarfilesize=identifier * 90,
                filesize=identifier * 100,
                optional=state,
                integration_provider=None,
                integration_project_id=None,
                integration_version_id=None,
            )

        packages = [
            package(1, 11, "core", 0),
            package(2, 12, "pretty-world", 0),
            package(3, 13, "fast-world", 2),
            package(4, 14, "modpack", 0, "LAUNCHER"),
        ]
        packages[0].integration_provider = "MODRINTH"
        packages[0].integration_project_id = "project-id"
        packages[0].integration_version_id = "version-id"
        modrinth_url = (
            "https://cdn.modrinth.com/data/project-id/versions/"
            "version-id/core.jar"
        )
        packages[0].download_source_provider = "MODRINTH"
        packages[0].download_source_url = modrinth_url
        packages[1].integration_provider = "MAVEN"
        packages[1].integration_project_id = "7"
        packages[1].integration_version_id = "maven-version-id"
        packages[1].jar_url_override = "https://override.example/ui.jar"
        maven_url = "https://maven.example/releases/ui.jar"
        packages[1].download_source_provider = "MAVEN"
        packages[1].download_source_url = maven_url
        packages[1].enforce = False
        build = Mock(
            id=7,
            version="42",
            minecraft="1.20.1",
            min_java="17",
            java_runtime="java-runtime-gamma",
            min_memory=4096,
            forge="47.3.0",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = packages
        modpack = SimpleNamespace(
            id=2,
            slug="stable",
            name="Stable Pack",
            optional_mode=1,
            enable_server=1,
            remove_unlisted_mod_files=True,
            always_hash_files=True,
            get_build_api=Mock(return_value=build),
        )
        get_modpack.return_value = modpack
        get_groups.return_value = [
            SimpleNamespace(
                id=5,
                name="World style",
                description="Choose one world style.",
                selection_type=1,
                is_single=True,
                sort_order=3,
                items=[
                    SimpleNamespace(
                        build_modversion_id=12,
                        modversion_id=2,
                        mod_slug="pretty-world",
                        pretty_name="Pretty World",
                        version="1.0",
                        optional_state=0,
                        selected_by_default=True,
                        sort_order=1,
                    ),
                    SimpleNamespace(
                        build_modversion_id=13,
                        modversion_id=3,
                        mod_slug="fast-world",
                        pretty_name="Fast World",
                        version="1.0",
                        optional_state=2,
                        selected_by_default=False,
                        sort_order=2,
                    ),
                ],
            )
        ]
        self.get_build_dependencies.return_value = {
            2: [
                {
                    "id": 1,
                    "name": "core",
                    "pretty_name": "Core",
                    "side": "BOTH",
                    "modtype": "MOD",
                }
            ]
        }

        response = self.client.get(
            "/api/modpack/stable/42/bootstrap?cid=client-123"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["schema"], "solder.py/bootstrap")
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(
            payload["signature"]["algorithm"], "SHA256withECDSA"
        )
        self.assertEqual(payload["signature"]["key_id"], "sha256:test")
        self.assertNotIn("public_key", payload["signature"])
        self.assertNotIn("private", str(payload["signature"]).casefold())
        self.sign_bootstrap_manifest.assert_called()
        self.assertEqual(payload["optional_mode"]["name"], "advanced")
        self.assertTrue(
            payload["update_policy"]["remove_unlisted_mod_files"]
        )
        self.assertTrue(payload["update_policy"]["always_hash_files"])
        self.assertEqual(payload["groups"][0]["key"], "World style")
        self.assertEqual(payload["groups"][0]["minimum"], 1)
        self.assertEqual(payload["groups"][0]["maximum"], 1)
        by_name = {package["name"]: package for package in payload["packages"]}
        self.assertEqual(by_name["fast-world"]["selection"]["state"], 2)
        self.assertEqual(
            by_name["fast-world"]["selection"]["state_name"], "excluded"
        )
        self.assertEqual(
            by_name["pretty-world"]["dependencies"][0]["name"], "core"
        )
        self.assertTrue(by_name["core"]["url"].endswith("core-1.0.jar"))
        self.assertEqual(by_name["core"]["download"]["format"], "jar")
        self.assertEqual(by_name["core"]["download"]["filesize"], 90)
        self.assertEqual(
            by_name["core"]["download"]["sources"][0],
            {"provider": "modrinth", "url": modrinth_url},
        )
        self.assertEqual(
            by_name["core"]["download"]["sources"][1]["provider"],
            "solder",
        )
        self.assertEqual(
            by_name["pretty-world"]["download"]["sources"][0],
            {
                "provider": "override",
                "url": "https://override.example/ui.jar",
            },
        )
        self.assertEqual(
            by_name["pretty-world"]["download"]["sources"][1],
            {"provider": "maven", "url": maven_url},
        )
        self.assertTrue(by_name["core"]["enforce"])
        self.assertFalse(
            by_name["pretty-world"]["enforce"]
        )
        self.assertFalse(by_name["modpack"]["bootstrap_managed"])
        self.assertEqual(
            payload["selection_policy"]["required_memberships"], [11]
        )
        self.assertIn(12, payload["selection_policy"]["default_memberships"])
        self.assertEqual(len(payload["manifest_hash"]), 64)
        self.assertEqual(response.headers["ETag"], f'"{payload["manifest_hash"]}"')
        self.assertIn("private", response.headers["Cache-Control"])
        build.get_modversions_api.assert_called_once_with(
            target="client",
            include_optional=True,
            include_excluded=True,
            include_download_overrides=True,
            include_download_sources=True,
        )

        comparison = self.client.get(
            "/api/modpack/stable/42/bootstrap?cid=client-123&from=42"
        )
        self.assertEqual(comparison.status_code, 200)
        self.assertEqual(comparison.get_json()["changes"]["from_manifest_hash"], payload["manifest_hash"])

        solder_response = self.client.get(
            "/api/modpack/stable/42/bootstrap?cid=client-123&source=solder"
        )
        self.assertEqual(solder_response.status_code, 200)
        solder_payload = solder_response.get_json()
        self.assertEqual(solder_payload["source"], "solder")
        solder_packages = {
            package["name"]: package for package in solder_payload["packages"]
        }
        for name in ("core", "pretty-world"):
            self.assertEqual(
                solder_packages[name]["download"]["sources"],
                by_name[name]["download"]["sources"],
            )

        for source_mode, expected_owner in (
            ("hybrid", "launcher"),
            ("solder", "loader"),
        ):
            with self.subTest(source_mode=source_mode):
                platform_response = self.client.get(
                    "/api/modpack/stable/42/bootstrap?cid=client-123"
                    f"&platform=modrinth&source={source_mode}"
                )
                self.assertEqual(platform_response.status_code, 200)
                core = next(
                    package
                    for package in platform_response.get_json()["packages"]
                    if package["name"] == "core"
                )
                self.assertEqual(core["install_owner"], expected_owner)
                self.assertEqual(
                    core["download"]["sources"][0],
                    {"provider": "modrinth", "url": modrinth_url},
                )

        conditional = self.client.get(
            "/api/modpack/stable/42/bootstrap?cid=client-123",
            headers={"If-None-Match": response.headers["ETag"]},
        )
        self.assertEqual(conditional.status_code, 304)

    def test_bootstrap_read_path_has_no_upstream_backfill_helpers(self):
        self.assertFalse(
            hasattr(api_module, "_backfill_bootstrap_modrinth_downloads")
        )
        self.assertFalse(hasattr(api_module, "_bootstrap_maven_downloads"))

    @patch.object(AdvancedOptional, "get_active_groups", return_value=[])
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_bootstrap_manifest_fails_closed_without_signing_key(
        self, _get_key, get_modpack, _get_groups
    ):
        build = Mock(
            id=7,
            version="42",
            minecraft="1.20.1",
            min_java="17",
            java_runtime=None,
            min_memory=4096,
            forge="47.3.0",
            modloader="FORGE",
        )
        build.get_modversions_api.return_value = []
        get_modpack.return_value = SimpleNamespace(
            id=2,
            slug="stable",
            name="Stable Pack",
            optional_mode=0,
            enable_server=1,
            remove_unlisted_mod_files=False,
            always_hash_files=False,
            get_build_api=Mock(return_value=build),
        )
        self.sign_bootstrap_manifest.side_effect = (
            api_module.BootstrapSigningError("missing")
        )

        with patch.object(api_module.logger, "exception") as logged:
            response = self.client.get("/api/modpack/stable/42/bootstrap")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json(),
            {"error": "Bootstrap manifest signing is unavailable"},
        )
        logged.assert_called_once_with(
            "Bootstrap manifest signing is unavailable"
        )

    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Key, "get_key", return_value=None)
    def test_bootstrap_manifest_rejects_invalid_target(
        self, _get_key, get_modpack
    ):
        modpack = SimpleNamespace(
            enable_server=1,
            get_build_api=Mock(return_value=Mock()),
        )
        get_modpack.return_value = modpack

        response = self.client.get(
            "/api/modpack/stable/42/bootstrap?target=proxy"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json(), {"error": "Invalid bootstrap options"}
        )

    @patch.object(api_module.Key, "get_key")
    @patch.object(api_module.Modpack, "get_by_cid_slug_api")
    @patch.object(api_module.Mod, "get_by_name_api")
    @patch.object(api_module.Mod, "get_all_api")
    def test_protected_reads_reject_missing_token_before_lookup(
        self, get_mods, get_mod, get_modpack, get_key
    ):
        for path in (
            "/api/mod",
            "/api/mod/example?cid=client&k=valid",
            "/api/mod/example/1.0",
            "/api/mod/example/integration-versions",
            "/api/modpack/stable/2?from=1",
            "/api/modpack/stable/2?target=server&from=1&k=valid",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(self.client.head(path).status_code, 401)
                denied = self._authorized_get(path, ApiPrincipal(3, 7, {"mods_create": True}))
                self.assertEqual(denied.status_code, 403)
        for lookup in (get_mods, get_mod, get_modpack, get_key):
            lookup.assert_not_called()

    @patch.object(api_module.Key, "get_key", return_value=True)
    @patch.object(api_module.Modpack, "get_all_by_slug_api")
    def test_comparison_requires_pack_assignment_even_with_a_key(self, get_pack, _get_key):
        get_pack.return_value = Mock(id=3)
        response = self._authorized_get(
            "/api/modpack/stable/2?from=1&k=valid",
            ApiPrincipal(3, 7, {"modpacks_manage": True}, frozenset({2})),
        )
        self.assertEqual(response.status_code, 403)
        get_pack.return_value.get_build_api.assert_not_called()

    @patch.object(api_module.Mod, "get_all_api", return_value=[])
    def test_cached_catalog_rechecks_permissions_with_write_api_disabled(self, get_mods):
        self.client.application.config["WRITE_API"] = False
        response = self._authorized_get("/api/mod")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.private)
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(self._authorized_get("/api/mod", ApiPrincipal(3, 7, {})).status_code, 403)
        revoked = self.client.get("/api/mod", headers={"Authorization": "Bearer invalid"})
        self.assertEqual(revoked.status_code, 401)
        get_mods.assert_called_once()

    @patch.object(api_module.Mod, "get_all_api")
    def test_mod_catalog_matches_technic_read_api(self, get_mods):
        get_mods.return_value = [
            SimpleNamespace(name="first", pretty_name="First Mod"),
            SimpleNamespace(name="second", pretty_name="Second Mod"),
        ]

        response = self._authorized_get("/api/mod", ApiPrincipal(3, 7, {"solder_full": True}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"mods": {"first": "First Mod", "second": "Second Mod"}},
        )

    @patch.object(api_module.Mod, "get_by_name_api")
    def test_mod_details_list_available_versions(self, get_mod):
        mod = Mock(id=3)
        mod.to_json.return_value = {
            "name": "example",
            "pretty_name": "Example Mod",
        }
        mod.get_versions_api.return_value = [
            {"version": "1.0"},
            {"version": "2.0"},
        ]
        get_mod.return_value = mod
        self.get_mod_dependencies.return_value = [
            {
                "id": 4,
                "name": "library",
                "pretty_name": "Library",
                "side": "BOTH",
                "modtype": "MOD",
            }
        ]

        response = self._authorized_get("/api/mod/example")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["versions"], ["1.0", "2.0"])
        self.assertEqual(response.get_json()["dependencies"][0]["name"], "library")
        self.get_mod_dependencies.assert_called_once_with(3)

    @patch.object(api_module.Mod, "get_by_name_api", return_value=None)
    def test_missing_mod_returns_404(self, _get_mod):
        response = self._authorized_get("/api/mod/missing")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": "Mod does not exist"})

    @patch.object(api_module.Mod, "get_by_name_api")
    def test_mod_version_has_download_url(self, get_mod):
        mod = Mock(id=1, side="BOTH", modtype="MOD")
        version = Mock(id=4, version="2.0", modloader="FABRIC")
        version.to_json.return_value = {
            "mod_id": 1,
            "version": "2.0",
            "md5": "abc123",
            "filesize": 1234,
        }
        version.get_builds_api.return_value = []
        mod.get_version_api.return_value = version
        get_mod.return_value = mod
        self.get_mod_dependencies.return_value = [
            {
                "id": 4,
                "name": "library",
                "pretty_name": "Library",
                "side": "BOTH",
                "modtype": "MOD",
            }
        ]

        response = self._authorized_get("/api/mod/example/2.0?cid=client")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["url"],
            "https://cdn.example.test/mods/example/example-2.0.zip",
        )
        self.assertEqual(response.get_json()["id"], 4)
        self.assertEqual(response.get_json()["builds"], [])
        self.assertEqual(response.get_json()["side"], "BOTH")
        self.assertEqual(response.get_json()["modtype"], "MOD")
        self.assertEqual(response.get_json()["modloader"], "FABRIC")
        self.assertEqual(response.get_json()["dependencies"][0]["id"], 4)
        self.get_mod_dependencies.assert_called_once_with(1)
        version.get_builds_api.assert_called_once_with(cid="client", api_key=False, modpack_ids=())

    @patch.object(api_module.Mod, "get_by_name_api")
    def test_technic_zip_url_escapes_the_filename_with_or_without_a_trailing_slash(self, get_mod):
        mod = Mock(id=1, side="BOTH", modtype="MOD")
        version = Mock(id=4, modname="example", version="1.0#hot fix", modloader="FORGE")
        version.to_json.return_value = {"mod_id": 1, "version": version.version}
        version.get_builds_api.return_value = []
        mod.get_version_api.return_value = version
        get_mod.return_value = mod
        expected = "https://cdn.example.test/mods/example/example-1.0%23hot%20fix.zip"
        for base in ("https://cdn.example.test/mods", "https://cdn.example.test/mods/"):
            with self.subTest(base=base), patch.object(api_module, "public_repo_url", base):
                api_module.clear_api_caches()
                result = self._authorized_get("/api/mod/example/1.0%23hot%20fix")
                self.assertEqual(result.json["url"], expected)
                self.assertEqual(api_module._mod_manifest_entry(version)["url"], expected)


if __name__ == "__main__":
    unittest.main()
