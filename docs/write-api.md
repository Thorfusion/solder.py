# solder.py write API reference

The write API follows the current Technic Solder route layout and is extended
with solder.py's modloader, server, optional, dependency, Modrinth, Maven and
MCInstanceLoader fields. It is intended for the trusted management deployment,
not the public launcher-facing API instance.

## Enable and authenticate

Writes are disabled by default. Enable them with:

```ini
WRITE_API=True
```

After logging into the management interface, open **Settings → API Tokens** and
create the first token. Send it on every request to these routes, including GET.

```http
Authorization: Bearer 12|TOKEN_SECRET
Content-Type: application/json
```

Only a SHA-256 digest is stored. The plaintext token is displayed once. A token
inherits its user's permissions and per-modpack access; it does not bypass
either. The token table and token format are compatible with current Technic
Solder personal-access tokens.

Tokens may also manage the authenticated user's own tokens:

| Method | Route | Action |
| --- | --- | --- |
| `GET` | `/api/token` | List tokens without their secrets. |
| `POST` | `/api/token` | Create a token using `{"name":"CI"}`. |
| `DELETE` | `/api/token/{id}` | Revoke one of the user's tokens. |

## Technic-compatible routes

| Method | Route | Permission | Action |
| --- | --- | --- | --- |
| `POST` | `/api/modpack` | `modpacks_create` | Create a modpack. |
| `POST` | `/api/modpack/{slug}/clone` | create + source manage/access | Clone a modpack and its builds. |
| `PUT` | `/api/modpack/{slug}` | `modpacks_manage` + access | Update a modpack. |
| `DELETE` | `/api/modpack/{slug}` | `modpacks_delete` + access | Delete a modpack and its builds. |
| `POST` | `/api/modpack/{slug}/build` | `modpacks_manage` + access | Create or clone a build. |
| `PUT` | `/api/modpack/{slug}/{version}` | `modpacks_manage` + access | Update a build. |
| `DELETE` | `/api/modpack/{slug}/{version}` | `modpacks_manage` + access | Delete a build. |
| `GET`, `POST` | `/api/modpack/{slug}/{version}/updates` | `modpacks_manage` + `mods_manage` + access | Check, preview or apply build updates. |
| `POST` | `/api/modpack/{slug}/{version}/mod` | `modpacks_manage` + access | Add a mod version. |
| `PUT` | `/api/modpack/{slug}/{version}/mod/{modSlug}` | `modpacks_manage` + access | Change its version or optional state. |
| `DELETE` | `/api/modpack/{slug}/{version}/mod/{modSlug}` | `modpacks_manage` + access | Remove a mod. |
| `POST` | `/api/mod` | `mods_create` | Create a mod. |
| `PUT` | `/api/mod/{slug}` | `mods_manage` | Update a mod. |
| `DELETE` | `/api/mod/{slug}` | `mods_delete` | Delete a mod and its versions. |
| `POST` | `/api/mod/{slug}/version` | `mods_manage` | Create a mod version. |
| `PUT` | `/api/mod/{slug}/{version}` | `mods_manage` | Update a mod version. |
| `DELETE` | `/api/mod/{slug}/{version}` | `mods_manage` + `mods_delete` for files | Delete an unused mod version. |
| `POST` | `/api/client` | `solder_clients` | Create a launcher client. |
| `PUT` | `/api/client/{uuid}` | `solder_clients` | Update its name or replace its modpack IDs. |
| `DELETE` | `/api/client/{uuid}` | `solder_clients` | Delete a client. |
| `POST` | `/api/minecraft/refresh` | authenticated | Compatibility no-op; solder.py uses free-form version fields. |

`DELETE /api/mod/{slug}` and `DELETE /api/mod/{slug}/{version}` remove matching
ZIP and JAR files from the local repository and configured S3/R2 bucket by
default. Append `?delete_files=false` to keep the files. Tokens with only
`mods_manage` must specify this option to delete an unused version. A successful
response includes a `warning` if another version still uses the files or
storage cleanup failed after the database deletion. If multiple rows match
a version, the API returns `409`. Select the exact row in management.

