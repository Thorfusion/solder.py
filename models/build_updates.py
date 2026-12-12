"""Select compatible build updates for management and the authenticated API."""

import logging

from .integration import IntegrationError, MODRINTH, ModIntegration
from .mod import Mod
from .mod_dependency import DependencyError, ModDependency
from .mod_integration_settings import IntegrationChangedError
from .modversion import Modversion


logger = logging.getLogger(__name__)


def latest_provider_version(mod_id, build, user_id, *, read_only=False):
    mod = Mod.get_by_id(mod_id)
    if mod is None:
        raise IntegrationError("The selected mod no longer exists.")
    versions = ModIntegration.list_versions(mod, build, user_id, read_only=read_only)
    return mod, versions[0] if versions else None


def update_candidate(entry, latest):
    """Return the proposed version and its local ID, if already stored."""
    compatible = (
        item for item in entry.get("versions") or ()
        if str(item.get("mcversion") or "").strip()
    )
    if latest is not None:
        # A provider release takes precedence over a later local import.
        if str(entry.get("integration_version_id") or "") == str(latest.version_id):
            return None
        stored = next((
            item for item in compatible
            if str(item.get("integration_version_id") or "") == str(latest.version_id)
        ), None)
        return latest.version_number, stored["id"] if stored else None
    stored = next(compatible, None)
    if stored and int(stored["id"]) != int(entry["modverid"]):
        return stored["version"], stored["id"]
    return None


def _select_update(entry, build, user_id, dry_run):
    mod = latest = None
    if entry["integration_provider"] and entry["integration_project_id"]:
        mod, latest = latest_provider_version(entry["modid"], build, user_id, read_only=dry_run)
        if (mod.name, mod.integration_provider, mod.integration_project_id) != (
            entry["name"], entry["integration_provider"], entry["integration_project_id"]
        ) or (
            "maven_artifact_ids" in entry
            and entry["maven_artifact_ids"] != getattr(mod, "maven_artifact_ids", ())
        ):
            raise IntegrationChangedError("The linked project changed. Check for updates again.")

    candidate = update_candidate(entry, latest)
    if candidate is None:
        return None
    version, stored_id = candidate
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
                raise IntegrationError("Dependency overrides require a Modrinth release.")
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
            errors.append({"mod_slug": slug, "error": str(error)})
        except Exception:
            logger.exception("Failed to prepare build update for %r", slug)
            errors.append({"mod_slug": slug, "error": "Update failed. Check the server log."})
    return updates, errors, replacements, expected
