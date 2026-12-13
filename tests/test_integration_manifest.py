import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment


configure_test_environment()

from models.integration_manifest import (  # noqa: E402
    IntegrationManifest,
    IntegrationManifestError,
)


def upload(payload):
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


class IntegrationManifestTests(unittest.TestCase):
    def test_detailed_ai_example_is_a_valid_import_manifest(self):
        example = (
            Path(__file__).resolve().parents[1]
            / "static"
            / "examples"
            / "integration-manifest.json"
        )
        parsed = IntegrationManifest.parse(
            io.BytesIO(example.read_bytes())
        )
        payload = json.loads(example.read_text(encoding="utf-8"))

        self.assertEqual(len(parsed.mods), 4)
        self.assertIn("provider_rules", payload["instructions"])
        self.assertEqual(
            {entry["minecraft"]["mode"] for entry in payload["mods"][1:]},
            {"FIXED", "EMBEDDED", "MANUAL"},
        )

    def test_exports_configured_integrations_in_the_import_schema(self):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = [
            {
                "id": 1,
                "name": "sodium",
                "pretty_name": "Sodium",
                "description": "Fast renderer",
                "author": "CaffeineMC",
                "link": "https://modrinth.com/mod/sodium",
                "side": "CLIENT",
                "integration_provider": "MODRINTH",
                "integration_project_id": "AANobbMI",
                "maven_artifact_id": None,
            },
            {
                "id": 2,
                "name": "example-mod-gtnh",
                "pretty_name": "Example Mod",
                "description": "Example description",
                "author": "GTNH",
                "link": "https://github.com/GTNewHorizons/ExampleMod",
                "side": "BOTH",
                "integration_provider": "MAVEN",
                "integration_project_id": "7",
                "maven_artifact_id": 7,
                "repository_name": "GTNH",
                "repository_url": "https://nexus.example/releases/",
                "group_id": "com.github.GTNewHorizons",
                "artifact_id": "ExampleMod",
                "classifier": "dev",
                "extension": "jar",
                "version_mode": "FIXED",
                "version_pattern": "{version}",
                "fixed_minecraft": "1.7.10",
                "modloader": "FORGE",
            },
        ]
        with patch(
            "models.integration_manifest.Database.get_connection",
            return_value=connection,
        ):
            exported = IntegrationManifest.from_database()

        payload = exported.payload()
        self.assertEqual(payload["format"], "solder.py-integration-manifest")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["mods"][0]["project_id"], "AANobbMI")
        self.assertEqual(
            payload["mods"][1]["repository"],
            {"name": "GTNH", "url": "https://nexus.example/releases/"},
        )
        self.assertEqual(payload["mods"][1]["classifier"], "dev")
        self.assertEqual(payload["mods"][1]["solder_slug"], "example-mod-gtnh")
        self.assertIs(payload["mods"][1]["append_repository_to_slug"], True)
        self.assertEqual(
            payload["mods"][1]["minecraft"],
            {"mode": "FIXED", "version": "1.7.10"},
        )

        reparsed = IntegrationManifest.parse(exported.render())
        self.assertEqual(len(reparsed.mods), 2)
        self.assertEqual(reparsed.mods[0].metadata["author"], "CaffeineMC")
        self.assertEqual(reparsed.mods[1].artifact_id, "ExampleMod")
        self.assertTrue(reparsed.mods[1].append_repository_to_slug)
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    def test_mixed_sources_round_trip_with_one_shared_local_slug(self):
        row = dict(
            id=1, name="local_name", pretty_name="Example", integration_provider="MODRINTH",
            integration_project_id="PROJECT", repository_name="Repo",
            repository_url="https://maven.example/releases/", group_id="com.example",
            version_mode="FIXED", modloader="FORGE",
        )
        connection = Mock()
        connection.cursor.return_value.fetchall.return_value = [
            dict(row, maven_artifact_id=7, artifact_id="First", fixed_minecraft="1.7.10"),
            dict(row, maven_artifact_id=8, artifact_id="Second", fixed_minecraft="1.12.2"),
        ]
        with patch("models.integration_manifest.Database.get_connection", return_value=connection):
            manifest = IntegrationManifest.parse(IntegrationManifest.from_database().render())
        self.assertEqual([m.provider for m in manifest.mods], ["MODRINTH", "MAVEN", "MAVEN"])
        self.assertEqual([m.solder_slug for m in manifest.mods], ["local_name"] * 3)
        self.assertEqual([m.fixed_minecraft for m in manifest.mods[1:]], ["1.7.10", "1.12.2"])
        with patch("models.integration_manifest.ModIntegration.import_project", return_value=(None, True)) as link:
            manifest._import_entry(manifest.mods[0], 7, True)
        self.assertEqual(link.call_args.kwargs["solder_slug"], "local_name")

    def test_import_allows_255_description_characters_and_rejects_256(self):
        entry = {"provider": "modrinth", "project_id": "applecore", "description": "ø" * 255}
        payload = {"format": "solder.py-integration-manifest", "version": 1, "mods": [entry]}
        parsed = IntegrationManifest.parse(upload(payload))
        self.assertEqual(parsed.mods[0].description, entry["description"])
        entry["description"] += "a"
        with self.assertRaisesRegex(IntegrationManifestError, '"description".*255'):
            IntegrationManifest.parse(upload(payload))
        entry.update(description="valid", author="a" * 256)
        with self.assertRaisesRegex(IntegrationManifestError, '"author".*255'):
            IntegrationManifest.parse(upload(payload))

    def test_export_rejects_an_empty_integration_catalog(self):
        connection = Mock()
        connection.cursor.return_value.fetchall.return_value = []
        with (
            patch(
                "models.integration_manifest.Database.get_connection",
                return_value=connection,
            ),
            self.assertRaisesRegex(
                IntegrationManifestError, "No Modrinth or Maven"
            ),
        ):
            IntegrationManifest.from_database()

    def test_parses_modrinth_metadata_and_fixed_maven_mapping(self):
        manifest = IntegrationManifest.parse(
            upload(
                {
                    "format": "solder.py-integration-manifest",
                    "version": 1,
                    "mods": [
                        {
                            "provider": "modrinth",
                            "project_id": "AANobbMI",
                            "name": "Sodium",
                            "author": "CaffeineMC",
                        },
                        {
                            "provider": "maven",
                            "repository": {
                                "name": "GTNH",
                                "url": "https://nexus.example/releases/",
                            },
                            "group_id": "com.github.GTNewHorizons",
                            "artifact_id": "ExampleArtifact",
                            "minecraft": {
                                "mode": "FIXED",
                                "version": "1.7.10",
                            },
                        },
                    ],
                }
            )
        )

        self.assertTrue(manifest.includes_maven)
        self.assertEqual(manifest.mods[0].metadata["author"], "CaffeineMC")
        self.assertEqual(manifest.mods[1].version_pattern, "{version}")
        self.assertEqual(manifest.mods[1].fixed_minecraft, "1.7.10")

    def test_rejects_unknown_provider_before_importing_anything(self):
        with self.assertRaisesRegex(IntegrationManifestError, "Mod 1"):
            IntegrationManifest.parse(
                upload(
                    {
                        "format": "solder.py-integration-manifest",
                        "version": 1,
                        "mods": [{"provider": "curseforge"}],
                    }
                )
            )

    def test_modrinth_import_passes_reviewed_metadata(self):
        manifest = IntegrationManifest.parse(
            upload(
                {
                    "format": "solder.py-integration-manifest",
                    "version": 1,
                    "mods": [
                        {
                            "provider": "modrinth",
                            "project_id": "AANobbMI",
                            "name": "Sodium",
                            "description": "Fast renderer",
                        }
                    ],
                }
            )
        )
        with patch(
            "models.integration_manifest.ModIntegration.import_project",
            return_value=(SimpleNamespace(id=9), True),
        ) as import_project:
            result = manifest.import_all(4)

        self.assertEqual(result.created, 1)
        self.assertEqual(result.errors, [])
        self.assertFalse(import_project.call_args.kwargs["can_link_existing"])
        self.assertEqual(
            import_project.call_args.kwargs["metadata"]["description"],
            "Fast renderer",
        )

    def test_renamed_maven_mod_round_trips_without_changing_its_slug(self):
        connection = Mock()
        connection.cursor.return_value.fetchall.return_value = [{
            "name": "legacy_FAST", "pretty_name": "Fast Mod Reborn", "maven_title": "FastMod",
            "integration_provider": "MAVEN", "maven_artifact_id": 7,
            "repository_name": "GTNH", "repository_url": "https://nexus.example/releases/",
            "group_id": "com.github.GTNewHorizons", "artifact_id": "FastMod",
        }]
        with patch("models.integration_manifest.Database.get_connection", return_value=connection):
            manifest = IntegrationManifest.parse(IntegrationManifest.from_database().render())
        self.assertEqual(manifest.mods[0].solder_slug, "legacy_FAST")
        with (
            patch("models.integration_manifest.MavenRepository.get_by_name",
                  return_value=SimpleNamespace(id=4, base_url="https://nexus.example/releases/")),
            patch("models.integration_manifest.MavenArtifact.get_by_coordinates", return_value=None) as lookup,
            patch("models.integration_manifest.ModIntegration.configure_maven",
                  return_value=(None, [], True)) as configure,
        ):
            result = manifest.import_all(7, can_link_existing=True)
            self.assertEqual(result.created, 1)
            self.assertEqual(configure.call_args.kwargs["solder_slug"], "legacy_FAST")
            self.assertEqual(configure.call_args.kwargs["title"], "Fast Mod Reborn")
            lookup.return_value = SimpleNamespace(slug="different", mod_id=1)
            self.assertIn("different", manifest.import_all(7, can_link_existing=True).errors[0])
            configure.assert_called_once()
        for bad in ("../unsafe", "_solderpy", "", None):
            with self.subTest(bad=bad), self.assertRaisesRegex(IntegrationManifestError, "solder_slug"):
                payload = manifest.payload()
                payload["mods"][0]["solder_slug"] = bad
                IntegrationManifest.parse(upload(payload))

    def test_maven_import_creates_repository_and_artifact_from_coordinates(self):
        manifest = IntegrationManifest.parse(
            upload(
                {
                    "format": "solder.py-integration-manifest",
                    "version": 1,
                    "mods": [
                        {
                            "provider": "maven",
                            "repository": {
                                "name": "GTNH",
                                "url": "https://nexus.example/releases/",
                            },
                            "group_id": "com.github.GTNewHorizons",
                            "artifact_id": "ExampleArtifact",
                            "minecraft": {
                                "mode": "FIXED",
                                "version": "1.7.10",
                            },
                        }
                    ],
                }
            )
        )
        repository = SimpleNamespace(
            id=3,
            name="GTNH",
            base_url="https://nexus.example/releases/",
        )
        with (
            patch(
                "models.integration_manifest.MavenRepository.get_by_name",
                return_value=None,
            ),
            patch(
                "models.integration_manifest.MavenRepository.new",
                return_value=repository,
            ) as new_repository,
            patch(
                "models.integration_manifest.MavenArtifact.get_by_coordinates",
                return_value=None,
            ),
            patch(
                "models.integration_manifest.ModIntegration.configure_maven",
                return_value=(SimpleNamespace(id=8), [], True),
            ) as configure,
        ):
            result = manifest.import_all(4)

        self.assertEqual(result.created, 1)
        new_repository.assert_called_once_with(
            "GTNH", "https://nexus.example/releases/"
        )
        self.assertEqual(configure.call_args.args, (4,))
        self.assertEqual(configure.call_args.kwargs["repository_id"], 3)
        self.assertEqual(configure.call_args.kwargs["title"], "ExampleArtifact")
        self.assertFalse(configure.call_args.kwargs["append_repository_to_slug"])


if __name__ == "__main__":
    unittest.main()
