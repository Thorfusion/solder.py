"""Select compatible build updates for management and the authenticated API."""

import logging

from .integration import IntegrationError, MODRINTH, ModIntegration
from .mod import Mod
from .mod_dependency import DependencyError, ModDependency
from .mod_integration_settings import IntegrationChangedError
from .modversion import Modversion
from .version_selection import is_upgrade


logger = logging.getLogger(__name__)


def _provider_update(entry, mod, build, user_id, dry_run):
    releases = ModIntegration.list_versions(mod, build, user_id, read_only=dry_run)
    installed_id = entry.get("integration_version_id")
    # Local filenames may include a collision suffix. Prefer the original
    # version number from this same catalog when we can identify it.
    installed = next((v for v in releases if v.version_id == installed_id), None)
    current = installed.version_number if installed else entry["version"]
    return next((
        release for release in releases
        if release.version_id != installed_id and is_upgrade(
            current, release.version_number, build.minecraft,
            current_mc=None if installed else entry["mcversion"],
            current_channel=getattr(installed, "release_type", None),
            candidate_channel=getattr(release, "release_type", None),
        )
    ), None)


def _select_update(entry, build, user_id, dry_run):
    if not str(entry.get("mcversion") or "").strip():
        return None
    mod = latest = None
    compatible = (v for v in entry["versions"] if str(v.get("mcversion") or "").strip())
    if entry["integration_provider"] and entry["integration_project_id"]:
        mod = Mod.get_by_id(entry["modid"])
        if not mod or (mod.name, mod.integration_provider, mod.integration_project_id) != (
            entry["name"], entry["integration_provider"], entry["integration_project_id"]
        ) or (
            "maven_artifact_ids" in entry
            and entry["maven_artifact_ids"] != getattr(mod, "maven_artifact_ids", ())
        ):
            raise IntegrationChangedError("The linked project changed. Check for updates again.")
        latest = _provider_update(entry, mod, build, user_id, dry_run)
        if latest is None:
            return None
        stored = next((v for v in compatible if v.get("integration_version_id") == latest.version_id), None)
        version = latest.version_number
    else:
        stored = next((v for v in compatible if v["id"] != entry["modverid"] and is_upgrade(
            entry["version"], v["version"], build.minecraft,
            current_mc=entry["mcversion"], candidate_mc=v["mcversion"],
        )), None)
        if stored is None:
            return None
        version = stored["version"]
    stored_id = stored["id"] if stored else None
    # An imported release can have narrower local compatibility than its provider record.
    if latest and stored_id is None and Modversion.get_by_integration(mod.id, latest.version_id):
        raise IntegrationError("The stored release is incompatible with this build.")
    return mod, stored_id, {
        "mod_slug": entry["name"],
        "current_version": entry["version"],
        "available_version": version,
        "provider": getattr(latest, "provider", entry["integration_provider"]) if latest else None,
        "integration_version_id": latest.version_id if latest else None,
    }


def prepare_build_updates(
    entries, build, user_id, *, dry_run, preview_dependencies, resolve_dependencies,
    overrides, upload_folder, r2_client, r2_bucket,
):
    """Prepare exact replacements, leaving build membership to one transaction."""
    updates, errors = [], []
    replacements, expected = {}, {}
    build_rules = None
    for entry in entries:
        slug, mod_id = entry["name"], entry["modid"]
        try:
            selected = _select_update(entry, build, user_id, dry_run)
            if selected is None:
                continue
            mod, stored_id, change = selected
            provider = change["provider"]
            if provider != MODRINTH and slug in overrides:
                errors.append({"mod_slug": slug, "error": "Dependency overrides require a Modrinth release."})
                continue
            if provider and (not dry_run or (preview_dependencies and provider == MODRINTH)):
                if provider == MODRINTH and resolve_dependencies and build_rules is None:
                    build_rules = ModDependency.inherited_for_build(build.id)
                result = ModIntegration.materialize(
                    mod, build, change["integration_version_id"], user_id, None if dry_run else upload_folder,
                    _preview=dry_run, _build_rules=build_rules,
                    r2_client=None if dry_run else r2_client,
                    r2_bucket=None if dry_run else r2_bucket,
                    resolve_dependencies=resolve_dependencies,
                    dependency_overrides=overrides.get(slug),
                )
                if dry_run:
                    change["dependency_preview"] = result
                else:
                    stored_id = result.version.id
                    change["stored_version"] = result.version.version
            if not dry_run:
                replacements[mod_id] = stored_id
                expected[mod_id] = entry["modverid"]
            updates.append(change)
        except (IntegrationError, IntegrationChangedError, DependencyError) as error:
            logger.warning("Could not prepare build update for %r", slug, exc_info=True)
            if isinstance(error, IntegrationChangedError):
                message = "The linked project changed. Check for updates again."
            elif isinstance(error, DependencyError):
                message = "Could not resolve dependencies for this release."
            else:
                message = "Could not prepare this update. Check the provider and release compatibility."
            errors.append({"mod_slug": slug, "error": message})
        except Exception:
            logger.exception("Failed to prepare build update for %r", slug)
            errors.append({"mod_slug": slug, "error": "Update failed. Check the server log."})
    return updates, errors, replacements, expected