Create-build requests require `version` and `minecraft`. They may include
`forge`, `modloader`, `is_published`, `private`, `min_java`, `java_runtime`,
`min_memory`, `clone_from`, and `clone_from_modpack`. `min_java` is a free-form
string and accepts complete versions such as `1.8.0_51`. `java_runtime` is an
optional Mojang component override: `jre-legacy`, `java-runtime-alpha`,
`java-runtime-beta`, `java-runtime-gamma`, `java-runtime-delta`, or
`java-runtime-epsilon`. Omit it or send `null`/an empty string for automatic
selection. Unsupported component names return `422`. On partial build updates,
omitting the field preserves its current value.

Create-modpack requests may include the modpack-wide boolean
`remove_unlisted_mod_files`. They may also include `always_hash_files`; both
default to `false`. When cleanup is enabled, compatible
SolderPy Modpack Loader versions remove files from `mods/` that are not part of
the resolved new build during a pack update. Other downloaders ignore it.
When `always_hash_files` is enabled, compatible Loader versions bypass their
path/size/timestamp cache and content-hash every enforced Loader-owned and
launcher-owned file during verification. Modpack updates preserve either
policy when its field is omitted, and clones inherit both unless the clone
request supplies a different value.

Create-mod requests require `name` and `pretty_name`. New mods, Maven artifacts
and integration manifest imports accept descriptions up to 255 characters.
Create-mod requests may include
`author`, `description`, `link`, private management `notes`, `side`, `modtype`,
`enforce`, and `dependencies`. Setting `modtype` to `PLUGIN` forces `side` to
`SERVER`.
`enforce` is a mod-wide boolean that defaults to `true`;
set it to `false` for SolderPy Modpack Loader packages whose installed files
may be changed or removed while the package is unchanged. Initial installation
and package updates still install and reset the managed files normally. Other
downloaders ignore it. Dependencies replace the mod's complete dependency list
when supplied and may contain mod IDs or slugs.

Create-version requests require `version` and a 32-character `md5`. They may
include `filesize`, `mcversion`, `modloader`, and the raw-JAR `jarmd5` and
`jarfilesize`. `jar_url_override` may contain a public HTTPS URL and requires a
valid `jarmd5`; it is the highest-priority SolderPy Modpack Loader source. ZIP and JAR
sizes are separate byte counts. solder.py does not use mod-version notes.
`mcversion` and `modloader` accept either one value, a comma-separated string,
or a JSON array. A response keeps a single Minecraft version in `mcversion`
and returns `MULTI` there for a multi-version row; use `minecraft_versions`
for the concrete list. `modloaders` similarly provides the parsed loader list.

Adding a build mod uses the Technic fields `mod_slug` and `mod_version` and may
also include `optional`. Compatibility is enforced against the build's exact
Minecraft version and modloader. Missing declared dependencies are added using
the newest compatible local version. Set `resolve_dependencies` to `false` on
the build POST or PUT to add only the selected mod. This leaves existing build
members and saved dependency declarations alone.

Example:

```bash
curl -X POST https://solder.example.com/api/modpack/example/1.0/mod \
  -H "Authorization: Bearer 12|TOKEN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"mod_slug":"example-mod","mod_version":"1.20.1-2.0","optional":true}'
```

## Check and apply build updates

Use the exact build version. Both requests require a personal bearer token
and `WRITE_API=True`, including for public builds.

```http
GET /api/modpack/example/1.0/updates
Authorization: Bearer 12|TOKEN_SECRET
```

This checks the build against compatible stored versions, Modrinth releases,
Maven mappings and GitHub config tags. The first clearly newer compatible
release in the existing list order wins. Entries with missing Minecraft
versions or unrecognized version labels are skipped.
The response lists each proposed change in `updates`
with `mod_slug`, `current_version`, `available_version`, `provider` and
`integration_version_id`. The last two are null for a local update.

To preview selected mods and their Modrinth dependencies, send a POST.
GET and previews fetch metadata without saving Maven catalog changes,
downloading packages or editing the build.

```http
POST /api/modpack/example/1.0/updates
Authorization: Bearer 12|TOKEN_SECRET
Content-Type: application/json
```

