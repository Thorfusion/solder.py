# Mod and modpack management guide

This guide covers the normal solder.py management workflow: create or import a
mod, add compatible versions, create a modpack build, select its contents, and
publish or export it.

## The data model

The three main levels are:

```text
Mod
└── Mod version
    └── Selected in a modpack build
```

A **mod** stores identity and behavior shared by all versions: name, slug,
author, side, type, link, and private notes. A **mod version** stores the Solder
ZIP, hashes, Minecraft version, and modloader compatibility. A **build** selects
one version of each mod and decides whether that selection is optional.

Keeping optional status on the build membership is intentional: the same mod
can be required in one pack and optional in another.

## Add a mod manually

Open **New Mod** and complete these fields:

| Field | Meaning |
| --- | --- |
| Mod Name | Human-readable name shown in management pages and extended API metadata |
| Mod Slug | Repository and API identifier, generated from the name |
| Author | Mod or package author |
| Description | Short public description |
| Mod Website | Public project or documentation link |
| Side | Whether the package belongs on the client, server, or both |
| Type | What kind of Solder package this is |
| Enforce package files on every launch | Mod-wide SolderPy Modpack Loader policy. Enabled verifies and repairs the installed files on every launch. Disabled allows users or mods to change them while the package is unchanged; a package update still installs normally and resets its managed files. Other downloaders ignore it. |
| Notes (private) | Administrator-only notes; never returned by the read API |

The slug becomes part of every repository filename and URL. Avoid changing it
after versions have been published unless the corresponding repository files
are moved as well.

### Side

| Side | Behavior |
| --- | --- |
| `CLIENT` | Included in client manifests and excluded from server manifests |
| `SERVER` | Included in server manifests and excluded from client manifests |
| `BOTH` | Included for both targets |

The normal Technic build remains available through its compatible default API
view. Side becomes especially important for server manifests and newer export
formats.

### Mod types

| Type | Use |
| --- | --- |
| `MOD` | An ordinary runtime mod. JAR uploads are packaged under `mods/` and can retain a separately hashed raw JAR for newer exporters. |
| `PLUGIN` | A server-only JAR installed under `plugins/`. Add it manually or import it from Modrinth. |
| `LAUNCHER (MODLOADER)` | A legacy Technic launcher/bootstrap package, commonly the package containing `bin/modpack.jar`. It remains in Technic builds but is excluded from formats whose launcher installs the loader. |
| `RESOURCE PACK` / `RES` | A package primarily containing resource files. |
| `CONFIG` | A package primarily containing configuration or other instance overrides. |
| `BOOTSTRAP` | An initial downloader/bootstrap package installed by the launcher and excluded from downloader-managed content. This replaces the old product-specific `MCIL` type. |
| `NONE` | A general Solder package with no more specific type. |

For normal Solder ZIPs, the paths inside the archive still decide where files
are extracted. Selecting `CONFIG`, `RES`, or `NONE` does not rearrange a badly
structured ZIP. Mod type supplies API and export semantics.

JAR detection normally sets the type to `MOD`. It preserves `PLUGIN`,
`BOOTSTRAP` and `LAUNCHER` when uploading or verifying a JAR.

The **Enforce package files on every launch** choice belongs to the mod, not an
individual version, and only SolderPy Modpack Loader uses it. It is enabled by
default and is returned for every JAR or ZIP version in the dedicated
bootstrap API. Clear it only when users or mods may change the installed files
between package updates. While the version, artifact MD5, and install target
remain unchanged, the Loader then skips inspection and repair for that
package. A new or updated package is still installed normally and resets its
managed files. The installed Loader must implement the API field before this
exception changes its launch behavior.

## Add versions manually

Open the mod from **Mod Library** and add a version. A normal JAR upload is the
preferred path: solder.py validates the JAR, gives it a canonical filename,
wraps it in the normal Solder ZIP, and stores MD5 values for both artifacts.
Those raw-JAR details allow MCIL, FileDirector, and Packwiz to install the JAR
without extracting a Solder ZIP.

Set compatibility deliberately:

- **Minecraft versions** accepts one value or a comma-separated set such as
  `1.20.1,1.20.2`. Blank is universal.
- **Modloaders** lets you select one or more loader families. No selection is
  loader-agnostic; the database and API store multiple values canonically as
  `FORGE,NEOFORGE`.

A build offers versions whose Minecraft and modloader values match the build,
plus universal values. Required dependencies use the same rules.

For an old Technic Solder version that contains one JAR under `mods/` but has no
raw JAR hash, open **Manage** and select **Create JAR**. solder.py verifies the
existing ZIP, extracts and stores the JAR, and leaves the original version and
ZIP in place. The same button is shown as **Verify JAR** after a hash is stored.

## Add a server plugin

1. Open **Mod Library → Plugins → New plugin**. The form selects `PLUGIN`
   and the side is always `SERVER`.
2. Save the entry, choose **Select**, and upload its JAR. Enter the Minecraft
   version and plugin version. The ZIP installs the JAR under `plugins/`.
