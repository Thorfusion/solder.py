# Distribution usage and format guide

solder.py keeps the Technic Solder API as its primary distribution interface,
but the same build can also be exported for SolderPy Modpack Loader, MCInstance Loader,
FileDirector, Packwiz, Modrinth, CurseForge, or Prism
Launcher. This guide covers both the management workflow and the files each
format receives.

## Choose an output

| Output | Use it for | Delivery |
| --- | --- | --- |
| CSV | Auditing a build or moving a simple mod list into another tool | Downloaded CSV |
| SolderPy Modpack Loader | Runtime installation from a local manifest or the bootstrap API, including basic and advanced optionals | Dedicated configuration ZIP, or Loader delivery through Modrinth, CurseForge, Prism, or Technic |
| Dedicated server | A small, updateable server installation backed by SolderPy Modpack Loader | Downloaded ZIP containing the bootstrap JARs and the build's server launcher JAR |
| MCInstance Loader (MCIL) | A self-contained MCIL pack with downloadable mods and bundled overrides | Downloaded `.mcinstance` archive |
| FileDirector | Installing individual files or Solder ZIPs with optional and side metadata | Downloaded config ZIP or hosted config |
| Packwiz | A standard Packwiz pack made from raw JAR-ready mods | Downloaded metadata ZIP or hosted metadata |
| Modrinth | A Modrinth `.mrpack`, with exact Modrinth files kept native | Downloaded `.mrpack` archive |
| CurseForge | A CurseForge pack that bootstraps SolderPy Modpack Loader, MCIL, or FileDirector | Downloaded CurseForge ZIP |
| Prism Launcher | A directly importable bootstrap or self-contained instance | Downloaded Prism instance ZIP |

The Technic API remains the right choice for Technic Launcher. Its builds still
include legacy `LAUNCHER` packages such as a Forge `bin/modpack.jar`; the newer
archive formats let their target launcher install the declared modloader
instead.

## Prepare solder.py

### Configure repository URLs

The exporters use these application settings:

| Setting | Purpose |
| --- | --- |
| `PUBLIC_REPO_LOCATION` | Public HTTP or HTTPS base URL from which players can download Solder ZIPs and raw JARs |
| `MD5_REPO_LOCATION` | Server-side repository path or URL used to inspect and hash existing packages; a local path is allowed |
| `APP_URL` | Public HTTP or HTTPS URL of solder.py, used by SolderPy Modpack Loader and in hosted FileDirector pointers |
| `CURSEFORGE_API_KEY` | CurseForge third-party API key used for automatic CurseForge file and downloader-version lookup; manually mapped version IDs do not use it |

`PUBLIC_REPO_LOCATION` and `MD5_REPO_LOCATION` deliberately serve different
purposes. A local filesystem path is useful for fast server-side hashing, but it
cannot be written into a client download manifest. In the recommended proxy
layout Caddy serves the public mod repository directly and reverse-proxies the
solder.py application, including `/packwiz/*` and `/filedirector/*`.

### Enable the formats

All distribution formats are disabled by default. Open **Settings > Env
Settings**, enable each required format, and select **Save distribution
settings**. SolderPy Modpack Loader, MCInstance Loader, Packwiz, FileDirector, Modpack
Director, Modrinth MRPack, CurseForge, and Prism Launcher have independent
switches.

These switches are stored in MySQL, not only in the management process. A
separate process started with `API_ONLY=True` therefore uses the same settings
and can serve Packwiz and FileDirector files without
exposing the management interface. Disabling a format does not remove raw-JAR hashes, integration
mappings, or other build data.

### Publish updates directly

Open **Settings > Publishing** and add either a Modrinth personal access token
with version-create permission or a CurseForge author API token. Tokens are
stored directly in MySQL, like the existing Technic credentials, and are never
displayed again. Protect database access and backups accordingly. Then map a
local modpack to an existing remote project ID or slug.

Publishing credentials and target mappings are scoped to the logged-in
solder.py user. Users who share management access to a modpack cannot see or
use each other's tokens; each user configures their own provider account and
target mapping.

An enabled mapping adds a **Publish** action to that modpack's Export window.
Choose the normal source, delivery, downloader, and Forge-version options,
then select a release type and enter a changelog. Publishing uses exactly the
same `.mrpack` or CurseForge ZIP renderer as the corresponding download button.
Both platforms always receive an included local manifest when SolderPy Modpack
Loader is selected. Publishing a patch regenerates the manifest from the build.
Successful and failed attempts are recorded. Because a Solder build can remain
live after publication, another upload of the same build becomes **Send patch**.
The generated archive and remote release use the next version in sequence, for
example `2.9.9-Patch-1` followed by `2.9.9-Patch-2`.

If the connection ends before the provider confirms the result, solder.py marks
the attempt **UNKNOWN** and keeps the duplicate lock. Check the remote project
first; the user who owns the publishing account can then use **Allow retry**
on the Publishing page if the version was not created.

