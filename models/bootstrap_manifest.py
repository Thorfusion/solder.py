"""Stable read model for a dedicated Solder API bootstrap client."""

from dataclasses import replace
import hashlib
import json
import re
from .repository_url import artifact_url

from .compatibility import compatibility_values
from .jar_destinations import JarDestinations

BOOTSTRAP_SCHEMA = "solder.py/bootstrap"
BOOTSTRAP_SCHEMA_VERSION = 1
IGNORED_MODTYPES = frozenset({"LAUNCHER", "BOOTSTRAP", "MCIL"})
STATE_NAMES = {0: "required", 1: "optional", 2: "excluded"}
SELECTION_TYPES = {0: "multiple", 1: "single"}
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


class BootstrapManifestError(ValueError):
    """Raised when stored bootstrap metadata cannot be represented safely."""


class BootstrapManifest:
    """Serialize build packages and advanced choices without Technic flattening."""

    @staticmethod
    def _raw_jar_md5(package):
        digest = str(getattr(package, "jarmd5", "") or "").strip()
        return digest.lower() if _MD5_RE.fullmatch(digest) else None

    @classmethod
    def technic_can_install(cls, package):
        """Keep ZIP-only mods with the Loader so it can verify every extracted file."""
        modtype = str(getattr(package, "modtype", "MOD") or "MOD").upper()
        return modtype != "MOD" or cls._raw_jar_md5(package) is not None

    @classmethod
    def for_build(
        cls,
        modpack,
        build,
        repository_url,
        *,
        target="client",
        source_mode="hybrid",
        platform=None,
        ownership_mode="server",
        launcher_memberships=None,
        expected_packages=None,
        expected_groups=None,
        technic_native=None,
        technic_choices=(),
    ):
        """Load the complete stored manifest for API responses and local exports.

        Exported native files supply exact membership IDs. API clients without
        that list retain the existing platform ownership inference. Neither
        path contacts upstream providers or writes to the database.
        """
        from .advanced_optional import OPTIONAL, REQUIRED, AdvancedOptional
        from .mod_dependency import ModDependency
        from .platform_export_override import PlatformExportOverride
        from .technic_solderpy_loader import TechnicSolderPyLoader

        packages = build.get_modversions_api(
            target=target,
            include_optional=True,
            include_excluded=True,
            include_download_overrides=True,
            include_download_sources=True,
        )
        groups = AdvancedOptional.get_active_groups(build.id)
        if technic_choices:
            for package in packages:
                if package.membership_id in technic_choices and package.optional == REQUIRED:
                    package.optional = OPTIONAL
            for group in groups:
                group.items = [
                    replace(item, optional_state=OPTIONAL)
                    if item.optional_state == REQUIRED else item
                    for item in group.items
                ]
        if expected_packages is not None:
            cls._verify_export_snapshot(packages, groups, expected_packages, expected_groups, target)
        grouped_memberships = {
            item.build_modversion_id
            for group in groups
            for item in group.items
        }
        explicit_memberships = (
            set(launcher_memberships)
            if launcher_memberships is not None
            else None
        )
        technic_configuration = (
            TechnicSolderPyLoader.get_active(build.id)
            if target == "client" and platform == "technic"
            and ownership_mode != "explicit" and explicit_memberships is None
            and technic_native is None
            else None
        )
        if technic_native is None:
            technic_native = bool(
                technic_configuration and technic_configuration.delivery_mode
                == TechnicSolderPyLoader.TECHNIC_DELIVERY
            )
        native_projects = (
            {
                str(override.modrinth_project_id)
                for override in PlatformExportOverride.get_enabled()
            }
            if source_mode == "hybrid"
            and platform == "curseforge"
            and explicit_memberships is None
            else set()
        )
        install_owners = {}
        for package in packages:
            membership_id = getattr(package, "membership_id", None)
            modtype = str(
                getattr(package, "modtype", "MOD") or "MOD"
            ).upper()
            owner = "loader"
            if modtype in IGNORED_MODTYPES:
                owner = "ignored"
            elif membership_id not in grouped_memberships:
                if explicit_memberships is not None:
                    owner = (
                        "launcher"
                        if membership_id in explicit_memberships
                        else "loader"
                    )
                else:
                    provider = str(
                        getattr(package, "integration_provider", "") or ""
                    ).upper()
                    project_id = str(
                        getattr(package, "integration_project_id", "") or ""
                    )
                    version_id = getattr(package, "integration_version_id", None)
                    optional_state = int(getattr(package, "optional", 0) or 0)
                    if technic_native and optional_state == 0 and cls.technic_can_install(package):
                        owner = "launcher"
                    elif (
                        ownership_mode != "explicit"
                        and source_mode == "hybrid"
                        and platform == "modrinth"
                        and provider == "MODRINTH"
                        and project_id
                        and version_id
                        and optional_state != 2
                    ):
                        owner = "launcher"
                    elif (
                        ownership_mode != "explicit"
                        and source_mode == "hybrid"
                        and platform == "curseforge"
                        and provider == "MODRINTH"
                        and version_id
                        and project_id in native_projects
                        and not getattr(package, "installed_jar_filename", None)
                    ):
                        owner = "launcher"
            install_owners[membership_id] = owner

        return cls.render(
            modpack,
            build,
            packages,
            groups,
            repository_url,
            ModDependency.get_for_build_api(build.id),
            target=target,
            source_mode=source_mode,
            install_owners=install_owners,
            technic_native=technic_native,
        )

    @classmethod
    def _verify_export_snapshot(cls, packages, groups, expected_packages, expected_groups, target):
        """Reject a build changed while its native platform files were resolved."""
        def package_key(item, exported):
            return (
                item.membership_id, item.id, item.version,
                getattr(item, "name" if exported else "modname"),
                str(item.md5 or "").strip().lower(),
                str(item.jarmd5 or "").strip().lower(),
                getattr(item, "installed_jar_filename", None),
                str(item.modtype or "MOD").upper(), str(item.side or "BOTH").upper(),
                int(getattr(item, "optional_state" if exported else "optional") or 0),
            )

        expected = [
            item for item in expected_packages
            if str(item.side or "BOTH").upper() in {"BOTH", target.upper()}
        ]
        changed = (
            {package_key(item, True) for item in expected}
            != {package_key(item, False) for item in packages}
        )
        if expected_groups is not None:
            memberships = {item.membership_id for item in expected}

            def group_keys(selected):
                _items, rendered = cls._group_maps(selected, memberships)
                return {
                    (group["id"], group["key"], group["selection_type_id"], group["sort_order"],
                     tuple(sorted((choice["membership_id"], choice["state"],
                                   choice["selected_by_default"], choice["sort_order"])
                                  for choice in group["choices"])))
                    for group in rendered
                }

            changed = changed or group_keys(groups) != group_keys(expected_groups)
        if changed:
            raise BootstrapManifestError(
                "The build changed while the export was being prepared. Try exporting again."
            )

    @staticmethod
    def _optional_string(value):
        return value if isinstance(value, str) else None

    @staticmethod
    def _download_url(repository_url, slug, version, extension):
        return artifact_url(repository_url, slug, f"{slug}-{version}.{extension}")

    @staticmethod
    def local_bytes(manifest):
        data = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
        if len(data) > 16 * 1024 * 1024:
            raise BootstrapManifestError("The local manifest exceeds the Loader's 16 MiB limit.")
        return data

    @classmethod
    def _download(
        cls,
        package,
        repository_url,
        modtype,
        native_downloads,
    ):
        slug = package.modname
        version = package.version
        if modtype == "MOD":
            jar_md5 = cls._raw_jar_md5(package)
            if jar_md5 is not None:
                filename = getattr(package, "installed_jar_filename", None) or f"{slug}-{version}.jar"
                solder_url = cls._download_url(
                    repository_url, slug, version, "jar"
                )
                size = getattr(package, "jarfilesize", None)
                download = {
                    "url": solder_url,
                    "md5": jar_md5,
                    "filesize": size if size is not None and size >= 0 else None,
                    "format": "jar",
                    "path": f"mods/{filename}",
                }
                provider = str(
                    getattr(package, "integration_provider", "") or ""
                ).upper()
                project_id = str(
                    getattr(package, "integration_project_id", "") or ""
                )
                version_id = str(
                    getattr(package, "integration_version_id", "") or ""
                )
                source_provider = str(
                    getattr(package, "download_source_provider", "") or provider
                ).upper()
                native_url = str(
                    getattr(package, "download_source_url", "") or ""
                ).strip() or native_downloads.get(
                    (provider, project_id, version_id)
                )
                sources = []
                seen_urls = set()

                def add_source(source_provider, url):
                    url = str(url or "").strip()
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        sources.append(
                            {"provider": source_provider, "url": url}
                        )

                add_source(
                    "override",
                    getattr(package, "jar_url_override", None),
                )
                if source_provider.strip():
                    add_source(source_provider.strip().casefold(), native_url)
                add_source("solder", solder_url)
                if len(sources) > 1:
                    download["sources"] = sources
                return download

            if not _MD5_RE.fullmatch(str(package.md5 or "")):
                raise BootstrapManifestError(
                    f"Mod {slug} has neither a raw JAR MD5 nor a valid Solder ZIP MD5."
                )

        return {
            "url": cls._download_url(
                repository_url, slug, version, "zip"
            ),
            "md5": package.md5,
            "filesize": package.filesize if package.filesize is not None and package.filesize >= 0 else None,
            "format": "solder_zip",
            "extract_to": ".",
        }

    @classmethod
    def _group_maps(cls, groups, available_memberships):
        item_map = {}
        serialized_groups = []
        for group in groups or ():
            choices = []
            filtered_default = False
            for item in group.items:
                if item.build_modversion_id not in available_memberships:
                    filtered_default |= bool(item.selected_by_default)
                    continue
                state = int(item.optional_state)
                state_name = STATE_NAMES.get(state)
                if state_name is None:
                    raise BootstrapManifestError(
                        "An advanced optional choice has an invalid state."
                    )
                choices.append(
                    {
                        "membership_id": item.build_modversion_id,
                        "modversion_id": item.modversion_id,
                        "slug": item.mod_slug,
                        "name": item.pretty_name,
                        "version": item.version,
                        "state": state,
                        "state_name": state_name,
                        "selected_by_default": bool(
                            item.selected_by_default
                        ),
                        "sort_order": int(item.sort_order),
                    }
                )
                item_map[item.build_modversion_id] = (group, choices[-1])
            if not choices:
                continue
            # Side filtering can remove the only default. Keep the selected
            # choice consistent in the group, package and selection policy.
            if group.is_single and filtered_default and not any(
                choice["selected_by_default"] for choice in choices
            ):
                min(choices, key=lambda choice: choice["sort_order"])["selected_by_default"] = True
            selection_type = int(group.selection_type)
            selection_name = SELECTION_TYPES.get(selection_type)
            if selection_name is None:
                raise BootstrapManifestError(
                    "An advanced optional group has an invalid selection type."
                )
            serialized_groups.append(
                {
                    "id": group.id,
                    # Names are unique per build and survive build cloning,
                    # making them a better preference key than row IDs.
                    "key": group.name,
                    "name": group.name,
                    "description": group.description,
                    "selection_type": selection_name,
                    "selection_type_id": selection_type,
                    "minimum": 1 if group.is_single else 0,
                    "maximum": 1 if group.is_single else None,
                    "sort_order": int(group.sort_order),
                    "choices": choices,
                }
            )
        return item_map, serialized_groups

    @classmethod
    def render(
        cls,
        modpack,
        build,
        packages,
        groups,
        repository_url,
        dependencies,
        *,
        target="client",
        native_downloads=None,
        source_mode="hybrid",
        install_owners=None,
        technic_native=False,
    ):
        packages = list(packages)
        native_downloads = native_downloads or {}
        install_owners = install_owners or {}
        source_mode = str(source_mode or "hybrid").strip().casefold()
        if source_mode not in {"hybrid", "solder"}:
            raise BootstrapManifestError("Unknown bootstrap download source.")
        missing_memberships = [
            package
            for package in packages
            if getattr(package, "membership_id", None) is None
        ]
        if missing_memberships:
            raise BootstrapManifestError(
                "A build package is missing its membership identifier."
            )
        available_memberships = {
            package.membership_id for package in packages
        }
        item_map, serialized_groups = cls._group_maps(
            groups, available_memberships
        )
        packages_by_mod_id = {
            getattr(package, "mod_id", None): package for package in packages
        }

        serialized_packages = []
        selected_defaults = []
        required_defaults = []
        destinations = JarDestinations(BootstrapManifestError, groups, reserve_loader=True)
        for package in packages:
            membership_id = getattr(package, "membership_id", None)
            state = int(getattr(package, "optional", 0) or 0)
            state_name = STATE_NAMES.get(state)
            if state_name is None:
                raise BootstrapManifestError(
                    "A build package has an invalid optional state."
                )
            grouped = item_map.get(membership_id)
            group = grouped[0] if grouped else None
            group_item = grouped[1] if grouped else None
            selected_by_default = (
                group_item["selected_by_default"]
                if group_item is not None
                else state == 0
            )
            modtype = str(getattr(package, "modtype", "MOD") or "MOD").upper()
            default_owner = (
                "ignored"
                if modtype in IGNORED_MODTYPES
                else "loader"
            )
            owner = str(
                install_owners.get(membership_id, default_owner)
            ).strip().casefold()
            if owner not in {"loader", "launcher", "ignored"}:
                raise BootstrapManifestError(
                    "A build package has an invalid install owner."
                )
            # Only Technic installs the original ZIP with its plugins/ path.
            # Native mod lists also cannot represent advanced group rules.
            if owner == "launcher" and (group is not None or (modtype == "PLUGIN" and not technic_native)):
                owner = "loader"
            managed = owner == "loader"
            enforce = str(
                getattr(package, "enforce", True)
            ).strip().casefold() not in {"0", "false", "no", "off"}
            if managed and selected_by_default:
                selected_defaults.append(membership_id)
            if managed and group is None and state == 0:
                required_defaults.append(membership_id)

            slug = package.modname
            version = package.version
            download = cls._download(
                package,
                repository_url,
                modtype,
                native_downloads,
            )
            if owner == "launcher" and modtype == "MOD" and download["format"] != "jar":
                raise BootstrapManifestError(
                    f"Launcher-owned mod {slug} requires a verified raw JAR MD5."
                )
            if state != 2 or grouped:
                side = getattr(package, "side", "BOTH")
                zip_mod = modtype == "MOD" and download["format"] == "solder_zip"
                if modtype == "PLUGIN" or (technic_native and (owner == "launcher" or zip_mod)):
                    destinations.add_archive(package, side, membership_id)
                elif download["format"] == "jar" and (
                    managed or (owner == "launcher" and getattr(package, "installed_jar_filename", None))
                ):
                    destinations.add(download["path"].removeprefix("mods/"), side, membership_id)
            package_dependencies = []
            for dependency in dependencies.get(
                getattr(package, "mod_id", None), []
            ):
                serialized_dependency = dict(dependency)
                resolved = packages_by_mod_id.get(dependency.get("id"))
                serialized_dependency.update(
                    {
                        "required": True,
                        "present": resolved is not None,
                        "membership_id": (
                            resolved.membership_id if resolved else None
                        ),
                        "version": (
                            resolved.version if resolved else None
                        ),
                    }
                )
                package_dependencies.append(serialized_dependency)
            serialized_packages.append(
                {
                    "id": package.id,
                    "membership_id": membership_id,
                    "name": slug,
                    "pretty_name": getattr(package, "pretty_name", slug),
                    "author": getattr(package, "author", None),
                    "description": getattr(package, "description", None),
                    "link": getattr(package, "link", None),
                    "version": version,
                    "minecraft": cls._optional_string(
                        getattr(package, "mcversion", None)
                    ),
                    "minecraft_versions": list(
                        getattr(package, "minecraft_versions", ())
                        or compatibility_values(
                            getattr(package, "mcversion", None)
                        )
                    ),
                    "modloader": cls._optional_string(
                        getattr(package, "modloader", None)
                    ),
                    "modloaders": list(
                        compatibility_values(
                            getattr(package, "modloader", None),
                            modloaders=True,
                        )
                    ),
                    "side": str(
                        getattr(package, "side", "BOTH") or "BOTH"
                    ).upper(),
                    "type": modtype,
                    "modtype": modtype,
                    "install_owner": owner,
                    "bootstrap_managed": managed,
                    "enforce": enforce,
                    "url": download["url"],
                    "md5": download["md5"],
                    "filesize": download["filesize"],
                    "download": download,
                    "optional": state == 1,
                    "selection": {
                        "state": state,
                        "state_name": state_name,
                        "group_id": group.id if group else None,
                        "group_key": group.name if group else None,
                        "selected_by_default": selected_by_default,
                        "sort_order": (
                            group_item["sort_order"] if group_item else 0
                        ),
                    },
                    "dependencies": package_dependencies,
                }
            )

        optional_mode_id = int(getattr(modpack, "optional_mode", 0) or 0)
        if optional_mode_id not in {0, 1}:
            raise BootstrapManifestError(
                "The modpack has an invalid optional mode."
            )
        manifest = {
            "schema": BOOTSTRAP_SCHEMA,
            "schema_version": BOOTSTRAP_SCHEMA_VERSION,
            "modpack": {
                "id": modpack.id,
                "slug": modpack.slug,
                "name": modpack.name,
            },
            "build": {
                "id": build.id,
                "version": build.version,
                "minecraft": build.minecraft,
                "modloader": cls._optional_string(
                    getattr(build, "modloader", None)
                ),
                "modloader_version": cls._optional_string(
                    getattr(build, "forge", None)
                ),
                "java": cls._optional_string(
                    getattr(build, "min_java", None)
                ),
                "java_runtime": cls._optional_string(
                    getattr(build, "java_runtime", None)
                ),
                "memory": getattr(build, "min_memory", 0),
            },
            "target": target,
            "source": source_mode,
            "update_policy": {
                "remove_unlisted_mod_files": bool(
                    getattr(modpack, "remove_unlisted_mod_files", False)
                ),
                "always_hash_files": bool(
                    getattr(modpack, "always_hash_files", False)
                ),
            },
            "optional_mode": {
                "id": optional_mode_id,
                "name": "advanced" if optional_mode_id == 1 else "basic",
            },
            "selection_policy": {
                "states": {
                    "0": "required",
                    "1": "optional",
                    "2": "excluded",
                },
                "ignored_modtypes": sorted(IGNORED_MODTYPES),
                "required_memberships": required_defaults,
                "default_memberships": selected_defaults,
            },
            "groups": serialized_groups,
            "packages": serialized_packages,
        }
        serialized = json.dumps(
            manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        manifest["manifest_hash"] = hashlib.sha256(serialized).hexdigest()
        return manifest

    @staticmethod
    def _selection_signature(manifest):
        """Return selection rules without build-local database identifiers."""
        groups = []
        for group in manifest["groups"]:
            groups.append(
                {
                    "key": group["key"],
                    "description": group["description"],
                    "selection_type": group["selection_type"],
                    "minimum": group["minimum"],
                    "maximum": group["maximum"],
                    "sort_order": group["sort_order"],
                    "choices": [
                        {
                            "slug": choice["slug"],
                            "state": choice["state"],
                            "selected_by_default": choice[
                                "selected_by_default"
                            ],
                            "sort_order": choice["sort_order"],
                        }
                        for choice in group["choices"]
                    ],
                }
            )
        packages = [
            {
                "name": package["name"],
                "bootstrap_managed": package["bootstrap_managed"],
                "dependencies": sorted(
                    (dependency["name"], dependency["required"], dependency["present"])
                    for dependency in package.get("dependencies", ())
                ),
                "state": package["selection"]["state"],
                "group_key": package["selection"]["group_key"],
                "selected_by_default": package["selection"][
                    "selected_by_default"
                ],
                "sort_order": package["selection"]["sort_order"],
            }
            for package in manifest["packages"]
        ]
        return {
            "optional_mode": manifest["optional_mode"],
            "groups": groups,
            "packages": packages,
        }

    @staticmethod
    def _install_signature(package):
        """Match the loader's receipt identity, ownership and repair policy."""
        download = package["download"]
        return (
            package["version"], (download["md5"] or "").lower(), download["format"],
            download.get("path"), download.get("extract_to"),
            package["install_owner"], package.get("enforce", True),
        )

    @classmethod
    def changes(cls, previous, current):
        previous_packages = {
            package["name"]: package for package in previous["packages"]
        }
        current_packages = {
            package["name"]: package for package in current["packages"]
        }
        added = [
            package
            for package in current["packages"]
            if package["name"] not in previous_packages
        ]
        removed = [
            package
            for package in previous["packages"]
            if package["name"] not in current_packages
        ]
        updated = []
        for package in current["packages"]:
            old = previous_packages.get(package["name"])
            if old and cls._install_signature(old) != cls._install_signature(package):
                updated.append({"from": old, "to": package})
        return {
            "from": previous["build"]["version"],
            "to": current["build"]["version"],
            "from_manifest_hash": previous["manifest_hash"],
            "added": added,
            "updated": updated,
            "removed": removed,
            "update_policy_changed": previous.get(
                "update_policy",
                {
                    "remove_unlisted_mod_files": False,
                    "always_hash_files": False,
                },
            )
            != current.get(
                "update_policy",
                {
                    "remove_unlisted_mod_files": False,
                    "always_hash_files": False,
                },
            ),
            "selection_changed": (
                cls._selection_signature(previous)
                != cls._selection_signature(current)
            ),
        }
