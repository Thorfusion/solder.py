"""Check known JAR install paths before sending a build to a launcher."""


class JarDestinations:
    def __init__(self, error, groups=(), *, reserve_loader=False):
        self.error = error
        self.paths = {}
        self.groups = {
            item.build_modversion_id: group
            for group in groups or ()
            for item in group.items
        }
        if reserve_loader:
            self.add("!solderpy-loader.jar")
            self.add("!relauncher.jar")

    def add(self, filename, side="BOTH", membership_id=None, *, directory="mods"):
        """Disjoint sides and mutually exclusive choices cannot collide."""
        group = self.groups.get(membership_id)
        side = str(side or "BOTH").upper()
        targets = (side,) if side in {"CLIENT", "SERVER"} else ("CLIENT", "SERVER")
        for target in targets:
            key = target, directory, filename.casefold()
            if key in self.paths and not (
                group is not None and group.is_single and self.paths[key] is group
            ):
                raise self.error(
                    f'Multiple files install to "{directory}/{filename}" on the {target.lower()}. '
                    "Choose a different installed JAR filename."
                )
            self.paths[key] = group

    def add_archive(self, package, side, membership_id=None):
        from .mod import Mod

        # A raw JAR's repository name tells us nothing about its path in a
        # legacy ZIP. Only compare paths observed when producing or reading it.
        path = getattr(package, "archive_jar_path", getattr(package, "installed_jar_filename", None))
        if path:
            self.add(path, side, membership_id, directory=Mod.jar_directory(getattr(package, "modtype", None)))

    def add_packages(self, packages):
        """Register the raw JARs delivered by a platform's downloader."""
        for package in packages:
            if not package.jar_ready:
                continue
            membership = package.membership_id
            if package.optional_state == 2 and membership not in self.groups:
                continue
            self.add(package.installed_jar_filename or package.jar_filename, package.side, membership)