`CURSEFORGE_API_KEY` remains separate: when configured, it reads public
CurseForge file metadata while building an archive. An archive made entirely
from manually entered file IDs does not use it. The stored CurseForge author
token is used only by an explicit upload action.

### Modrinth-CurseForge sync

Some bootstrap mods must be installed by the target launcher instead of being
downloaded after Minecraft starts. Open **Settings > Modrinth-CurseForge sync** to map
a Modrinth project to its equivalent numeric CurseForge project ID. Each
mapping also records whether the mod is client-only, server-only, or required
on both sides.

An enabled mapping is native in hybrid Modrinth and CurseForge archives:

- when the build contains the mapped Modrinth project, its exact selected
  Modrinth version is resolved; a standalone mapping uses the newest compatible
  Modrinth release;
- a Modrinth export adds the verified project file to `modrinth.index.json`;
- a manually entered CurseForge file ID on **Manage mod version** is used
  directly, without a Modrinth or CurseForge matching request;
- otherwise a CurseForge export queries compatible files at export time and
  matches the Modrinth release by SHA-1, then filename plus filesize, then the
  Modrinth version number in the CurseForge filename or display name;
- only manually entered project mappings and manually entered file IDs are
  stored. CurseForge API responses and automatically matched file IDs are not
  persisted;
- an export fails instead of silently using the newest CurseForge file when no
  match is found or a weaker match is ambiguous;
- **Override Solder API only** may be enabled for a mapping that must remain native
  even when **Solder API only** is selected; otherwise that source mode does not
  apply the mapping; and
- an existing Modrinth-integrated build package with the same project ID is
  removed from the fallback downloader list so it is not installed twice.

Packages in advanced optional groups stay with the selected downloader instead
of being installed by a native sync mapping. SolderPy Modpack Loader also keeps
basic optional packages under its control so users can decline them. Standalone
mappings that are not build packages remain native.

TX Loader is included as a built-in, client-only mapping between Modrinth
project `eh8us8FY` and CurseForge project `706505`. It is disabled by default.
Enable it only for packs that use TX Loader's early resource and asset loading
behavior. More mappings can be added without changing solder.py. A CurseForge
API key is needed for automatic matching, while a manually entered file ID for
the selected version bypasses that lookup. Downloader-version lookup can still
require the API key.

These mappings affect only generated Modrinth and CurseForge archives. They do
not add packages to a build and do not change the Technic-compatible API, so
they can also be used with builds migrated from Technic Solder.

Use **Export list** to download a versioned JSON copy of every mapping and its
enabled flags. **Import list** validates the complete file before changing the
database, updates matching Modrinth or CurseForge project IDs, adds new
mappings, and preserves built-in deletion protection. This file contains no
API key or other credential.

### Advanced optional delivery

In Basic mode, the **Optional** checkbox in the build editor directly controls
the legacy Technic optional state. In Advanced mode, select **List the mod in
advanced optional page** while adding a mod, or use the same checkbox in the
build table. Changes to the mode, group, Technic state, default and order
save automatically. Each entry has one Technic/basic state.
`0` is required, `1` is optional, and `2` is excluded. State `2` is never
returned to Technic, Packwiz, or the native MRPack file list. It remains
available to SolderPy Modpack Loader, FileDirector, or MCIL only when
assigned to an active group.

With SolderPy Modpack Loader configured for Technic, every listed mod is
**Optional** or **Excluded**, including mods listed before setup. Removing
an excluded mod from a group makes it optional. Uncheck it on the build
page to make it required again.

SolderPy Modpack Loader obtains all optional definitions and defaults from its
local manifest or the bootstrap API and presents them before mod discovery.
FileDirector renders independent choices as checkboxes and
exact-one named groups as radio choices. MCIL renders every named group as a separate menu,
using the saved group name, order, default selections, and min/max choice
rules. Basic mode ignores the saved advanced groups, and returning to Basic is
blocked until all excluded entries have been changed to required or optional.
While in Basic mode, the page lists only the build's existing legacy optional
entries (`optional = 1`), regardless of the saved advanced work list.

### SolderPy Modpack Loader in Technic Launcher

On the optionals page, configure Technic delivery before or after publishing.
Technic uses the settings once the build is published. Hidden modpacks work
by slug. For a private modpack or build, assign each player's Client UUID to
the modpack. In Technic's modpack options, enable **Send launcher client ID
to this pack's Solder server**. With **Web hosted (API)**, Loader 0.3.5 and
later read the ID automatically when the installed pack, path and cached
Solder URL match. Older loaders or clients missing Technic metadata can set
`clientId` locally in `config/solderpy-loader.json`. Keep the shared ZIP free
of client credentials.