3. Add the version to the build as usual. Only server manifests include it.
   Check that your server software supports the plugin's platform.

Changing the type leaves previously stored ZIPs untouched. For managed
updates, use [Modrinth plugins](integrations.md#modrinth-plugins).

## Link or import mods

### Modrinth

Open **Modrinth → Mods**, search, and select **Add mod**. Adding a project stores
its identity and metadata but does not download every release. Compatible
versions appear when the mod is selected in a build. The chosen release is then
downloaded, hash-checked, validated as a JAR, and packaged in the Solder
repository.

Required dependencies declared by that Modrinth release are imported
recursively at the same time and added to the local mod's dependency list.
Pinned dependency versions are honored; project-only requirements use the
newest compatible version. Because Solder dependencies apply to the whole mod
rather than one version, imported relationships remain until an administrator
removes them.

If a manual mod already has the same slug, the import links that mod to the
Modrinth project. For different slugs, open the existing `MOD` entry and use
**Link Modrinth** with the upstream URL, slug, or project ID.

Both methods set **Side** from Modrinth when linking. They keep the local slug,
descriptions, versions, build selections, and files. You can edit **Side**
afterward. Importing the project again leaves the linked mod unchanged.

### GitHub config repositories

Create or open a `CONFIG` entry, then use **Link GitHub** with a public
repository URL. Manually synchronize a branch, tag, or commit by supplying an
explicit version, or synchronize the newest repository tag. Tagged versions
also appear lazily in the build version selector and participate in **Update
all mods**. GitHub links are rejected for every mod type except `CONFIG`.

Repository metadata is excluded from the generated package, while instance
files and pinned GitHub submodules retain their repository-relative paths. The
result is an ordinary versioned CONFIG ZIP with a Solder MD5, so Technic uses
it like a manually registered config package.

### Maven

Open **Maven**, add a repository, then configure an artifact with its group ID,
artifact ID, optional classifier, and extension. The slug uses the mod name.
Select **Append repository name to slug** to distinguish two mods with the
same name. The repository badge is shown either way. To keep an existing
mod's slug and files, open the mod and choose **Link Maven artifact**.
You can [combine Maven and Modrinth](integrations.md#using-maven-and-modrinth-together)
by assigning different Minecraft versions to each Maven artifact.

Minecraft mapping determines which upstream releases are offered:

- **Contained in Maven version** parses the configured part of a version such
  as `1.7.10-9.10.48`.
- **Always one Minecraft version** assigns all releases to one administrator-
  selected Minecraft version.
- **Manual per version** requires an administrator to enable and map each
  release.

See the [integration guide](integrations.md) for repository configuration,
checksums, refresh behavior, and manifest import/export.

### Provider labels

The green **Modrinth** badge, **GitHub** badge, and Maven repository badge identify how future
versions are managed. They are not mod types and do not change the Solder slug
or the already materialized versions. A provider version selected for a build
is still stored as a normal Solder version so Technic Launcher can use it.

## Dependencies

On a mod's version page, search the dependency dropdown and add every mod that
must be present when this mod is used. Dependencies are attached to the mod,
then resolved to the newest compatible version for the target build.

When adding the parent mod, solder.py also adds missing transitive dependencies.
It does not replace a dependency version that is already in the build. Circular
relationships and versions that have no compatible dependency are rejected.

## Create and configure a modpack

Create a modpack from **Modpacks**, then create its first build. Important
build fields are:

| Field | Meaning |
| --- | --- |
| Build number | Version visible to launchers, such as `1.0.0` |
| Minecraft version | Compatibility target for selected mod versions |
| Modloader | Loader family used to filter versions and generate exports |
| Modloader version | Exact loader version; the legacy database column is still named `forge` |
| Clone build | Copies another build's selected versions into the new build |
| Minimum Java Version | Free-form minimum such as `1.8.0_51` |
| Mojang Java Runtime | Launcher runtime override; leave automatic unless a specific Mojang runtime component is required |
| Minimum Memory | Launcher memory requirement in MiB; zero disables it |
| Publish | Makes the build available to API clients |
| Private | Restricts unauthenticated/public access |

After creating builds, choose one **Recommended** and one **Latest** version.
Mark the build currently being maintained so upload pages and dashboard actions
can target it quickly. Pin the modpack if it should remain in the navigation.

Enable optional and server capabilities on the modpack only when clients will
use those shadow manifests.

## Manage a build

Open **Manage** beside a build.

1. Search the mod dropdown and select a mod.
2. Select a compatible local or provider version.
3. In Basic mode, select **Optional** to use the legacy Technic optional
   behavior. In Advanced mode, select **List the mod in advanced optional
   page** if it needs advanced delivery choices.
4. Select **Add Mod**. Required dependencies are added automatically.

For a provider-managed mod, merely opening the version selector reads upstream
metadata. The JAR is materialized only after a version is selected. Existing
materialized versions are reused.

**Check for updates** performs a read-only check of compatible stored versions
and the configured Modrinth, Maven, or GitHub provider. A green down arrow to
the left of a selected version marks an available update; its tooltip shows the
new version. No provider file is imported and the build is not changed.

**Update all mods** uses the same check and takes the first compatible release
with a higher version number in the existing list order. A later upload of an
older release is skipped. Use the version dropdown for downgrades or custom
versions that solder.py cannot compare.

Use the build table to change a single selected version or remove a mod. Its
checkbox follows the modpack's optional mode: in Basic mode it directly changes
the legacy required/optional state, while in Advanced mode it controls which
mods are listed on the advanced-optionals page. A mod type badge identifies the
package role; a separate green
Modrinth or Maven-repository badge identifies the source integration.

### Basic and advanced optionals

Every modpack starts in **Basic** optional mode. Its build memberships use the
normal Technic behavior: required entries are always delivered and optional
entries are delivered only by the optional manifest. In Basic mode, the
**Advanced optionals** page lists those existing legacy optional entries and
ignores the separate advanced work list. Switch the modpack to Advanced when
the pack needs mutually exclusive choices or files that a modern downloader
may offer but Technic must not install.

Advanced mode gives every build membership one Technic/basic state:

| Stored value | State | Technic/basic result |
| --- | --- | --- |
| `0` | Required | Included in the normal build |
| `1` | Optional | Included only when optional packages are requested |
| `2` | Excluded | Never included in a Technic/basic manifest |

Create a named group, choose **Independent checkboxes** or **Choose exactly
one**, and assign build entries to it. Group names become MCIL menu titles and
exact-one FileDirector group labels. An exact-one group always retains one
default choice. An excluded entry must belong to a group so it cannot silently
become unreachable.

Each change saves automatically. With SolderPy Modpack Loader configured for
Technic, listing a required mod makes it optional. Technic skips the download
so the Loader can offer the player a choice. Uncheck the mod in the build
editor to make it required again.
If the manifest is bundled, click **Rebuild bootstrap ZIP** after your edits.

FileDirector and MCIL consume these advanced groups. Packwiz and the native
Modrinth index retain their basic optional model; an MRPack using FileDirector
or MCIL can still carry grouped fallback packages through that downloader.
Switching a modpack back to Basic is blocked while any membership is Excluded.

For a build used by Technic Launcher, enable **SolderPy Modpack Loader** in
Settings, open **Advanced optionals**, and configure **Technic launcher
delivery**. solder.py downloads and verifies SolderPy Modpack Loader and Relauncher,
then adds one internal `BOOTSTRAP` package to that build's Technic manifest.
Technic still installs its `LAUNCHER` package; SolderPy Modpack Loader supplies all
other files and applies either the basic or advanced optional rules through the
bootstrap API. If the setting or public build becomes unavailable, solder.py
safely falls back to the normal manifest.

## Publish, test, and promote

A practical release flow is:

1. Clone the currently recommended build.
2. Add or update versions in the clone.
3. Keep it private or unpublished while testing.
4. Verify the exact Technic API build and repository downloads.
5. Publish the build.
6. Move **Latest** first if desired, then **Recommended** after validation.
7. Generate and review the changelog between the old and new builds.

For alternative launchers, select **Export** from the build list or the build
editor. Choose Solder API only or hybrid downloads and then
choose whether supported metadata is included in the archive or served from
solder.py. Hybrid lets the platform install supported files natively while
the selected downloader handles the remainder. Solder API only leaves ordinary
build packages to the downloader. When that is SolderPy Modpack Loader, its API can
still supply override, Modrinth/Maven, and Solder download URLs. See the
[distribution guide](distribution-formats.md) for exact format behavior.

### Mod folder cleanup during updates

The **Clean mods** checkbox on the modpack library controls what SolderPy
Modpack Loader does with extra files in the instance's `mods/` directory when
the installed build changes:

- Unchecked is the default and keeps unlisted mod files.
- Checked removes files that are not part of the new resolved build and
  optional selections.

Strict cleanup applies only to SolderPy Modpack Loader. It does not clean
configs or resource packs, and the Loader, runtime, and launcher-provided
modloader files are preserved. Enable it only for controlled instances where
user-added files in `mods/` should be removed during pack updates.

## Delete with care

Removing a mod from a build only removes that build membership. In the mod
library, **Delete** removes a version from every build that uses it. **Delete Mod**
removes all its versions, dependencies and integration settings.

By default, deleting a mod or version also removes its matching ZIP and JAR
files from the local `mods/` folder and configured S3/R2 bucket. Uncheck
**Also delete ZIP and JAR files** to keep the files. Files still used by
another version are kept. Reimporting a provider release can reuse retained
files when the JAR bytes, archive contents and install paths match.

Bucket cleanup requires permission to read object metadata (`HeadObject`)
and delete files (`DeleteObject`). The provider must support conditional
deletion with `If-Match`. If an object's ETag changes during cleanup,
solder.py keeps the replacement.

If storage cleanup fails, the library deletion still takes effect and the
server log identifies the failed files.