```json
{
  "mods": ["angelica", "example-mod"],
  "dry_run": true,
  "dependency_overrides": {
    "angelica": {"projectId": "local-fork", "otherId": null}
  }
}
```

POST defaults to a preview. Set `dry_run` to `false` to apply. Omit `mods` to
include the entire build. For example, `{"dry_run":false}` updates all mods.
Each request checks again, so a newer release can appear after a preview.

Overrides are keyed by the selected Modrinth mod's slug, then by dependency
project ID. A local slug substitutes a dependency and `null` skips it. Omit
the map to reuse saved choices. To skip dependency resolution altogether,
set `resolve_dependencies` to `false` and omit overrides.

Check `errors` even on HTTP 200. A failed provider lookup or import skips
that mod while other updates can proceed. `checked` counts selected mods
and `updated` counts changed build entries. A concurrent change to a selected
version can return `409`. Build changes roll back together on a conflict or
dependency failure. Any releases already imported remain in the library.

## solder.py integration routes

| Method | Route | Action |
| --- | --- | --- |
| `GET` | `/api/integration/modrinth/search?q={query}` | Search Modrinth. |
| `POST` | `/api/integration/modrinth/mod` | Import `project_id` or link a matching manual slug. |
| `PUT` | `/api/integration/modrinth/mod/{slug}` | Link an existing local mod to a Modrinth project. |
| `PUT` | `/api/integration/modrinth/mod/{slug}/version/{version}` | Link an existing local version by Modrinth ID or JAR hash. |
| `PUT` | `/api/integration/maven/mod/{slug}` | Configure a Maven artifact for an existing mod. |
| `PUT` | `/api/integration/maven/mod/{slug}/version/{version}` | Link an existing local version to a Maven release. |
| `DELETE` | `/api/integration/{provider}/mod/{slug}/version/{version}` | Unlink one release. |
| `DELETE` | `/api/integration/{provider}/mod/{slug}` | Unlink the mod and all its releases. |
| `GET`, `POST` | `/api/integration/maven/repository` | List or create standard Maven repository roots. |
| `DELETE` | `/api/integration/maven/repository/{id}` | Delete a repository that has no configured artifacts. |
| `GET`, `POST` | `/api/integration/maven/artifact` | List or create Maven-managed mods. |
| `GET`, `PUT` | `/api/integration/maven/artifact/{id}` | Read the catalog or change its Minecraft mapping rule. |
| `POST` | `/api/integration/maven/artifact/{id}/refresh` | Refresh standard Maven metadata without downloading JARs. |
| `PUT` | `/api/integration/maven/artifact/{id}/version/{mappingId}` | Manually map or disable one upstream version. |
| `GET` | `/api/modpack/{slug}/{version}/mod/{modSlug}/integration-versions` | List compatible, unimported provider releases, including configured Maven artifacts. |
| `GET` | `/api/mod/{slug}/integration` | Read the local provider, project ID, dependencies and stored versions. |
| `GET` | `/api/mod/{slug}/{version}/integration` | Read one local version, provider release ID, ZIP and JAR hashes, available source hashes and tracking status. |
| `GET` | `/api/mod/{slug}/integration-versions` | Fetch unimported upstream releases and available hashes. |
| `POST` | `/api/mod/{slug}/integration-versions` | Preview or import one release without changing a build. |
| `POST` | `/api/integration/versions/batch` | Preview or import multiple releases. |
| `GET`, `POST` | `/api/integration/manifest` | Export or import the Modrinth and Maven project catalog. |
| `POST` | `/api/mod/{slug}/{version}/mcil-jar` | Extract and verify a raw JAR for MCInstanceLoader. |

To add or update a provider-managed mod in a build, send
`integration_version_id` instead of `mod_version`. solder.py downloads,
verifies and packages that one release on demand before changing the build.

### Import a Modrinth plugin

Use a token with `mods_create`. Search with
`GET /api/integration/modrinth/search?q=example&modtype=PLUGIN`, then use
the returned `project_id` in the import request.

```http
POST /api/integration/modrinth/mod
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{"project_id":"PROJECT_ID","modtype":"PLUGIN"}
```