Select a compatible Modrinth version (the default)
or choose **Thorfusion Maven** and click **Show versions**. Pick a specific
release to keep it pinned, or **Latest release** to resolve it each time you
rebuild the bootstrap ZIP. solder.py verifies both its JAR and required Relauncher JAR, then
writes one internal Solder ZIP containing both JARs and
`config/solderpy-loader.json`. This is a virtual API entry, not a mod in the
management library. **Web hosted (API)** is the default and follows edits to
the configured build. **Include in Technic bootstrap ZIP** freezes the client
manifest in that ZIP. After editing the build, click **Rebuild bootstrap ZIP**
to refresh the snapshot.

Choose **Technic Solder API** when configuring the build to let Technic install
the ungrouped state `0` required packages, its `LAUNCHER` package such as the
legacy `bin/modpack.jar`, and the `BOOTSTRAP` entry. SolderPy Modpack Loader uses
the selected manifest to handle optional content and advanced groups.
A required mod without a valid raw JAR MD5 also goes to the Loader. It checks
the Solder ZIP and tracks each extracted file, including multi-JAR bundles.
Technic omits that ZIP from its native file list.

Choose **SolderPy Modpack Loader** to retain the alternative behavior: Technic installs
only the `LAUNCHER` and `BOOTSTRAP` entries, while Loader obtains all other
packages from the selected manifest. Both choices avoid duplicate installs and use
the same advanced optional rules. Existing configured builds keep this Loader
mode until changed. Disabling SolderPy Modpack Loader exports restores
normal Technic Solder delivery. Private builds retain their configured
delivery mode for authorized clients.

Activating this delivery always disables the modpack's legacy Technic optional
shadow build (`enable_optionals = 0`). Both mechanisms otherwise advertise the
same optional content differently. Disabling Loader delivery does not turn the
legacy shadow build back on automatically; enable it manually if it is needed
again.

### Prepare the build

Before exporting:

1. Set the build's Minecraft version and modloader.
2. Set the modloader version when the selected format needs it. For old
   Technic builds, solder.py identifies a build with a Forge version as
   `FORGE` automatically.
3. Check each mod's side and optional status. These values are carried into
   formats that support them.
4. Publish the build for Technic delivery or web-hosted SolderPy Modpack Loader
   manifests. Assign client UUIDs for private access. Hosted Packwiz and
   FileDirector files require a non-private build.
   A user with modpack access can also export a local Loader snapshot of an
   unpublished build for testing.

Raw JARs give the best result. New JAR uploads store both the Solder ZIP MD5 and
the raw JAR MD5. For a legacy or imported Technic version, open its management
page and use **Create JAR**. Once a raw JAR hash is stored, the action becomes
**Verify JAR**. solder.py checks an existing raw JAR and records its missing
size, or verifies the existing ZIP and extracts
the single JAR under `mods/`, stores it under its canonical
`<slug>-<version>.jar` name, and records its MD5. It reads from the local
repository first and then falls back to `MD5_REPO_LOCATION`; configured S3 or
R2 storage is updated as well. For a `LAUNCHER` package, the one JAR may
instead be at the archive root or under `bin/`; the package remains a
`LAUNCHER` after extraction.

## Export a build

From a modpack's build list, select **Export** for the required build. From the
build editor, select **Export** beside **Update all mods**. Both open the same
export window. The external downloader version lists are loaded only when this
window is requested, so normal build management does not wait for provider
version lists.

The window contains a shared group of settings:

- **Download source — Solder API only** keeps ordinary build packages out of
  the platform's native file list. SolderPy Modpack Loader owns those packages
  and can offer a verified HTTPS override, saved Modrinth or
  direct Maven URL, then the Solder-hosted JAR as fallback. "API only" describes
  who manages the download, not a requirement to download every byte from
  `PUBLIC_REPO_LOCATION`.
- **Download source — Hybrid** combines native platform downloads for exact
  compatible mappings with downloader-managed delivery for the remaining
  packages. SolderPy Modpack Loader uses the same ordered URL choices for packages it
  owns in either mode.
- **Modloader version** temporarily overrides the exported Forge, NeoForge, or
  other loader version. It
  does not change the saved build.
- **Build export delivery — Include configuration and metadata in the archive**
  puts generated files in the downloaded ZIP. SolderPy Modpack Loader receives
  a local manifest containing the build snapshot and download choices.
- **Build export delivery — Use web-hosted configuration and metadata**
  produces a hosted Packwiz entry point, Director remote pointer, or SolderPy
  Modpack Loader bootstrap API configuration.
- **Hosted build** can pin the configuration to this build or follow the
  modpack's `latest` or `recommended` channel.

Formats use only the controls they support. CSV ignores the shared controls,
and MCInstance Loader always includes its configuration in the archive.
For SolderPy Modpack Loader, Modrinth and CurseForge archives and publications
always use **Include in archive**. The dedicated configuration ZIP, dedicated
server, Prism and Technic default to **Web hosted** and can also include a
local manifest. FileDirector and Packwiz default to Web hosted.
Local manifests pin the exported build; **Hosted build** only applies to
web-hosted configurations. Prism uses source and delivery when a
downloader supports them, and still uses a temporary modloader-version
override when one is entered. Modrinth and CurseForge also show a compatible
fallback downloader selector.