Use the returned `name` as the local slug. Generated plugin slugs end in
`-plugin` so the same project can also supply a mod. Use the normal
`integration-versions` routes with that slug and omit `modloader` when
importing a plugin release. Check the release's `loaders` for supported
server platforms. An `installed_jar_filename` applies under `plugins/`.

### Prepare releases before changing a build

The library routes require `mods_manage`. Use the release ID returned by GET.
For example, this request imports only Angelica and skips its dependencies.

```http
POST /api/mod/angelica/integration-versions
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{
  "integration_version_id": "U9vaK5TC",
  "minecraft": ["1.7.10"],
  "modloader": ["FORGE"],
  "resolve_dependencies": false
}
```

New imports return `201`. Reusing a stored release returns `200`. Its preview
reports `already_imported: true` with no planned imports unless you explicitly
request new overrides. To preview default dependency resolution, remove
`resolve_dependencies` and add `"dry_run": true`. Review `dependencies`,
`conflicts` and any `warnings` before applying.
A preview reads provider metadata without saving files or database changes.

Use Modrinth **project IDs** from the preview to redirect a dependency to
a compatible local fork or skip it with `null`. Overrides apply recursively.

```json
{
  "dependency_overrides": {
    "OriginalProjectId": "gtnh-fork",
    "MixinProjectId": null
  }
}
```

Keep resolution enabled when using overrides. Unknown IDs and conflicting
saved dependencies, including indirect dependencies, block the import.
Replacements become saved Solder dependencies. If a previous replacement
is still required, the preview warns you. Remove the old relationship under
**Required dependencies** if you no longer need it.

**Update All** and later imports reuse the mod's saved `dependency_overrides`
and `installed_jar_filename`. When updating a library within a build, solder.py
also applies the overrides of mods in that build that require the library.
Read a mod's own settings in `update_settings` on
`GET /api/mod/{slug}/integration`. Omit either field to keep it. Send an
empty object to reset the overrides or an empty filename to restore default
naming on a new release. `resolve_dependencies: false` applies only to the
current request. Disconnecting Modrinth clears dependency overrides.
The installed filename is kept until the last source is disconnected.

For new Maven and Modrinth imports, `"installed_jar_filename": "+unimixins.jar"`
installs `mods/+unimixins.jar` inside the ZIP and uses that name for downloader
exports. Repository URLs and bucket keys keep their usual names. Direct build
imports with `integration_version_id` accept the same filename and dependency
options. Use the library endpoint for previews.

**Batch releases.** Send `{"items": [...], "dry_run": true}` with up to 250
release objects, each including `mod_slug`. Batches default to preview. Set
`dry_run` to `false` to apply in order. Check each entry in `results` for its
status. A failed entry leaves earlier successful imports in place.

**Project manifests.** GET returns the same JSON file as the Integrations
page. POST that file as the request body with `?dry_run=true` to validate
its structure, then omit the query to import. POST also requires `mods_create`.
Maven entries require `solder_env` and `?redistribution_confirmed=true` on
apply. This imports project definitions only. Inspect `created`, `existing`
and `errors` before importing releases.

### Link a library you already host

Linking and unlinking require `mods_manage`. Use `modrinth` or `maven` for
`{provider}`, and use the local slug and version in the path. For Modrinth,
link the existing `MOD` or `PLUGIN` using a project ID, slug, or HTTPS project URL.

```http
PUT /api/integration/modrinth/mod/my-omniconfig
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{"project_id":"n8Lpf41o"}
```

The first link sets a mod's **Side** from Modrinth's client and server support.
Plugins always use `SERVER`.
Repeating the same link keeps later edits. For each existing version, choose
automatic matching or send a specific Modrinth release ID.

```http
PUT /api/integration/modrinth/mod/my-omniconfig/version/1.12.2-1.0.1
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{"match_by_hash":true}
```

For an explicit match, replace the body with `{"version_id":"2GxzUGJa"}`.
Both modes verify the existing JAR against the project's primary release file
and check the declared Minecraft versions and loaders. Automatic matching
sends the JAR's SHA-512 hash to Modrinth. The files stay in your repository.

For Maven, configure the artifact and then link a local version. The existing
mod keeps its slug and side. The response includes the artifact and its catalog.
Repeat the request with different coordinates to cover another Minecraft
version. Maven replaces Modrinth only for the mapped Minecraft versions.
Two Maven artifacts cannot cover the same Minecraft version.