MCIL, FileDirector, and Packwiz write direct download URLs
into their generated files; they do not consult the SolderPy bootstrap API.
For those formats, Solder API only uses the Solder repository URLs and Hybrid
may use exact supported provider URLs. The broader API URL fallbacks above
apply specifically when SolderPy Modpack Loader handles a package.

Hybrid generation resolves exact platform mappings when the export is made.
The upstream filename, URL, hashes, and file size are validated at that time
and are not duplicated in `modversions`. If a native platform build was already
published and the Solder build changes, publishing sends the next numbered
patch. Local SolderPy Modpack Loader manifests require a new export or platform
patch after build changes, in both Hybrid and Solder API only modes. Its
web-hosted configuration follows the selected build channel automatically for
Loader-owned packages. Native Modrinth or CurseForge files remain tied to the
platform release and require a new export or patch when changed.

## CSV

**Export CSV** downloads a Technic-style build list with these columns:

```text
mod_name,mod_slug,version,md5,filesize
```

This export is always available to an authenticated user with access to the
modpack and does not require a distribution-format switch.

## SolderPy Modpack Loader

Enable **SolderPy Modpack Loader** to add **Export SolderPy Modpack Loader**, Technic delivery,
and the Modrinth, CurseForge, and Prism downloader selectors. The dedicated
export contains configuration only. The launcher-specific exports deliver the
Loader and Relauncher themselves. The registered projects are Modrinth
`5LpwENAj` and CurseForge `1702825`; its required Relauncher dependency is
Modrinth `zCFNaupz` or CurseForge `1491728`.

The Loader version list defaults to Modrinth when a compatible release is
available. Select **Maven (latest release)** to embed the verified Maven
JAR instead. CurseForge packs can also use a native CurseForge file. With a
Modrinth or Maven Loader in a CurseForge pack, Relauncher still needs a
compatible CurseForge file from its API or a manual file ID.