```http
PUT /api/integration/maven/mod/my-mod
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{"repository_id":1,"group_id":"org.example","artifact_id":"ExampleMod","version_mode":"FIXED","fixed_minecraft":"1.7.10","redistribution_confirmed":true}
```

```http
PUT /api/integration/maven/mod/my-mod/version/1.7.10-2.1
Content-Type: application/json
Authorization: Bearer 12|TOKEN_SECRET

{"upstream_version":"2.1"}
```

Select one available, enabled Maven release by `upstream_version`, numeric
`mapping_id`, or `version_id` (the catalog's `integration_version_id`). If the
repository publishes no checksum, solder.py compares a temporary download.

When several Maven artifacts are linked, include the numeric artifact ID in
the version link request, for example `{"maven_artifact_id":7,"upstream_version":"2.1"}`.
Read the IDs from `mod.maven_artifact_ids` in `GET /api/mod/{slug}/integration`.
Each stored version reports its own `integration_provider` and
`integration_project_id`. Available releases include `provider` and `project_id`.

Both providers check the ZIP's MD5 and expect a single JAR under `mods/`
for mods. Modrinth plugins require a single JAR under `plugins/`.
If the ZIP is missing locally, solder.py reads it from `MD5_REPO_LOCATION`.
With neither a configured repository nor a local ZIP, a local JAR with a
stored MD5 also works. A successful link extracts any missing JAR, uploads it
to configured S3/R2 storage and saves its MD5 and size. The response includes
`jar_created`. The original ZIP, builds and dependencies stay unchanged.

Changing or clearing `jarmd5` on a verified Modrinth or Maven release returns
`409`. Unlink that release before changing the JAR, then link it again to
verify the replacement. Sending the same MD5 preserves the recorded size.

**Force a link for update checks.** A file or compatibility mismatch normally
returns `422`. With an explicit release, add `"force":true`, for example
`{"version_id":"2GxzUGJa","force":true}`. A mismatched release then counts
as installed for update checks. The response reports `tracking_only:true`
and downloads keep using your files and any manual override. This also applies
to forced Maven links without a published checksum. Force never changes
project ownership, bypasses local integrity checks or replaces another link.

**Unlink without removing files.** Send `DELETE` to the corresponding link
path. Removing just a version link keeps the project. Removing a Maven project
link also deletes its artifact and catalog but keeps the shared repository.
For multiple Maven artifacts, select one with
`DELETE /api/integration/maven/mod/{slug}?maven_artifact_id=7`.
Deleting a version link can infer the artifact from the stored release.
Other sources stay connected.

### Maven

Creating a Maven artifact requires `repository_id`, `group_id`, `artifact_id`,
`title`, and `redistribution_confirmed: true`. The slug comes from the title.
Set `append_repository_to_slug: true` to append the repository name. A
matching `MOD` is linked in place. A submitted `slug` is ignored. The route also accepts
`classifier`, `extension` (`jar`), `author`, `description`, `link`, `side`,
`modloader`, and one of these version mapping configurations:

```json
{"version_mode":"EMBEDDED","version_pattern":"{minecraft}-{version}"}
```

```json
{"version_mode":"FIXED","fixed_minecraft":"1.7.10"}
```

```json
{"version_mode":"MANUAL"}
```

Artifact creation and updates also accept `solderpy_loader_direct`. When true,
the Maven repository must use HTTPS and bootstrap manifests prefer its native
JAR URL before the Solder fallback.

Manual version updates accept `minecraft`, `mod_version`, `modloader`, and
`enabled`. An enabled mapping requires both version strings. Maven repository
creation requires `solder_env`. Creating an artifact through `POST` requires
`mods_create` and also `mods_manage` if the slug matches an existing mod.
Catalog refreshes and mapping changes require `mods_manage`.

## Responses and errors

Successful creates return `201`; updates and deletes return `200`. Validation
errors return `422`, permission failures return `403`, missing resources return
`404`, and absent or invalid bearer tokens return `401`. Errors use the normal
Solder JSON form:

```json
{"error":"Description"}
```