The Maven coordinate is `com.thorfusion:solderpy-loader`. solder.py verifies
the selected JAR against its published SHA-512 checksum. Browse artifacts
at [Thorfusion Maven](https://maven.thorfusion.com/). Downloads use
[the Maven file host](https://mavenfiles.thorfusion.com/). Modrinth and
CurseForge archives require the `file-only` classifier for that release.
Technic, Prism and dedicated servers use its universal JAR. For a Modrinth
Loader release that offers both JARs, solder.py selects the universal JAR for
web hosted delivery and the file-only JAR for included manifests. A release
with only a file-only JAR requires an included manifest.

When SolderPy Modpack Loader, MCInstance Loader, or FileDirector changes from
disabled to enabled, solder.py attempts to import the corresponding Modrinth
projects into the mod library. SolderPy Modpack Loader also attempts to import
Relauncher. They are stored as `BOOTSTRAP`, so they can hold imported upstream
versions and manual CurseForge file IDs without being treated as ordinary build
content. The operation is idempotent: existing linked projects are reused.
Distribution settings are saved before this best-effort import, so an
unavailable, private, or unpublished Modrinth project produces a warning but
does not discard the settings change. Unrelated settings saves do not retry
projects belonging to downloaders that were already enabled. Disable and
re-enable an affected downloader to retry its automatic import.

SolderPy Modpack Loader supports basic optionals and advanced independent or
exact-one groups from either a local manifest or the bootstrap API. Select
**Export SolderPy Modpack Loader** to download:

```text
config/solderpy-loader.json
config/solderpy-loader/client.json  (Include in archive)
config/solderpy-loader/server.json  (Include in archive)
config/relauncher/config.cfg  (when Minimum Java Version is set)
```

With **Web hosted**, the configuration contains the public `APP_URL`, modpack
slug, selected exact build, `latest`, or `recommended` channel, and the installation's public
manifest-verification key. The private key is generated once by writable
database repair, stored only in `solder_settings`, and never included in an
export or API response. Its target is `auto`, so
Relauncher selects the client or dedicated-server manifest at launch. Extract
the ZIP into an instance where SolderPy Modpack Loader and Relauncher are already
installed. A web-hosted build must be published and non-private. The bootstrap
API owns the complete package plan for this dedicated export: there is no outer
native platform file list. It honors the selected download source, defaulting
to Hybrid. Each raw JAR can try its verified override or saved Modrinth/Maven
URL before the Solder-hosted fallback in either mode.

With **Include in archive**, `manifestFile` points to
`config/solderpy-loader/{target}.json` inside the instance. The export includes
both `client.json` and `server.json`; `target=auto` selects the matching file
at launch. Each manifest keeps
the exported package versions, optional groups, dependencies, replacement
policy, and verified download URLs. The Loader does not contact the bootstrap
API. Trust comes from the installed archive, so the local configuration has no
API credentials or manifest-verification key. Package MD5 and size checks still
apply. Updating a live Solder build does not change an already exported local
manifest.

When the build has a **Minimum Java Version**, solder.py also writes a
Relauncher Java-major rule. For example, `1.8.0_422` produces
`java.versions = 8`. Relauncher then uses a matching system installation when
the launcher's current Java has the wrong major. The complete value remains in
the Solder and bootstrap APIs as the actual minimum requirement.

Relauncher 1.1.x only models acceptable Java majors and keeps the current JVM
when its major already matches. It therefore cannot yet prefer an installed
8u422 over a Mojang 8u51 runtime; that same-major upgrade requires Relauncher
to add a minimum patch and prefer-newest policy. solder.py does not emit
unsupported Relauncher keys because 1.1.x would treat them as JVM arguments.

### Dedicated server export

**Export Server** creates a small server archive instead of copying every mod
and configuration ZIP into the download. Choose the SolderPy Modpack Loader version in
the export window. The resulting archive contains:

```text
mods/!solderpy-loader.jar
mods/!relauncher.jar
config/solderpy-loader.json
config/solderpy-loader/manifest.json  (Include in archive)
config/relauncher/config.cfg  (when Minimum Java Version is set)
<launcher-slug>-<launcher-version>.jar
```

The loader configuration pins `target` to `server`, so it installs only the
build's `SERVER` and `BOTH` packages from the chosen local manifest or bootstrap
API and never opens the client optional-selection screen.

For automatic updates, select **Web hosted** and **Follow latest**. The
universal loader resolves the signed `latest` manifest at each server start
and updates managed mods, plugins, configs and other packages before discovery.
The server executable and bootstrap JARs stay at the exported versions.
**Include in archive** pins the pack to the exported snapshot.

Keep the exported Relauncher JAR beside the loader and start the server JAR
normally. For [Crucible dev-283](https://github.com/CrucibleMC/Crucible/releases/tag/staging-cd1de3d)
on Java 8, run `java -jar Crucible.jar nogui` using the exported filename.
On Java 21, use the release's `java9args.txt` with
`java "@java9args.txt" -jar Crucible.jar nogui` and include
[LWJGL3ify and UniMixins All](https://github.com/CrucibleMC/Crucible/commit/faf461294e67da33bd179fcc7298c2a03f5f40b1)
as required server mods. Java 8 works without those two mods. Check the
resolved build in the loader log and wait for the server's `Done` message.

The build must contain exactly one required mod version whose type is
`LAUNCHER (MODLOADER)` and whose side is `SERVER`. Its Solder package must have
a verified raw JAR and JAR MD5. The export verifies that artifact again before
putting it at the archive root. Client or `BOTH` launcher packages are not
substituted automatically, which prevents a Technic `modpack.jar` from being
mistaken for executable server software.

## MCInstance Loader

Enable **MCInstance Loader exports**, open a build's export window, and select
**Export MCIL**. solder.py produces the
[MCInstanceLoader 2.7 archive format](https://github.com/HRudyPlayZ/MCInstanceLoader/tree/1.7.10)
with a `.mcinstance` filename. `PUBLIC_REPO_LOCATION` is required because raw
JAR entries contain client-facing download URLs.

### Archive layout

```text
metadata.packconfig
resources.packconfig
optionals.packconfig
overrides/
client-overrides/
server-overrides/
```

`metadata.packconfig` declares the pack, Minecraft version, and modloader for a
standalone MCIL export. `resources.packconfig` contains the downloadable JARs,
including destination, side, optional status, URL, and verified MD5.
`optionals.packconfig` describes the client-visible optional choices. Advanced
named groups become separate MCIL menus; exact-one groups use a minimum and
maximum of one selection.

Solder packages map into the archive as follows:

| Solder package | MCIL result |
| --- | --- |
| `MOD` with a raw JAR MD5 | Downloadable resource in `mods/` |
| Required `MOD` without a raw JAR | Solder ZIP is verified and unpacked into an override directory |
| `CONFIG`, `RES`, or `NONE` | Solder ZIP is verified and unpacked into an override directory |
| `BOOTSTRAP` | Excluded; it represents the downloader rather than pack content |
| `LAUNCHER` | Excluded; its `bin/` content is specific to Technic Launcher |

`BOTH`, `CLIENT`, and `SERVER` packages are placed under `overrides/`,
`client-overrides/`, and `server-overrides/` respectively when their ZIP is
bundled. Archive paths are checked before extraction and duplicate destination
paths fail the export instead of silently overwriting a file.

An optional package must have a verified raw JAR because MCIL cannot toggle
the individual contents of a bundled Solder ZIP. MCIL 2.7 exposes optional
choices on the client, so an optional server-only package is also rejected.

The browser calculates upload hashes for immediate feedback, but the server
independently verifies the received Solder ZIP and extracted JAR before saving
the version. During export, legacy package ZIPs are checked against their
stored MD5 before they are unpacked.

In hybrid mode, an exact Modrinth-mapped JAR uses its validated Modrinth CDN
URL; every other resource uses Solder. When MCIL is embedded as the fallback in
a Modrinth or CurseForge archive, its `metadata.packconfig` omits the modloader
section because the outer launcher owns modloader installation. MCIL has no
FileDirector-style remote configuration, so its config is always included in
the exported archive.

Do not add the MCInstance Loader JAR itself as an ordinary Solder package for
these exports. Modrinth and CurseForge exports select a current compatible MCIL
release from the target platform API and bootstrap it as needed.

## FileDirector

Enable **FileDirector files**. A bundled export downloads a ZIP containing:

```text
config/mod-director/solder.bundle.json
```

A hosted export instead opens a small `.remote.json` configuration that points
at the generated bundle. Choose this build, `latest`, or `recommended` in the
export window. FileDirector 1.6 and newer support the hosted arrangement.

The main public bundle is:

```text
https://solder.example.com/filedirector/example-pack/latest/mods.bundle.json
```

Other available views are:

```text
https://solder.example.com/filedirector/example-pack/latest/required.bundle.json
https://solder.example.com/filedirector/example-pack/latest/optional.bundle.json
https://solder.example.com/filedirector/example-pack/latest/mods.remote.json
https://solder.example.com/filedirector/example-pack/latest/version.txt
```

Use `mods.bundle.json` for the complete build. The `required` and `optional`
bundles exist for clients that intentionally load those subsets; do not load
them alongside `mods.bundle.json`. `modrinth-fallback.bundle.json` is reserved
for generated MRPack archives and omits packages already installed natively by
Modrinth.

When a Modrinth or CurseForge export uses hosted FileDirector, keep the
generated pointer URL intact. It records the native projects the launcher
installs so FileDirector can skip them, including when `latest` or
`recommended` moves to a cloned build. Large lists use a short
`ownership_id` backed by the solder.py database.

Raw-JAR-ready mods are downloaded as JARs and checked with their stored JAR
MD5. Other ordinary Solder packages are downloaded as ZIPs, checked with their
ZIP MD5, extracted at the instance root, and deleted after extraction. Client
and server side metadata and optional selection are preserved; basic optional
files default to not selected. Advanced independent choices use FileDirector's
standalone checkbox key, while exact-one choices share their group name and
    become radio buttons. `BOOTSTRAP` and `LAUNCHER` packages are excluded.

For hybrid public files, add `?source=hybrid`, for example:

```text
https://solder.example.com/filedirector/example-pack/latest/mods.remote.json?source=hybrid
```

See FileDirector's upstream documentation for
[bundle configs](https://github.com/TerraFirmaCraft-The-Final-Frontier/FileDirector/wiki/Config-Type:-Bundle),
[remote configs](https://github.com/TerraFirmaCraft-The-Final-Frontier/FileDirector/wiki/Config-Type:-Remote),
and [remote modpack versions](https://github.com/TerraFirmaCraft-The-Final-Frontier/FileDirector/wiki/Modpack).

## Packwiz

Enable **Packwiz files**. A bundled export contains:

```text
pack.toml
index.toml
mods/{solder-mod-slug}.pw.toml
```

A hosted export opens the `pack.toml` entry point. Exact build versions,
`latest`, and `recommended` are supported:

```text
https://solder.example.com/packwiz/example-pack/1.0/pack.toml
https://solder.example.com/packwiz/example-pack/latest/pack.toml
https://solder.example.com/packwiz/example-pack/recommended/pack.toml
```

Channel entry points redirect to the resolved exact build so `pack.toml`,
`index.toml`, and every `.pw.toml` stay on one version while Packwiz verifies
their SHA-256 metadata hashes. Hybrid mode has `hybrid` in the path:

```text
https://solder.example.com/packwiz/example-pack/latest/hybrid/pack.toml
```

The downloaded JAR itself uses the MD5 already verified by solder.py. Side and
optional metadata are retained, with optional mods disabled by default. The
build must have a supported modloader and its version must be set.

Packwiz cannot extract a Solder package ZIP through its standard metadata
format. The generated index therefore includes only `MOD` packages with a
stored raw JAR MD5. `CONFIG`, `RES`, `NONE`, legacy mods without a raw JAR,
`BOOTSTRAP`, and `LAUNCHER` remain in the Technic build but are omitted from the
Packwiz view. Public responses report the omitted count in
`X-Solder-Excluded-Packages`. Convert an eligible legacy mod from its management
page with **Create JAR**; maintain configuration overrides in the Packwiz pack
separately.

See the upstream [Packwiz pack format reference](https://packwiz.infra.link/reference/pack-format/pack-toml/)
and [packwiz-installer guide](https://packwiz.infra.link/tutorials/installing/packwiz-installer/)
for client setup.

## Modrinth MRPack

Enable **Modrinth MRPack exports** and select **Export Modrinth**. The result is
a `.mrpack` containing `modrinth.index.json` and, when required, fallback
downloader configuration under `overrides/`.

In hybrid mode, exact Modrinth versions become native MRPack entries using the
original CDN URL, filename, size, SHA-1, and SHA-512. Manual, Maven, legacy,
configuration, and resource packages are delivered through the selected
downloader. A no-downloader export is allowed only when every actual package is
an exact compatible Modrinth version.

In Solder API only mode, the MRPack bootstraps the selected downloader without
putting ordinary build packages in its native Modrinth file list. With
SolderPy Modpack Loader, its local manifest assigns it all those packages and provides
override, saved Modrinth/Maven, and Solder fallback URLs. MCIL and
FileDirector instead use Solder repository URLs in their generated configs.

The downloader selector queries Modrinth for SolderPy Modpack Loader, MCInstance
Loader, and FileDirector releases compatible with the build's Minecraft
version and modloader. The newest
result is marked recommended, and the selected ID is resolved again during
export. Selecting a Maven Loader embeds its verified file-only JAR under
`overrides/mods/` and leaves Relauncher as a native Modrinth download.

SolderPy Modpack Loader always includes
`config/solderpy-loader/client.json` and `server.json` under `overrides/`, in both source modes
and when publishing directly. Its configuration uses `manifestFile`, and
changes require a new MRPack or published patch. In hybrid mode, the local
manifest records the files installed natively by the
MRPack so the Loader does not install them twice.
FileDirector may use a bundled config or a hosted pointer. Hosted delivery
requires a published, non-private build and can follow this build, `latest`, or
`recommended`. MCIL configuration is always bundled.

## CurseForge pack

Enable **CurseForge exports** and select **Export CurseForge** from a compatible
Forge build. The ZIP contains
`manifest.json` and `overrides/`. A Modrinth or Maven SolderPy Modpack Loader
release is included as a verified file-only JAR under `overrides/mods/`.
Selecting a native CurseForge downloader adds it to the manifest's `files`
array. The array also contains its native dependencies and matching sync
overrides.

With `CURSEFORGE_API_KEY`, the selector loads compatible files from the official
CurseForge API. During export, solder.py verifies that the selected file still
belongs to the expected project and supports the build's Minecraft version. The
API key is sent only to `https://api.curseforge.com/v1` and is never written
into the archive.

An API-free export is also possible. Import the selected downloader and each of
its required dependencies as Modrinth mods, configure their
Modrinth-CurseForge project mappings, and enter the exact CurseForge file ID on
each **Manage mod version** page. Do the same for every synced build mod that
should be native. The export selector then uses only compatible imported
versions with manual IDs. It never turns a file ID learned from the CurseForge
API into a stored manual value. Manual IDs are trusted as entered, so confirm
that each ID belongs to the mapped CurseForge project and exact local version.

In Solder API only mode, no ordinary build package is native to the CurseForge
manifest; the selected downloader handles them. SolderPy Modpack Loader obtains their
download choices from its local manifest, including verified overrides, saved
Modrinth/Maven URLs, and Solder fallbacks. MCIL and FileDirector direct configs
use Solder repository URLs in this mode. In hybrid mode, exact
Modrinth-mapped versions use their validated Modrinth CDN URLs inside the
selected downloader configuration, while manual, Maven, legacy,
configuration, and resource packages continue to use Solder in those direct
configs.
Ordinary Modrinth project mappings are not guessed or translated into
CurseForge IDs. Only explicit mappings under **Settings > Modrinth-CurseForge sync**
are installed natively on both platforms.

SolderPy Modpack Loader always uses a local manifest under `overrides/`,
including when publishing directly. Local snapshots support both source modes
without a bootstrap API request and require a new export or published patch
after build changes. The manifest records native CurseForge files so the
Loader can skip files already installed by the launcher.
FileDirector configuration can be included in the archive or hosted by
solder.py and pinned to this build, `latest`, or `recommended`. MCIL
configuration is always included.

## Prism Launcher instance

Enable **Prism Launcher instance exports** and select **Export Prism**. Choose
a compatible SolderPy Modpack Loader, MCInstance Loader, or FileDirector release to
create a lightweight bootstrap, or choose **Self-contained archive** when no
downloader can be used. Prism Launcher and compatible MultiMC importers can open either ZIP
directly. Every export contains:

```text
instance.cfg
mmc-pack.json
.minecraft/
```

`mmc-pack.json` uses format version 1 and declares Minecraft plus the saved
Forge, NeoForge, Fabric, Quilt, or LiteLoader component. The saved build loader
version is used; a Minecraft prefix such as `1.7.10-` is removed where Prism's
component metadata expects the loader-only version. `LAUNCHER` and `BOOTSTRAP`
packages are omitted because Prism installs the declared loader itself.

### SolderPy Modpack Loader, MCIL, or FileDirector bootstrap

When the export window opens, solder.py lists compatible Modrinth releases
and offers **Maven (latest release)** for SolderPy Modpack Loader. During export it
verifies the chosen downloader JAR against its provider metadata and includes
it and required bootstrap dependencies under `.minecraft/mods/`.

SolderPy Modpack Loader receives `config/solderpy-loader.json` and either a local
manifest or bootstrap API configuration, according to **Build export delivery**.
It supports Solder API only or hybrid delivery. Prism itself
does not own the mod files, so SolderPy Modpack Loader manages the complete selected
build in either mode. MCIL receives its normal
`pack.mcinstance` beneath
`.minecraft/config/mcinstanceloader/`. Its configuration is always included
and can preserve MCIL advanced optional menus. Required legacy/configuration
ZIP contents that MCIL must bundle can still increase the archive size.

FileDirector receives either a bundled config beneath
`.minecraft/config/mod-director/` or a small hosted pointer. Hosted delivery
requires a published, non-private build and can pin this build or follow the
`latest` or `recommended` channel. FileDirector keeps the Prism archive small
because package ZIPs and JARs are downloaded after the instance starts.

MCIL and FileDirector support **Solder API only** and **Hybrid**. Hybrid uses validated
Modrinth CDN URLs for exact mapped versions and Solder URLs for everything
else; Solder API only uses Solder URLs in their direct configs. SolderPy Modpack Loader
instead uses the same ordered URL choices in its local manifest or bootstrap
API response. The
selectors only offer downloader families enabled in Settings and
versions compatible with the build. The built-in MCIL and FileDirector
projects currently provide Forge releases; use Self-contained for other
loaders or unsupported Minecraft versions.

### Self-contained fallback

Every selected client or both-sides Solder ZIP is read from the local
repository when possible, checked against its stored MD5, and safely unpacked
under `.minecraft/`. Server-only packages are omitted. Required ungrouped
packages are included, basic optional packages are left out, and packages in
advanced groups follow each group's saved default selection. This is one
concrete selection and does not present an optional-mod chooser after import.
Unsafe paths, symbolic links, oversized packages, checksum failures, and two
packages targeting the same file fail the export.

The self-contained ZIP contains the actual build files and does not require
MCIL, FileDirector, Packwiz, or a public hosted configuration after download.
If a package is not present in the local repository, solder.py falls back to
its configured public Solder repository while creating the export.

## Modloader ownership

New distribution exports do not copy Forge, Fabric, NeoForge, Quilt, or
LiteLoader binaries from a `LAUNCHER` package. MRPack declares the loader in
`dependencies`; a CurseForge pack declares Forge in `minecraft.modLoaders`;
Prism uses components in `mmc-pack.json`; and Packwiz and standalone MCIL
declare the saved or temporarily overridden loader version in their own
metadata. The target launcher installs it.

This does not change Technic compatibility. The normal Technic read API still
returns its legacy `forge` value, additive `modloader` metadata, and selected
`LAUNCHER` packages such as a legacy Solder ZIP containing `bin/modpack.jar`.

## Public routes and API-only mode

Packwiz and FileDirector routes are read-only and are available in
`API_ONLY=True` mode. Public routes expose only published builds. Hidden
modpacks remain directly addressable by slug, matching the Technic read API;
private or unpublished builds return `404`.

MCIL, CSV, MRPack, CurseForge, and Prism archives are authenticated
management-side downloads rather than permanent public archive URLs. An
MRPack or CurseForge archive may still contain a public Director pointer
served by an API-only process.

Generated Packwiz and FileDirector responses include a SHA-256 `ETag` and
`Cache-Control: public, no-cache`. Clients and reverse proxies can revalidate
metadata without keeping a stale channel result. JAR and Solder ZIP integrity
continues to use the stored MD5; SHA-256 here identifies generated manifest
content, not package artifacts.

## Troubleshooting

- **The export button is missing:** enable that format under **Settings > Env
  Settings**.
- **A hosted export is rejected:** publish the build and make it non-private.
- **A client receives a local path:** set `PUBLIC_REPO_LOCATION` to the public
  repository URL; keep local paths in `MD5_REPO_LOCATION` only.
- **A SolderPy Modpack Loader or Director pointer has the wrong hostname:** set
  `APP_URL` to the public solder.py URL.
- **A mod is absent from Packwiz:** it needs a stored raw JAR MD5. Open the mod
  version's management page and use **Create JAR** for a compatible legacy
  Solder ZIP.
- **An MCIL optional fails:** optional entries must be raw JARs, and MCIL 2.7
  cannot represent a server-only optional choice.
- **No MRPack or CurseForge downloader versions appear:** enable at least one
  compatible downloader. CurseForge also requires its API key.
