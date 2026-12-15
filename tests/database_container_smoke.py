"""Exercise the production image against current and migrated MySQL schemas."""

from __future__ import annotations

import http.cookiejar
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MYSQL_IMAGE = os.environ.get("MYSQL_TEST_IMAGE", "mysql:8.4")
DATABASE = "solder"
DATABASE_USER = "solder-ci"
DATABASE_PASSWORD = "solder-ci-password"
ROOT_PASSWORD = "solder-ci-root-password"


def run(*arguments: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*arguments], check=True, text=True, **kwargs)


def docker(*arguments: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return run("docker", *arguments, **kwargs)


def database_environment(
    host: str,
    *,
    api_only: bool = False,
    management_only: bool = False,
    write_api: bool = False,
    user: str = DATABASE_USER,
    password: str = DATABASE_PASSWORD,
) -> list[str]:
    values = {
        "APP_PORT": "5000",
        "APP_URL": "https://solder.example.invalid/",
        "API_ONLY": str(api_only).lower(),
        "MANAGEMENT_ONLY": str(management_only).lower(),
        "WRITE_API": str(write_api).lower(),
        "AWS_EC2_METADATA_DISABLED": "true",
        "CACHE_SIZE": "100",
        "CACHE_TTL": "300",
        "DB_DATABASE": DATABASE,
        "DB_HOST": host,
        "DB_PASSWORD": password,
        "DB_PORT": "3306",
        "DB_USER": user,
        "MD5_REPO_LOCATION": "https://example.invalid/mods/",
        "PUBLIC_REPO_LOCATION": "https://example.invalid/mods/",
        "R2_ACCESS_KEY": "smoke-test",
        "R2_REGION": "auto",
        "R2_SECRET_KEY": "smoke-test",
        "R2_URL": "https://example.invalid/mods/",
        # The smoke endpoint is deliberately plain HTTP on loopback. Production
        # keeps Secure cookies enabled behind its HTTPS reverse proxy.
        "SESSION_COOKIE_SECURE": "false",
        "SECRET_KEY": "database-smoke-shared-session-secret",
    }
    arguments: list[str] = []
    for key, value in values.items():
        arguments.extend(("--env", f"{key}={value}"))
    return arguments


def container_running(container: str) -> bool:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", container],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def wait_for_mysql(container: str) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "--env",
                f"MYSQL_PWD={ROOT_PASSWORD}",
                container,
                "mysqladmin",
                "ping",
                "--host=127.0.0.1",
                "--user=root",
                "--silent",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return
        if not container_running(container):
            raise RuntimeError("MySQL exited before becoming ready")
        time.sleep(2)
    raise TimeoutError("MySQL did not become ready within 120 seconds")


def mysql(container: str, sql: str) -> str:
    result = subprocess.run(
        [
            "docker",
            "exec",
            "--interactive",
            "--env",
            f"MYSQL_PWD={ROOT_PASSWORD}",
            container,
            "mysql",
            "--batch",
            "--skip-column-names",
            "--user=root",
            DATABASE,
        ],
        input=sql,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"MySQL command failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def verify_bootstrap_signing_key(database_container: str) -> None:
    key_length = mysql(
        database_container,
        "SELECT CHAR_LENGTH(value) FROM solder_settings "
        "WHERE name = 'bootstrap_signing_private_key';",
    )
    if not key_length.isdigit() or not 100 <= int(key_length) <= 255:
        raise AssertionError(
            "Application startup did not create a valid installation "
            "bootstrap signing key"
        )


def migrate_technic_schema(image: str, network: str) -> None:
    migration_command = (
        "from models.database import Database; "
        "raise SystemExit(0 if Database.migratetechnic_tables() else 1)"
    )
    for _ in range(2):
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                *database_environment("mysql"),
                image,
                "python",
                "-c",
                migration_command,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Technic migration failed:\n"
                f"{result.stdout.strip()}\n{result.stderr.strip()}"
            )


def verify_read_only_api_startup(image: str, network: str, database_container: str) -> None:
    mysql(
        database_container,
        "CREATE USER 'solder-readonly'@'%' IDENTIFIED BY 'readonly-password'; "
        "GRANT SELECT ON solder.* TO 'solder-readonly'@'%';",
    )
    command = (
        "import sys; from app import app; "
        "routes = {rule.rule for rule in app.url_map.iter_rules()}; "
        "required = {'/api/', '/packwiz/<pack_slug>/<selector>/pack.toml', "
        "'/filedirector/<pack_slug>/<selector>/<bundle_name>.bundle.json'}; "
        "raise SystemExit(0 if app.config['DATABASE_READY'] and required <= routes "
        "and '/mainsettings' not in routes and not "
        "({'asite', 'asetup', 'alogin', 'api_write'} & sys.modules.keys()) else 1)"
    )
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network,
            *database_environment(
                "mysql",
                api_only=True,
                user="solder-readonly",
                password="readonly-password",
            ),
            image,
            "python",
            "-c",
            command,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            "API-only startup did not work with read-only database access:\n"
            f"{result.stdout.strip()}\n{result.stderr.strip()}"
        )


def verify_api_only_distribution_files(image: str, network: str) -> None:
    """Render both formats through an API-only app using SELECT permission."""
    command = (
        "from app import app; client = app.test_client(); "
        "pack = client.get('/packwiz/ci-hidden-pack/latest/pack.toml', "
        "follow_redirects=True); "
        "bundle = client.get('/filedirector/ci-hidden-pack/latest/"
        "mods.bundle.json'); "
        "version = client.get('/filedirector/ci-hidden-pack/latest/"
        "version.txt'); "
        "valid = (pack.status_code == 200 and b'packwiz:1.1.0' in pack.data "
        "and bundle.status_code == 200 and "
        "bundle.get_json().get('url') and version.data.strip() == b'1.0'); "
        "private = client.get('/filedirector/ci-private-pack/latest/"
        "version.txt'); valid = valid and private.status_code == 404; "
        "raise SystemExit(0 if valid else 1)"
    )
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network,
            *database_environment(
                "mysql",
                api_only=True,
                user="solder-readonly",
                password="readonly-password",
            ),
            image,
            "python",
            "-c",
            command,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            "API-only mode did not serve enabled distribution files:\n"
            f"{result.stdout.strip()}\n{result.stderr.strip()}"
        )


def verify_performance_indexes(database_container: str) -> None:
    expected_indexes = (
        ("build_modversion", "build_id,modversion_id"),
        ("build_modversion", "modversion_id,build_id"),
        ("builds", "modpack_id,version,is_published,private"),
        ("builds", "modpack_id,id"),
        ("client_modpack", "modpack_id,client_id"),
        ("client_modpack", "client_id,modpack_id"),
        ("modversions", "mod_id,mcversion"),
        ("modversions", "mod_id,mcversion,modloader"),
        ("modversions", "mod_id,version"),
        ("modversions", "mod_id,id"),
        ("mods", "integration_provider,integration_project_id"),
        ("modversions", "mod_id,integration_version_id"),
        ("modversion_minecraft_versions", "minecraft_version,modversion_id"),
        ("maven_artifacts", "repository_id"),
        ("maven_artifacts", "mod_id"),
        ("maven_versions", "maven_artifact_id,minecraft,modloader,enabled,available,metadata_order"),
        ("build_optional_groups", "build_id,sort_order"),
        ("build_optional_group_items", "group_id,sort_order"),
        ("build_optional_group_items", "build_modversion_id"),
        ("user_permissions", "user_id"),
        ("user_modpack", "user_id,modpack_id"),
        ("user_modpack", "modpack_id,user_id"),
        ("clients", "uuid"),
        ("keys", "api_key"),
        ("users", "username"),
        ("sessions", "user_id"),
        ("sessions", "expiry"),
        ("modpack_publication_targets", "provider_account_id"),
    )
    for table, columns in expected_indexes:
        index_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM ("
            "SELECT INDEX_NAME, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) columns "
            "FROM information_schema.STATISTICS "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = '{table}' "
            "GROUP BY INDEX_NAME"
            ") indexes_by_column "
            f"WHERE columns = '{columns}' OR columns LIKE '{columns},%';",
        )
        if int(index_count) < 1:
            raise AssertionError(f"No index on {table} covers the columns {columns}")


def verify_compatible_collations(database_container: str) -> None:
    incompatible = mysql(
        database_container,
        "SELECT COALESCE(GROUP_CONCAT(CONCAT(TABLE_NAME, ':', "
        "TABLE_COLLATION) ORDER BY TABLE_NAME SEPARATOR ','), '') "
        "FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_TYPE = 'BASE TABLE' "
        # 1.7.4's standalone migration ledger is never joined to application
        # data and is intentionally outside Database.APPLICATION_TABLES.
        "AND TABLE_NAME <> 'migrations' "
        "AND TABLE_COLLATION <> 'utf8mb4_unicode_ci';",
    )
    if incompatible:
        raise AssertionError(
            f"Application tables use incompatible collations: {incompatible}"
        )


def verify_technic_migration(database_container: str) -> None:
    expected_columns = (
        ("build_modversion", "optional"),
        ("builds", "marked"),
        ("builds", "modloader"),
        ("builds", "java_runtime"),
        ("mods", "modtype"),
        ("mods", "notes"),
        ("mods", "side"),
        ("mods", "integration_provider"),
        ("mods", "integration_project_id"),
        ("modpacks", "enable_optionals"),
        ("modpacks", "enable_server"),
        ("modpacks", "optional_mode"),
        ("modpacks", "pinned"),
        ("modpacks", "user_id"),
        ("modpacks", "url"),
        ("modpacks", "icon_md5"),
        ("modpacks", "logo_md5"),
        ("modpacks", "background_md5"),
        ("modpacks", "icon"),
        ("modpacks", "logo"),
        ("modpacks", "background"),
        ("modpacks", "icon_url"),
        ("modpacks", "logo_url"),
        ("modpacks", "background_url"),
        ("modversions", "jarmd5"),
        ("modversions", "jarfilesize"),
        ("modversions", "mcversion"),
        ("modversions", "modloader"),
        ("modversions", "integration_version_id"),
        ("maven_artifacts", "solderpy_loader_direct"),
        ("platform_export_overrides", "override_solder_only"),
        ("technic_solderpy_loader_builds", "delivery_mode"),
        ("user_permissions", "solder_env"),
        ("users", "night_mode"),
        ("users", "two_factor_confirmed_at"),
        ("users", "two_factor_recovery_codes"),
        ("users", "two_factor_secret"),
    )
    conditions = " OR ".join(
        f"(TABLE_NAME = '{table}' AND COLUMN_NAME = '{column}')"
        for table, column in expected_columns
    )
    column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ({conditions});",
    )
    if int(column_count) != len(expected_columns):
        raise AssertionError(
            f"Migration created {column_count}/{len(expected_columns)} expected columns"
        )

    legacy_note_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = 'mods' "
        "AND COLUMN_NAME = 'note';",
    )
    if legacy_note_count != "0":
        raise AssertionError("Technic migration added solder.py's legacy note column")

    table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME IN ('sessions', 'login_attempts', 'user_modpack', 'mod_dependencies', "
        "'solder_settings', 'platform_export_overrides', "
        "'build_optional_groups', 'build_optional_group_items', "
        "'technic_solderpy_loader_builds', "
        "'modversion_download_overrides', "
        "'modversion_download_sources', "
        "'modversion_provider_ids', "
        "'modversion_minecraft_versions', "
        "'publishing_provider_accounts', "
        "'modpack_publication_targets', 'modpack_publication_runs', "
        "'personal_access_tokens', 'password_reset_tokens', "
        "'maven_repositories', 'maven_artifacts', 'maven_versions');",
    )
    if int(table_count) != 21:
        raise AssertionError(
            "Migration did not preserve the current Technic tables and create "
            "the solder.py tables"
        )

    nullable_timestamps = mysql(
        database_container,
        "SELECT COUNT(*) FROM modpacks "
        "WHERE id = 1 AND created_at IS NULL AND updated_at IS NULL;",
    )
    if nullable_timestamps != "1":
        raise AssertionError("Migration changed valid nullable Technic timestamps")

    modpack_state = mysql(
        database_container,
        "SELECT user_id, url FROM modpacks WHERE id = 1;",
    )
    if modpack_state != "7\thttps://example.invalid/pack":
        raise AssertionError(f"Migration did not preserve Technic data: {modpack_state}")

    modpack_grant = mysql(
        database_container,
        "SELECT COUNT(*) FROM user_modpack WHERE user_id = 7 AND modpack_id = 1;",
    )
    if modpack_grant != "1":
        raise AssertionError("Migration did not preserve Technic modpack access")

    notes_state = mysql(
        database_container,
        "SELECT notes FROM mods WHERE id = 1;",
    )
    if notes_state != "Technic private mod note":
        raise AssertionError(f"Migration did not preserve Technic notes: {notes_state}")

    user_id_definition = mysql(
        database_container,
        "SELECT CONCAT(IS_NULLABLE, ':', IF(COLUMN_DEFAULT IS NULL, 'NULL', "
        "COLUMN_DEFAULT)) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = 'modpacks' "
        "AND COLUMN_NAME = 'user_id';",
    )
    if user_id_definition != "NO:NULL":
        raise AssertionError(f"Unexpected user_id definition: {user_id_definition}")

    verify_performance_indexes(database_container)


def verify_fresh_schema(database_container: str) -> None:
    unwanted_columns = (
        ("modpacks", "url"),
        ("modpacks", "icon_md5"),
        ("modpacks", "logo_md5"),
        ("modpacks", "background_md5"),
        ("modpacks", "icon"),
        ("modpacks", "logo"),
        ("modpacks", "background"),
        ("modpacks", "icon_url"),
        ("modpacks", "logo_url"),
        ("modpacks", "background_url"),
        ("mods", "note"),
        ("users", "two_factor_secret"),
        ("users", "two_factor_recovery_codes"),
        ("users", "two_factor_confirmed_at"),
    )
    conditions = " OR ".join(
        f"(TABLE_NAME = '{table}' AND COLUMN_NAME = '{column}')"
        for table, column in unwanted_columns
    )
    unwanted_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ({conditions});",
    )
    if unwanted_count != "0":
        raise AssertionError(f"Fresh schema added {unwanted_count} unused columns")

    notes_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND "
        "TABLE_NAME = 'mods' AND COLUMN_NAME = 'notes';",
    )
    if notes_column_count != "1":
        raise AssertionError("Fresh schema did not create Technic-compatible notes")

    java_runtime_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND "
        "TABLE_NAME = 'builds' AND COLUMN_NAME = 'java_runtime';",
    )
    if java_runtime_column_count != "1":
        raise AssertionError("Fresh schema did not create java_runtime")

    night_mode_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND "
        "TABLE_NAME = 'users' AND COLUMN_NAME = 'night_mode';",
    )
    if night_mode_column_count != "1":
        raise AssertionError("Fresh schema did not create user night mode")

    integration_schema_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ("
        "(TABLE_NAME = 'mods' AND COLUMN_NAME IN "
        "('integration_provider', 'integration_project_id')) OR "
        "(TABLE_NAME = 'modversions' AND COLUMN_NAME = "
        "'integration_version_id'));",
    )
    if integration_schema_count != "3":
        raise AssertionError("Fresh schema did not create integration columns")

    direct_source_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ("
        "(TABLE_NAME = 'modversion_download_overrides' AND "
        "COLUMN_NAME IN ('jar_url', 'installed_jar_filename', 'archive_jar_path', 'archive_md5')) OR "
        "(TABLE_NAME = 'modversion_download_sources' AND COLUMN_NAME IN "
        "('provider', 'url', 'filename', 'md5', 'sha1', 'sha512', "
        "'filesize')) OR "
        "(TABLE_NAME = 'maven_artifacts' AND COLUMN_NAME = "
        "'solderpy_loader_direct'));",
    )
    if direct_source_column_count != "12":
        raise AssertionError("Fresh schema did not create direct JAR source columns")

    provider_id_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'modversion_provider_ids' "
        "AND COLUMN_NAME IN "
        "('modversion_id', 'provider', 'project_id', 'version_id');",
    )
    if provider_id_column_count != "4":
        raise AssertionError("Fresh schema did not create provider version IDs")

    integration_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'integration_credentials';",
    )
    if integration_table_count != "0":
        raise AssertionError("Fresh schema still creates CurseForge credentials")

    unwanted_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'password_reset_tokens';",
    )
    if unwanted_table_count != "0":
        raise AssertionError("Fresh schema added the unused password-reset table")

    token_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'personal_access_tokens';",
    )
    if token_table_count != "1":
        raise AssertionError("Fresh schema did not create write API tokens")

    settings_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'solder_settings';",
    )
    if settings_table_count != "1":
        raise AssertionError("Fresh schema did not create distribution settings")
    verify_bootstrap_signing_key(database_container)

    advanced_optional_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME IN "
        "('build_optional_groups', 'build_optional_group_items');",
    )
    if advanced_optional_table_count != "2":
        raise AssertionError("Fresh schema did not create advanced optionals")

    advanced_listing_nullable = mysql(
        database_container,
        "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'build_optional_group_items' "
        "AND COLUMN_NAME = 'group_id';",
    )
    if advanced_listing_nullable != "YES":
        raise AssertionError(
            "Advanced optional work-list entries still require a group"
        )

    technic_solderpy_loader_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'technic_solderpy_loader_builds';",
    )
    if technic_solderpy_loader_table_count != "1":
        raise AssertionError(
            "Fresh schema did not create Technic SolderPy Modpack Loader settings"
        )
    technic_delivery_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME = 'technic_solderpy_loader_builds' "
        "AND COLUMN_NAME = 'delivery_mode';",
    )
    if technic_delivery_column_count != "1":
        raise AssertionError("Fresh schema omitted the Technic delivery mode")

    advanced_optional_column_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ("
        "(TABLE_NAME = 'modpacks' AND COLUMN_NAME = 'optional_mode') OR "
        "(TABLE_NAME = 'platform_export_overrides' AND "
        "COLUMN_NAME = 'override_solder_only'));",
    )
    if advanced_optional_column_count != "2":
        raise AssertionError("Fresh schema omitted advanced export columns")

    override_default = mysql(
        database_container,
        "SELECT CONCAT(modrinth_project_id, ':', curseforge_project_id, ':', "
        "side, ':', enabled, ':', override_solder_only, ':', built_in) "
        "FROM platform_export_overrides "
        "WHERE name = 'TX Loader';",
    )
    if override_default != "eh8us8FY:706505:CLIENT:0:0:1":
        raise AssertionError(
            f"Fresh schema has an invalid TX Loader override: {override_default}"
        )

    maven_table_count = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME IN "
        "('maven_repositories', 'maven_artifacts', 'maven_versions');",
    )
    if maven_table_count != "3":
        raise AssertionError("Fresh schema did not create the Maven catalog")

    user_id_definition = mysql(
        database_container,
        "SELECT CONCAT(IS_NULLABLE, ':', IF(COLUMN_DEFAULT IS NULL, 'NULL', "
        "COLUMN_DEFAULT)) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = 'modpacks' "
        "AND COLUMN_NAME = 'user_id';",
    )
    if user_id_definition != "NO:NULL":
        raise AssertionError(f"Unexpected fresh user_id definition: {user_id_definition}")

    automatic_timestamps = mysql(
        database_container,
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' "
        "AND TABLE_NAME IN ('modpacks', 'builds', 'mods', 'modversions', "
        "'build_modversion', 'users', 'user_permissions', 'clients', "
        "'client_modpack', 'keys') "
        "AND COLUMN_NAME IN ('created_at', 'updated_at') "
        "AND IS_NULLABLE = 'NO' "
        "AND UPPER(COLUMN_DEFAULT) LIKE 'CURRENT_TIMESTAMP%';",
    )
    if automatic_timestamps != "20":
        raise AssertionError(
            f"Fresh schema has {automatic_timestamps}/20 automatic timestamps"
        )

    verify_performance_indexes(database_container)


def seed_fresh_database(database_container: str) -> None:
    mysql(
        database_container,
        """INSERT INTO modpacks
               (id, name, slug, user_id, recommended, latest, `order`, hidden,
                private, pinned, enable_optionals, enable_server)
           VALUES
               (1, 'CI Example Pack', 'ci-example-pack', 1, '1.0', '1.0',
                0, 0, 0, 0, 0, 0);
           INSERT INTO users
               (id, username, email, password, created_ip, last_ip,
                created_at, updated_at, remember_token, updated_by_ip,
                created_by_user_id, updated_by_user_id)
           VALUES
               (1, 'ci-user', 'ci-user@example.invalid',
                '59e423d8ee3b20da4266e8d80366b6b610975cfd405a75bfb05cf0b1850247fdf767cd96a6eb70ef18c496d83fdb21e6b1df0c1b846540a76de31baee15eaebc',
                '127.0.0.1', '127.0.0.1', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', '', '127.0.0.1', 1, 1);
           INSERT INTO user_permissions
               (id, user_id, solder_full, solder_users, mods_create,
                mods_manage, mods_delete, modpacks, created_at, updated_at,
                solder_keys, solder_clients, modpacks_create, modpacks_manage,
                modpacks_delete)
           VALUES
               (1, 1, 1, 1, 1, 1, 1, '1', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 1, 1, 1, 1, 1);
           INSERT INTO `keys` (id, name, api_key, created_at, updated_at)
           VALUES
               (1, 'CI key', 'ci-api-key-not-a-secret',
                '2024-01-01 00:00:00', '2024-01-01 00:00:00');
           INSERT INTO clients (id, name, uuid, created_at, updated_at)
           VALUES
               (1, 'CI client', 'ci-client-id-not-a-secret',
                '2024-01-01 00:00:00', '2024-01-01 00:00:00');
           INSERT INTO builds
               (id, modpack_id, version, created_at, updated_at, minecraft,
                forge, is_published, private, min_java, min_memory)
           VALUES
               (1, 1, '1.0', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', '1.21.1', NULL, 1, 0, '21', 4096);
           INSERT INTO client_modpack
               (id, client_id, modpack_id, created_at, updated_at)
           VALUES
               (1, 1, 1, '2024-01-01 00:00:00', '2024-01-01 00:00:00');
           INSERT INTO mods
               (id, name, description, author, link, created_at, updated_at,
                pretty_name, side, modtype)
           VALUES
               (1, 'ci-example-mod', 'Synthetic integration-test mod', 'CI',
                'https://example.invalid/mod', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 'CI Example Mod', 'BOTH', 'MOD');
           INSERT INTO modversions
               (id, mod_id, version, mcversion, md5, created_at, updated_at,
                filesize)
           VALUES
               (1, 1, '1.0', '1.21.1',
                '00000000000000000000000000000000', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 1024);
           INSERT INTO build_modversion
               (id, modversion_id, build_id, created_at, updated_at, optional)
           VALUES
               (1, 1, 1, '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 0);
           INSERT INTO sessions (token, ip, expiry, user_id)
           VALUES
               ('ci-session-token-not-a-secret', '127.0.0.1',
                '2030-01-01 00:00:00', 1);
           INSERT INTO user_modpack
               (id, user_id, modpack_id, created_at, updated_at)
           VALUES
               (1, 1, 1, '2024-01-01 00:00:00',
                '2024-01-01 00:00:00');""",
    )


def seed_dependency_scenario(database_container: str) -> None:
    mysql(
        database_container,
        """INSERT INTO mods
               (id, name, description, author, link, created_at, updated_at,
                pretty_name, side, modtype)
           VALUES
               (2, 'ci-required-library', 'Synthetic required dependency', 'CI',
                'https://example.invalid/required', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 'CI Required Library', 'BOTH', 'MOD'),
               (3, 'ci-parent-mod', 'Synthetic mod with a dependency', 'CI',
                'https://example.invalid/parent', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 'CI Parent Mod', 'BOTH', 'MOD');
           INSERT INTO modversions
               (id, mod_id, version, mcversion, md5, created_at, updated_at, filesize)
           VALUES
               (2, 2, '1.21.1-1.0', '1.21.1',
                '11111111111111111111111111111111', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 1024),
               (3, 3, '1.21.1-1.0', '1.21.1',
                '22222222222222222222222222222222', '2024-01-01 00:00:00',
                '2024-01-01 00:00:00', 1024),
               (4, 2, '1.21.1-2.0', '1.21.1',
                '33333333333333333333333333333333', '2024-01-02 00:00:00',
                '2024-01-02 00:00:00', 2048),
               (5, 2, 'universal-3.0', NULL,
                '44444444444444444444444444444444', '2024-01-03 00:00:00',
                '2024-01-03 00:00:00', 4096);""",
    )


def seed_api_access_scenario(database_container: str) -> None:
    mysql(
        database_container,
        """INSERT INTO modpacks
               (id, name, slug, user_id, recommended, latest, `order`, hidden,
                private, pinned, enable_optionals, enable_server)
           VALUES
               (20, 'CI Hidden Pack', 'ci-hidden-pack', 1, '1.0', '1.0',
                20, 1, 0, 0, 0, 0),
               (21, 'CI Private Pack', 'ci-private-pack', 1, '1.0', '1.0',
                21, 0, 1, 0, 0, 0),
               (22, 'CI API Variants', 'ci-api-variants', 1,
                '1.20.1-beta-2', '1.20.1-beta-2', 22, 0, 0, 0, 1, 1);

           INSERT INTO builds
               (id, modpack_id, version, minecraft, forge, is_published,
                private, min_java, min_memory, marked)
           VALUES
               (20, 20, '1.0', '1.21.1', NULL, 1, 0, '21', 2048, 0),
               (21, 21, '1.0', '1.21.1', NULL, 1, 0, '21', 2048, 0),
               (22, 22, '1.20.1-beta-2', '1.20.1', '47.3.0', 1, 0,
                '17', 4096, 0),
               (23, 22, 'private', '1.20.1', NULL, 1, 1, '17', 4096, 0),
               (24, 22, 'unpublished', '1.20.1', NULL, 0, 0,
                '17', 4096, 0),
               (25, 22, 'previous', '1.20.1', '47.3.0', 1, 0,
                '17', 4096, 0);

           INSERT INTO client_modpack
               (id, client_id, modpack_id, created_at, updated_at)
           VALUES
               (21, 1, 21, '2024-01-01 00:00:00', '2024-01-01 00:00:00'),
               (22, 1, 22, '2024-01-01 00:00:00', '2024-01-01 00:00:00');

           INSERT INTO mods
               (id, name, description, author, link, pretty_name, side, modtype)
           VALUES
               (20, 'ci-client-only', 'Synthetic client package', 'CI',
                'https://example.invalid/client', 'CI Client Only',
                'CLIENT', 'MOD'),
               (21, 'ci-server-only', 'Synthetic server package', 'CI',
                'https://example.invalid/server', 'CI Server Only',
                'SERVER', 'MOD'),
               (22, 'ci-optional-both', 'Synthetic optional package', 'CI',
                'https://example.invalid/optional', 'CI Optional Both',
                'BOTH', 'MOD'),
               (23, 'ci-optional-server', 'Synthetic optional server package',
                'CI', 'https://example.invalid/optional-server',
                'CI Optional Server', 'SERVER', 'MOD'),
               (24, 'ci-removed-server', 'Synthetic removed server package',
                'CI', 'https://example.invalid/removed', 'CI Removed Server',
                'SERVER', 'MOD');

           INSERT INTO modversions
               (id, mod_id, version, mcversion, md5, filesize)
           VALUES
               (20, 20, '1.0', '1.20.1',
                '20202020202020202020202020202020', 2020),
               (21, 21, '1.0', '1.20.1',
                '21212121212121212121212121212121', 2121),
               (22, 22, '1.0', '1.20.1',
                '22222222222222222222222222222222', 2222),
               (23, 23, '1.0', '1.20.1',
                '23232323232323232323232323232323', 2323),
               (24, 1, '0.9', '1.20.1',
                '24242424242424242424242424242424', 2424),
               (25, 24, '1.0', '1.20.1',
                '25252525252525252525252525252525', 2525);

           INSERT INTO build_modversion
               (id, modversion_id, build_id, optional)
           VALUES
               (20, 1, 20, 0),
               (21, 1, 21, 0),
               (22, 1, 22, 0),
               (23, 1, 23, 0),
               (24, 1, 24, 0),
               (30, 20, 22, 0),
               (31, 21, 22, 0),
               (32, 22, 22, 1),
               (33, 23, 22, 1),
               (34, 24, 25, 0),
               (35, 25, 25, 0);""",
    )


def seed_mcinstance_scenario(database_container: str) -> None:
    modtype_definition = mysql(
        database_container,
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = 'mods' "
        "AND COLUMN_NAME = 'modtype';",
    ).upper()
    bootstrap_modtype = (
        "BOOTSTRAP" if "'BOOTSTRAP'" in modtype_definition else "MCIL"
    )
    mysql(
        database_container,
        f"""INSERT INTO mods
               (id, name, description, author, link, pretty_name, side, modtype)
           VALUES
               (26, 'ci-mcil-loader', 'Synthetic MCInstanceLoader package',
                'CI', 'https://example.invalid/bootstrap', 'CI Bootstrap Loader',
                'BOTH', '{bootstrap_modtype}'),
               (27, 'ci-mcil-optional', 'Synthetic optional MCIL export mod',
                'CI', 'https://example.invalid/mcil-optional',
                'CI MCIL Optional', 'CLIENT', 'MOD'),
               (28, 'ci-forge-launcher', 'Synthetic modpack.jar package',
                'CI', 'https://example.invalid/forge', 'CI Forge Launcher',
                'BOTH', 'LAUNCHER');
           INSERT INTO modversions
               (id, mod_id, version, mcversion, md5, jarmd5, filesize)
           VALUES
               (26, 26, '1.7.10-2.7', '1.7.10',
                '26262626262626262626262626262626',
                '26262626262626262626262626262626', 2626),
               (27, 27, '1.7.10-1.0', '1.7.10',
                '27272727272727272727272727272727',
                '27272727272727272727272727272727', 2727),
               (28, 28, '1.7.10-10.13.4.1614', '1.7.10',
                '28282828282828282828282828282828', '0', 2828);
           INSERT INTO build_modversion
               (id, modversion_id, build_id, optional)
           VALUES
               (36, 26, 20, 0),
               (37, 27, 20, 1);
           UPDATE modversions
           SET jarmd5 = '11111111111111111111111111111111', mcversion = NULL
           WHERE id = 1;
           UPDATE builds
           SET minecraft = '1.7.10', forge = '10.13.4.1614'
           WHERE id = 20;
           INSERT INTO user_modpack
               (id, user_id, modpack_id, created_at, updated_at)
           VALUES
               (20, 1, 20, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);""",
    )


def request_json_with_status(endpoint: str) -> tuple[int, dict]:
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise ValueError(f"Refusing non-loopback test endpoint: {endpoint}")
    try:
        with urllib.request.urlopen(endpoint, timeout=5) as response:  # nosec B310
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def request_json(endpoint: str, *, token: str | None = None) -> dict:
    if token is None:
        status, payload = request_json_with_status(endpoint)
    else:
        status, payload = write_request_json(endpoint, token, method="GET")
    if status != 200:
        raise AssertionError(f"{endpoint} returned HTTP {status}: {payload}")
    return payload


def write_request_json(
    endpoint: str,
    token: str,
    *,
    method: str = "POST",
    payload: dict | None = None,
) -> tuple[int, dict]:
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise ValueError(f"Refusing non-loopback test endpoint: {endpoint}")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # nosec B310
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def seed_write_api_token(database_container: str) -> str:
    secret = "ci-write-token-not-a-secret"
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    tokenable_type = r"App\Models\User".encode("utf-8").hex()
    mysql(
        database_container,
        "DELETE FROM personal_access_tokens WHERE name = 'CI write test'; "
        "INSERT INTO personal_access_tokens "
        "(tokenable_type, tokenable_id, name, token, abilities, created_at, updated_at) "
        f"VALUES (UNHEX('{tokenable_type}'), 1, 'CI write test', '{digest}', "
        "'[\"*\"]', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);",
    )
    token_id = mysql(
        database_container,
        "SELECT id FROM personal_access_tokens WHERE name = 'CI write test';",
    )
    return f"{token_id}|{secret}"


def start_maven_fixture(image: str, network: str, container: str) -> None:
    version = "1.21.1-2.0"
    relative = Path("example", "group", "ci-maven-mod")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        artifact_root = root / relative
        version_root = artifact_root / version
        version_root.mkdir(parents=True)
        metadata = (
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            "<metadata><groupId>example.group</groupId>"
            "<artifactId>ci-maven-mod</artifactId><versioning><versions>"
            f"<version>{version}</version>"
            "</versions></versioning></metadata>\n"
        )
        (artifact_root / "maven-metadata.xml").write_text(
            metadata, encoding="utf-8"
        )
        jar_data = io.BytesIO()
        with zipfile.ZipFile(jar_data, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        jar_name = f"ci-maven-mod-{version}.jar"
        jar_path = version_root / jar_name
        jar_path.write_bytes(jar_data.getvalue())
        (version_root / f"{jar_name}.sha256").write_text(
            hashlib.sha256(jar_data.getvalue()).hexdigest(), encoding="ascii"
        )

        docker(
            "create",
            "--name",
            container,
            "--network",
            network,
            "--network-alias",
            "maven",
            image,
            "python",
            "-m",
            "http.server",
            "8000",
            "--directory",
            "/repo",
            capture_output=True,
        )
        docker("cp", f"{root}{os.sep}.", f"{container}:/repo")
    docker("start", container, capture_output=True)


def exercise_maven_write_api(
    base_url: str,
    database_container: str,
    application_container: str,
    token: str,
) -> None:
    status, repository = write_request_json(
        f"{base_url}/api/integration/maven/repository",
        token,
        payload={"name": "CI Maven", "base_url": "http://maven:8000/"},
    )
    if status != 201:
        raise AssertionError(
            f"Write API did not create a Maven repository: {status} {repository}"
        )

    mysql(database_container, """
        INSERT INTO mods (name, pretty_name, modtype, side, description)
        VALUES ('ci-maven-mod', 'Existing CI Mod', 'MOD', 'CLIENT', REPEAT('a', 345));
        INSERT INTO modversions (mod_id, version, mcversion, md5)
        VALUES (LAST_INSERT_ID(), '1.21.1-1.0', '1.21.1', MD5('existing package'));
    """)
    status, artifact = write_request_json(
        f"{base_url}/api/integration/maven/artifact",
        token,
        payload={
            "repository_id": repository["repository"]["id"],
            "group_id": "example.group",
            "artifact_id": "ci-maven-mod",
            "slug": "ignored-slug",
            "title": "CI Maven Mod",
            "description": "b" * 255,
            "author": "CI",
            "side": "BOTH",
            "version_mode": "EMBEDDED",
            "version_pattern": "{minecraft}-{version}",
            "redistribution_confirmed": True,
        },
    )
    if status != 201 or len(artifact.get("versions", [])) != 1:
        raise AssertionError(
            f"Write API did not import Maven metadata: {status} {artifact}"
        )
    artifact_id = artifact["artifact"]["id"]
    mod_slug = artifact["artifact"]["slug"]
    if mod_slug != "ci-maven-mod":
        raise AssertionError(f"Unexpected Maven mod slug: {mod_slug}")
    preserved = mysql(database_container, """
        SELECT m.pretty_name, m.side, v.version
        FROM mods m JOIN maven_artifacts a ON a.mod_id = m.id
        JOIN modversions v ON v.mod_id = m.id
        WHERE m.name = 'ci-maven-mod' AND m.integration_provider IS NULL
          AND m.integration_project_id IS NULL;
    """)
    if preserved != "Existing CI Mod\tCLIENT\t1.21.1-1.0":
        raise AssertionError(f"Matching a manual Maven slug lost existing data: {preserved}")
    mapping_id = artifact["versions"][0]["id"]
    integration_id = artifact["versions"][0]["integration_version_id"]
    status, mapped = write_request_json(
        f"{base_url}/api/integration/maven/artifact/{artifact_id}/"
        f"version/{mapping_id}",
        token,
        method="PUT",
        payload={
            "minecraft": "1.21.1",
            "mod_version": "2.0.0.1",
            "modloader": None,
            "enabled": True,
        },
    )
    if status != 200 or mapped["version"]["mapping_source"] != "MANUAL":
        raise AssertionError(
            f"Write API did not save a Maven mapping: {status} {mapped}"
        )
    refresh_status, refreshed = write_request_json(
        f"{base_url}/api/integration/maven/artifact/{artifact_id}/refresh",
        token,
    )
    if refresh_status != 200:
        raise AssertionError(
            f"Write API did not refresh Maven metadata: "
            f"{refresh_status} {refreshed}"
        )
    status, catalog = write_request_json(
        f"{base_url}/api/integration/maven/artifact/{artifact_id}",
        token,
        method="GET",
    )
    refreshed_mapping = catalog.get("versions", [{}])[0]
    if (
        status != 200
        or refreshed_mapping.get("mapping_source") != "MANUAL"
        or refreshed_mapping.get("mod_version") != "2.0.0.1"
    ):
        raise AssertionError(
            f"Maven refresh did not preserve a manual mapping: {status} {catalog}"
        )

    status, versions = write_request_json(
        f"{base_url}/api/modpack/ci-example-pack/1.0/mod/"
        f"{mod_slug}/integration-versions",
        token,
        method="GET",
    )
    if status != 200 or versions["versions"][0]["id"] != integration_id:
        raise AssertionError(
            f"Maven version was not available to the build: {status} {versions}"
        )

    library = f"{base_url}/api/mod/{mod_slug}"
    releases = f"{library}/integration-versions"
    status, _ = write_request_json(releases, "invalid", method="GET")
    if status != 401:
        raise AssertionError(f"Provider catalog returned HTTP {status} without a token")
    status, available = write_request_json(releases, token, method="GET")
    if status != 200 or available["versions"][0]["integration_version_id"] != integration_id:
        raise AssertionError(f"Bad release catalog: {status} {available}")
    release = {
        "integration_version_id": integration_id,
        "minecraft": ["1.21.1"],
        "resolve_dependencies": False,
        "installed_jar_filename": "+unimixins.jar",
    }
    status, preview = write_request_json(
        f"{base_url}/api/integration/versions/batch", token,
        payload={"items": [dict(release, mod_slug=mod_slug)]},
    )
    if status != 200 or not preview["dry_run"] or preview["results"][0]["status"] != 200:
        raise AssertionError(f"Bad batch preview: {status} {preview}")
    if mysql(database_container, """SELECT COUNT(*) FROM modversions v
            JOIN mods m ON m.id = v.mod_id WHERE m.name = 'ci-maven-mod'
            AND v.integration_version_id IS NOT NULL;""") != "0":
        raise AssertionError("A batch preview imported a release")
    for expected in (201, 200):
        status, imported = write_request_json(releases, token, payload=release)
        if status != expected or imported.get("installed_jar_filename") != "+unimixins.jar":
            raise AssertionError(f"Library import failed: {status} {imported}")
    if mysql(database_container, "SELECT COUNT(*) FROM build_modversion "
             f"WHERE modversion_id = {int(imported['id'])};") != "0":
        raise AssertionError("A library import assigned a release to a build")
    status, metadata = write_request_json(f"{library}/integration", token, method="GET")
    if status != 200 or len(metadata["versions"]) != 2:
        raise AssertionError(f"Bad integration metadata: {status} {metadata}")
    status, details = write_request_json(
        f"{library}/1.21.1-2.0.0.1/integration", token, method="GET",
    )
    if status != 200 or details["version"]["jarmd5"] != imported["jarmd5"]:
        raise AssertionError(f"Bad release details: {status} {details}")
    docker(
        "exec", application_container, "python", "-c",
        "import sys, zipfile; z = zipfile.ZipFile(sys.argv[1]); "
        "assert z.namelist() == ['mods/+unimixins.jar'], z.namelist()",
        f"/app/mods/{mod_slug}/{mod_slug}-1.21.1-2.0.0.1.zip",
    )
    endpoint = f"{base_url}/api/integration/manifest"
    status, manifest = write_request_json(endpoint, token, method="GET")
    if status != 200 or not manifest.get("mods"):
        raise AssertionError(f"Manifest export failed: {status} {manifest}")
    entry = next(item for item in manifest["mods"] if item.get("solder_slug") == mod_slug)
    if entry.get("description") != "a" * 255:
        raise AssertionError("Manifest export did not cap the description at 255 characters")
    if mysql(database_container, "SELECT description FROM mods WHERE name = 'ci-maven-mod'") != "a" * 345:
        raise AssertionError("Export changed the stored description")
    status, validation = write_request_json(f"{endpoint}?dry_run=true", token, payload=manifest)
    if status != 200 or not validation.get("includes_maven"):
        raise AssertionError(f"Manifest validation failed: {status} {validation}")

    status, membership = write_request_json(
        f"{base_url}/api/modpack/ci-example-pack/1.0/mod",
        token,
        payload={
            "mod_slug": mod_slug,
            "integration_version_id": integration_id,
        },
    )
    if status != 201:
        raise AssertionError(
            f"Maven version was not materialized into the build: "
            f"{status} {membership}"
        )
    # An upstream Maven release can reappear after an earlier catalog refresh.
    # A preview must see it without changing availability or the build.
    build_url = f"{base_url}/api/modpack/ci-example-pack/1.0"
    status, previous = write_request_json(
        f"{build_url}/mod/{mod_slug}", token, method="PUT", payload={"mod_version": "1.21.1-1.0"}
    )
    if status != 200:
        raise AssertionError(f"Could not select the legacy Maven version: {status} {previous}")
    mysql(database_container, f"UPDATE maven_versions SET available = 0 WHERE id = {int(mapping_id)}")
    for preview in (True, False):
        status, result = write_request_json(
            f"{build_url}/updates", token, payload={"mods": [mod_slug], "dry_run": preview},
        )
        if (status != 200 or result["errors"] or result["updated"] != int(not preview)
                or [row["integration_version_id"] for row in result["updates"]] != [integration_id]):
            raise AssertionError(f"Maven update failed: {status} {result}")
        available = mysql(database_container, f"SELECT available FROM maven_versions WHERE id = {int(mapping_id)}")
        if available != ("0" if preview else "1"):
            raise AssertionError("The Maven catalog should refresh only when applying updates")
    stored = mysql(
        database_container,
        "SELECT a.id, modversions.version, "
        "modversions.mcversion, LENGTH(modversions.md5), "
        "LENGTH(modversions.jarmd5) FROM mods "
        "INNER JOIN modversions ON modversions.mod_id = mods.id "
        "INNER JOIN maven_artifacts a ON a.mod_id = mods.id "
        "INNER JOIN maven_versions mv ON mv.maven_artifact_id = a.id "
        "AND mv.integration_version_id = modversions.integration_version_id "
        f"WHERE mods.name = '{mod_slug}' AND modversions.integration_version_id IS NOT NULL;",
    )
    if stored != f"{artifact_id}\t1.21.1-2.0.0.1\t1.21.1\t32\t32":
        raise AssertionError(f"Unexpected stored Maven version: {stored}")
    bootstrap = request_json(f"{base_url}/api/modpack/ci-example-pack/1.0/bootstrap?cid=ci-client-id-not-a-secret")
    download = next(package["download"] for package in bootstrap["packages"] if package["name"] == mod_slug)
    if download["path"] != "mods/+unimixins.jar" or not download["url"].endswith(f"/{mod_slug}-1.21.1-2.0.0.1.jar"):
        raise AssertionError(f"Bootstrap lost the custom name or changed the JAR URL: {download}")
    for filename in (
        f"/app/mods/{mod_slug}/{mod_slug}-1.21.1-2.0.0.1.jar",
        f"/app/mods/{mod_slug}/{mod_slug}-1.21.1-2.0.0.1.zip",
    ):
        result = subprocess.run(
            ["docker", "exec", application_container, "test", "-f", filename],
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"Maven materialization did not create {filename}")


def exercise_build_updates(base_url: str, database_container: str, token: str, build_id: int) -> None:
    """Check, preview and update two local mods in the private write API pack."""
    endpoint = f"{base_url}/api/modpack/ci-write-pack/1.0/updates"
    if request_json_with_status(endpoint)[0] != 401:
        raise AssertionError("Checking for updates must require a bearer token")

    # Library version 5 has no Minecraft version. The pack uses Fabric.
    mysql(database_container, f"""
        INSERT INTO build_modversion (build_id, modversion_id, optional)
        VALUES ({build_id}, 2, 1), ({build_id}, 3, 0);
        INSERT INTO modversions (mod_id, version, mcversion, modloader, md5)
        VALUES (3, '1.21.1-1.10', '1.21.1', 'FABRIC', MD5('fabric')),
               (3, '1.21.1-2.0', '1.21.1', 'FORGE', MD5('forge')),
               (3, '1.21.1-0.9', '1.21.1', 'FABRIC', MD5('backfill')),
               (3, 'ci-fabric', '1.21.1', 'FABRIC', MD5('unknown'));
    """)
    membership = f"""SELECT GROUP_CONCAT(CONCAT(v.version, ':', b.optional) ORDER BY v.mod_id)
                     FROM build_modversion b JOIN modversions v ON v.id = b.modversion_id
                     WHERE b.build_id = {build_id}"""

    def updates(payload=None):
        method = "GET" if payload is None else "POST"
        status, result = write_request_json(endpoint, token, method=method, payload=payload)
        if status != 200 or result["errors"]:
            raise AssertionError(f"Build update failed: {status} {result}")
        return result

    check = updates()
    available = {item["mod_slug"]: item["available_version"] for item in check["updates"]}
    if available != {"ci-required-library": "1.21.1-2.0", "ci-parent-mod": "1.21.1-1.10"}:
        raise AssertionError(f"Incorrect compatible versions: {check}")
    selected = {"mods": ["ci-required-library"]}
    preview = updates({**selected, "dry_run": True})
    if not preview["dry_run"] or [item["mod_slug"] for item in preview["updates"]] != selected["mods"]:
        raise AssertionError(f"Incorrect selected update preview: {preview}")
    if mysql(database_container, membership) != "1.21.1-1.0:1,1.21.1-1.0:0":
        raise AssertionError("Checking or previewing changed the build")
    applied = updates({**selected, "dry_run": False})
    if applied["updated"] != 1 or mysql(database_container, membership) != "1.21.1-2.0:1,1.21.1-1.0:0":
        raise AssertionError(f"Selected update changed unexpected memberships: {applied}")
    if updates({"dry_run": False})["updated"] != 1 or updates()["updates"]:
        raise AssertionError("Updating the remaining mod did not leave the build up to date")
    mysql(database_container, f"""
        DELETE FROM build_modversion WHERE build_id = {build_id};
        DELETE FROM modversions WHERE mod_id = 3 AND version IN ('1.21.1-1.10', '1.21.1-2.0', '1.21.1-0.9', 'ci-fabric');
    """)


def exercise_write_api(base_url: str, database_container: str, token: str) -> None:
    capabilities = request_json(f"{base_url}/api/").get("capabilities", {})
    if capabilities.get("write_api") is not True:
        raise AssertionError("WRITE_API did not register in the production image")

    status, _ = write_request_json(
        f"{base_url}/api/mod",
        "1|invalid",
        payload={"name": "unauthorized", "pretty_name": "Unauthorized"},
    )
    if status != 401:
        raise AssertionError(f"Invalid write token returned HTTP {status}")

    # Exercise the new enum on fresh, Technic and older solder.py databases.
    status, plugin = write_request_json(
        f"{base_url}/api/mod", token,
        payload={"name": "ci-plugin", "pretty_name": "CI Plugin", "modtype": "PLUGIN"},
    )
    if status != 201 or plugin.get("side") != "SERVER" or plugin.get("modtype") != "PLUGIN":
        raise AssertionError(f"Write API did not create a server plugin: {status} {plugin}")
    status, version = write_request_json(
        f"{base_url}/api/mod/ci-plugin/version", token,
        payload={"version": "1.21.1-1.0", "mcversion": "1.21.1", "md5": "a" * 32, "jarmd5": "b" * 32},
    )
    if status != 201:
        raise AssertionError(f"Write API did not create a plugin version: {status} {version}")
    status, plugin = write_request_json(f"{base_url}/api/mod/ci-plugin", token, method="GET")
    if status != 200 or plugin.get("type") != "PLUGIN" or plugin.get("versions") != ["1.21.1-1.0"]:
        raise AssertionError(f"Saving a JAR hash changed the plugin type: {status} {plugin}")

    status, created_mod = write_request_json(
        f"{base_url}/api/mod",
        token,
        payload={
            "name": "ci-write-mod",
            "pretty_name": "CI Write Mod",
            "author": "CI",
            "side": "SERVER",
            "modtype": "CONFIG",
            "notes": "private write API note",
            "dependencies": [1],
        },
    )
    if status != 201 or created_mod.get("side") != "SERVER":
        raise AssertionError(f"Write API did not create a mod: {status} {created_mod}")

    status, created_version = write_request_json(
        f"{base_url}/api/mod/ci-write-mod/version",
        token,
        payload={
            "version": "1.21.1-1.0",
            "minecraft": "ignored",
            "mcversion": "1.21.1",
            "modloader": None,
            "md5": "abababababababababababababababab",
            "filesize": 2048,
        },
    )
    if status != 201 or created_version.get("mcversion") != "1.21.1":
        raise AssertionError(
            f"Write API did not create a mod version: {status} {created_version}"
        )

    status, membership = write_request_json(
        f"{base_url}/api/modpack/ci-example-pack/1.0/mod",
        token,
        payload={
            "mod_slug": "ci-write-mod",
            "mod_version": "1.21.1-1.0",
            "optional": True,
        },
    )
    if status != 201:
        raise AssertionError(
            f"Write API did not add a mod to a build: {status} {membership}"
        )
    optional = mysql(
        database_container,
        "SELECT build_modversion.optional FROM build_modversion "
        "INNER JOIN modversions ON build_modversion.modversion_id = modversions.id "
        "INNER JOIN mods ON modversions.mod_id = mods.id "
        "WHERE build_modversion.build_id = 1 AND mods.name = 'ci-write-mod';",
    )
    if optional != "1":
        raise AssertionError("Write API did not preserve optional build status")

    status, created_pack = write_request_json(
        f"{base_url}/api/modpack",
        token,
        payload={
            "name": "CI Write Pack",
            "slug": "ci-write-pack",
            "private": True,
            "enable_optionals": True,
            "enable_server": True,
        },
    )
    if status != 201 or created_pack.get("enable_server") is not True:
        raise AssertionError(
            f"Write API did not create a modpack: {status} {created_pack}"
        )
    status, created_build = write_request_json(
        f"{base_url}/api/modpack/ci-write-pack/build",
        token,
        payload={
            "version": "1.0",
            "minecraft": "1.21.1",
            "modloader": "FABRIC",
            "min_java": "21.0.2",
            "java_runtime": "java-runtime-delta",
            "is_published": True,
        },
    )
    if (
        status != 201
        or created_build.get("modloader") != "FABRIC"
        or created_build.get("min_java") != "21.0.2"
        or created_build.get("java_runtime") != "java-runtime-delta"
    ):
        raise AssertionError(
            f"Write API did not create a build: {status} {created_build}"
        )

    anonymous_status, _ = request_json_with_status(
        f"{base_url}/api/modpack/ci-write-pack/1.0"
    )
    if anonymous_status != 404:
        raise AssertionError(
            f"Private write-API modpack was public: HTTP {anonymous_status}"
        )
    status, private_build = write_request_json(
        f"{base_url}/api/modpack/ci-write-pack/1.0",
        token,
        method="GET",
    )
    if status != 200 or private_build.get("minecraft") != "1.21.1":
        raise AssertionError(
            "Bearer token could not read its assigned private build: "
            f"{status} {private_build}"
        )
    permission_scope = mysql(
        database_container,
        "SELECT modpacks FROM user_permissions WHERE user_id = 1;",
    ).split(",")
    if str(created_pack["id"]) not in permission_scope:
        raise AssertionError("Write API did not update Technic modpack permissions")

    exercise_build_updates(base_url, database_container, token, int(created_build["id"]))

    status, created_client = write_request_json(
        f"{base_url}/api/client",
        token,
        payload={"name": "CI Write Client", "uuid": "ci-write-client"},
    )
    if status != 201:
        raise AssertionError(
            f"Write API did not create a client: {status} {created_client}"
        )
    status, updated_client = write_request_json(
        f"{base_url}/api/client/ci-write-client",
        token,
        method="PUT",
        payload={"modpacks": [created_pack["id"]]},
    )
    if status != 200:
        raise AssertionError(
            f"Write API did not update a client: {status} {updated_client}"
        )

    status, tokens = write_request_json(
        f"{base_url}/api/token", token, method="GET"
    )
    if status != 200 or len(tokens.get("tokens", [])) != 1:
        raise AssertionError(f"Write API did not list user tokens: {status} {tokens}")

    status, new_token = write_request_json(
        f"{base_url}/api/token",
        token,
        payload={"name": "CI child token"},
    )
    if status != 201 or "plaintext" not in new_token.get("token", {}):
        raise AssertionError(f"Write API did not create a token: {status} {new_token}")
    child_id = new_token["token"]["id"]
    status, revoked = write_request_json(
        f"{base_url}/api/token/{child_id}", token, method="DELETE"
    )
    if status != 200:
        raise AssertionError(f"Write API did not revoke a token: {status} {revoked}")


def exercise_provider_links(application_container: str, token: str) -> None:
    """Link existing repository files through the image's authenticated write API."""
    command = """
import hashlib, io, sys, zipfile
from pathlib import Path
from unittest.mock import patch
from app import app
from models.database import transaction
from models.integration import ModrinthProvider
from models.maven import MavenArtifact, MavenMetadataClient, MavenRepository, MavenVersion
from models.modversion import Modversion

root = Path('/app/mods/ci-link')
root.mkdir()
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, 'w') as archive:
    archive.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0')
jar = buffer.getvalue()
hashes = {name: hashlib.new(name, jar).hexdigest() for name in ('sha1', 'sha512')}
jar_md5 = hashlib.md5(jar, usedforsecurity=False).hexdigest()
with zipfile.ZipFile(root / 'ci-link-old.zip', 'w') as archive:
    archive.writestr('mods/local-name.jar', jar)
(root / 'ci-link-copy.jar').write_bytes(jar)
originals = {path: path.read_bytes() for path in root.iterdir()}
zip_md5 = hashlib.md5(originals[root / 'ci-link-old.zip'], usedforsecurity=False).hexdigest()
with transaction() as cur:
    cur.execute("INSERT INTO mods (id, name, side) VALUES (910, 'ci-link', 'SERVER')")
    cur.execute('''INSERT INTO modversions (mod_id, version, mcversion, md5, jarmd5)
                   VALUES (910, 'old', '1.21.1', %s, NULL), (910, 'copy', '1.21.1', %s, %s)''',
                (zip_md5, zip_md5, jar_md5))

url = 'https://cdn.modrinth.com/data/PROJECT/versions/RELEASE/upstream.jar'
release = {'project_id': 'PROJECT', 'id': 'RELEASE', 'game_versions': ['1.21.1'],
           'loaders': ['fabric'], 'files': [{'filename': 'upstream.jar', 'url': url,
           'primary': True, 'size': len(jar), 'hashes': hashes}]}
responses = {
    '/project/PROJECT': {'id': 'PROJECT', 'slug': 'different-slug', 'project_type': 'mod',
                         'client_side': 'required', 'server_side': 'unsupported'},
    '/project/PROJECT/members': [{'user': {'username': 'CI'}}],
    '/version/RELEASE': release,
    '/version_file/' + hashes['sha512']: release,
}
client = app.test_client()
def link(suffix, payload=None, status=200, provider='modrinth'):
    response = client.open('/api/integration/' + provider + '/mod/ci-link' + suffix,
                           method='DELETE' if payload is None else 'PUT',
                           headers={'Authorization': 'Bearer ' + sys.argv[1]}, json=payload)
    assert response.status_code == status, (suffix, response.status_code, response.data)
    return response.get_json()

with patch.object(ModrinthProvider, '_request_json', side_effect=lambda path, **kw: responses[path]):
    assert link('', {'project_id': 'PROJECT'})['side'] == 'CLIENT'
    link('', {}, status=422, provider='maven')
    link('', status=422, provider='maven')
    old_link = link('/version/old', {'version_id': 'RELEASE'})
    assert old_link['integration_version_id'] == 'RELEASE' and old_link['jar_created']
    assert old_link['jarmd5'] == jar_md5 and old_link['jarfilesize'] == len(jar)
    assert not link('/version/old', {'match_by_hash': True})['jar_created']
    with patch('api_write.md5_repo_url', None):
        link('/version/copy', {'version_id': 'RELEASE'}, 409)

with transaction() as cur:
    cur.execute('''SELECT v.version, v.integration_version_id, v.md5, v.jarmd5,
                          s.provider, s.url, s.filename, s.md5 AS raw_md5, s.sha1, s.sha512, s.filesize
                   FROM modversions v LEFT JOIN modversion_download_sources s ON s.modversion_id = v.id
                   WHERE v.mod_id = 910 ORDER BY v.version''')
    copy, old = cur.fetchall()
assert copy['integration_version_id'] is None and copy['provider'] is None, copy
assert old == dict(version='old', integration_version_id='RELEASE', md5=zip_md5, jarmd5=jar_md5,
                   provider='MODRINTH', url=url, filename='upstream.jar', raw_md5=jar_md5,
                   filesize=len(jar), **hashes), old
originals[root / 'ci-link-old.jar'] = jar
local_id = old_link['id']
with transaction() as cur:
    cur.execute('INSERT INTO build_modversion (modversion_id, build_id) VALUES (%s, 1)', (local_id,))
    cur.execute('''INSERT INTO modversion_provider_ids (modversion_id, provider, project_id, version_id)
                   VALUES (%s, 'CURSEFORGE', '123', '456')''', (local_id,))

from models.build import Build
def linked_archive_path():
    versions = Build.get_by_id(1).get_modversions_api(include_download_overrides=True)
    return next(v.archive_jar_path for v in versions if v.id == local_id)

assert linked_archive_path() == 'local-name.jar'
with transaction() as cur:
    cur.execute('UPDATE modversions SET md5=%s WHERE id=%s', ('e'*32, local_id))
assert linked_archive_path() is None
with transaction() as cur:
    cur.execute('UPDATE modversions SET md5=%s WHERE id=%s', (zip_md5, local_id))

def verify_tracking(provider):
    with transaction() as cur:
        cur.execute("SELECT provider FROM modversion_provider_ids WHERE modversion_id = %s AND provider <> 'CURSEFORGE'", (local_id,))
        assert cur.fetchall() == ([dict(provider=provider)] if provider else [])
        cur.execute('SELECT provider FROM modversion_download_sources WHERE modversion_id = %s', (local_id,))
        assert not cur.fetchall()

repository = MavenRepository.new('CI link', 'https://example.invalid/maven/')
headers = {'Authorization': 'Bearer ' + sys.argv[1]}
def library(path):
    response = client.get('/api/mod/ci-link/' + path, headers=headers)
    assert response.status_code == 200, response.data
    return response.json

# Two Maven coordinates override only their Minecraft versions. Keep the
# installed Modrinth release and its original build/download metadata.
responses['/project/PROJECT/version'] = [
    dict(release, id='ALTERNATE', version_number='2', game_versions=['1.21.1', '1.7.10', '1.12.2'],
         files=[dict(release['files'][0], url=url.replace('RELEASE', 'ALTERNATE'))])
]
def attach(artifact, game, status=200):
    return link('', dict(repository_id=repository.id, group_id='test.group', artifact_id=artifact,
                         redistribution_confirmed=True, version_mode='FIXED', fixed_minecraft=game),
                status=status, provider='maven')

with patch.object(MavenMetadataClient, 'versions', return_value=['1.2', '1.3']), \
     patch.object(ModrinthProvider, '_request_json', side_effect=lambda path, **kw: responses[path]):
    first = attach('first', '1.21.1')['artifact']['id']
    second = attach('second', '1.7.10')['artifact']['id']
    attach('overlap', '1.7.10', 409)
    info = library('integration')
    assert info['mod']['integration_provider'] == 'MODRINTH' and info['mod']['maven_artifact_ids'] == [first, second], info
    installed = next(v for v in info['versions'] if v['id'] == local_id)
    assert installed['integration_provider'] == 'MODRINTH' and installed['integration_project_id'] == 'PROJECT', installed
    versions = library('integration-versions')['versions']
    assert sorted((v['provider'], v['project_id'], v['minecraft']) for v in versions) == sorted([
        ('MAVEN', str(first), ['1.21.1']), ('MAVEN', str(first), ['1.21.1']),
        ('MAVEN', str(second), ['1.7.10']), ('MAVEN', str(second), ['1.7.10']),
        ('MODRINTH', 'PROJECT', ['1.12.2'])
    ]), versions
    attached = [v for v in Build.get_by_id(1).get_modversions_api(include_download_overrides=True) if v.id == local_id]
    assert len(attached) == 1 and attached[0].archive_jar_path == 'local-name.jar', attached
    link('/version/copy', {'upstream_version': '1.2'}, 422, 'maven')
    with patch('api_write.md5_repo_url', None), patch.object(MavenMetadataClient, 'checksums', return_value=hashes):
        link('/version/copy', {'upstream_version': '1.2', 'maven_artifact_id': first}, provider='maven')
    stored = library('copy/integration')['version']
    assert stored['integration_provider'] == 'MAVEN' and stored['integration_project_id'] == str(first), stored
    link('/version/copy?maven_artifact_id=' + str(second), status=409, provider='maven')
    link('', status=422, provider='maven')
    link('?maven_artifact_id=' + str(second), provider='maven')
    assert library('copy/integration')['version']['integration_version_id'] == stored['integration_version_id']
    link('?maven_artifact_id=' + str(first), provider='maven')
    detached = library('copy/integration')['version']
    assert not (detached['integration_version_id'] or detached['integration_provider'] or detached['integration_project_id']), detached
    assert library('old/integration')['version']['integration_version_id'] == 'RELEASE'

release['files'][0]['hashes'] = dict(hashes, sha512='0'*128)
with patch.object(ModrinthProvider, '_request_json', side_effect=lambda path, **kw: responses[path]):
    link('/version/old', {'version_id': 'RELEASE'}, 422)
    forced = link('/version/old', {'version_id': 'RELEASE', 'force': True})
    assert forced['tracking_only'] and Modversion.get_by_integration(910, 'RELEASE').id == local_id
    verify_tracking('MODRINTH')
    assert link('/version/old')['integration_version_id'] is None
    verify_tracking(None)
    assert link('')['integration_provider'] is None

with patch.object(MavenMetadataClient, 'versions', return_value=['1.2', '1.3']):
    catalog = link('', dict(repository_id=repository.id, group_id='test.group',
                           artifact_id='different-name', redistribution_confirmed=True,
                           version_mode='FIXED', fixed_minecraft='1.21.1'), provider='maven')
artifact = catalog['artifact']
assert artifact['slug'] == 'ci-link' and artifact['mod_id'] == 910, artifact
mapping = next(row for row in catalog['versions'] if row['upstream_version'] == '1.2')
with patch.object(MavenMetadataClient, 'checksums', return_value=hashes):
    for selector in ({'mapping_id': mapping['id']}, {'upstream_version': '1.2'},
                     {'version_id': mapping['integration_version_id']}):
        result = link('/version/old', selector, provider='maven')
        assert not result['tracking_only'] and not result['jar_created']
        assert result['integration_version_id'] == mapping['integration_version_id']
    assert link('/version/old', provider='maven')['integration_version_id'] is None
    verify_tracking(None)
    assert MavenArtifact.get(artifact['id'])
with patch.object(MavenMetadataClient, 'checksums', return_value={'sha256': '0'*64}):
    payload = {'upstream_version': '1.3'}
    link('/version/old', payload, 422, 'maven')
    assert link('/version/old', dict(payload, force=True), provider='maven')['tracking_only']
    verify_tracking('MAVEN')
with patch.object(ModrinthProvider, '_request_json', side_effect=lambda path, **kw: responses[path]):
    assert link('', {'project_id': 'PROJECT'})['maven_artifact_ids'] == [artifact['id']]
    assert link('')['integration_provider'] == 'MAVEN'
    verify_tracking('MAVEN')
assert link('', provider='maven')['integration_provider'] is None
assert not MavenArtifact.get(artifact['id']) and not MavenVersion.get_all(artifact['id'])
assert MavenRepository.get(repository.id) and not Modversion.get_integration_version_ids(910)
verify_tracking(None)
with transaction() as cur:
    cur.execute('''SELECT ids.version_id FROM modversion_provider_ids ids
                   JOIN build_modversion b ON b.modversion_id = ids.modversion_id
                   WHERE b.build_id = 1 AND ids.modversion_id = %s AND ids.provider = 'CURSEFORGE' ''', (local_id,))
    assert cur.fetchall() == [dict(version_id='456')]
    cur.execute('DELETE FROM build_modversion WHERE build_id = 1 AND modversion_id = %s', (local_id,))
assert originals == {path: path.read_bytes() for path in root.iterdir()}

# Use the local Maven release in place of an upstream dependency. No calls
# to the original projects are allowed, even during graph preflight.
headers = {'Authorization': 'Bearer ' + sys.argv[1]}
release['files'][0]['hashes'] = hashes
release['dependencies'] = [
    {'dependency_type': 'required', 'project_id': project} for project in ('original', 'mixin')
]
def download(external, path):
    path.write_bytes(jar)
    return len(jar), jar_md5

with patch.object(ModrinthProvider, '_request_json', side_effect=lambda path, **kw: responses[path]), \
     patch.object(ModrinthProvider, 'download', side_effect=download) as fetch:
    project = client.post('/api/integration/modrinth/mod', headers=headers, json={'project_id': 'PROJECT'})
    assert project.status_code == 201, project.data
    slug = project.json['name']
    params = dict(integration_version_id='RELEASE', minecraft=['1.21.1'], modloader=['FABRIC'],
                  installed_jar_filename='+first.jar',
                  dependency_overrides={'original': 'ci-maven-mod', 'mixin': None})
    path = '/api/mod/' + slug + '/integration-versions'
    preview = client.post(path, headers=headers, json=dict(params, dry_run=True))
    assert preview.status_code == 200 and not preview.json['conflicts'], preview.data
    assert [row['action'] for row in preview.json['dependencies']] == ['replace', 'skip']
    fetch.assert_not_called()
    result = client.post(path, headers=headers, json=params)
    assert result.status_code == 201, result.data
    fetch.assert_called_once()
    metadata = client.get('/api/mod/' + slug + '/integration', headers=headers)
    assert [row['name'] for row in metadata.json['mod']['dependencies']] == ['ci-maven-mod']
    assert metadata.json['versions'][0]['source_hashes']['sha512'] == hashes['sha512']
    assert metadata.json['update_settings']['dependency_overrides'] == params['dependency_overrides']

    # Re-read the mod from MySQL as Update All does. Import the next release
    # without resubmitting the overrides or the JAR name.
    from types import SimpleNamespace
    from models.integration import ModIntegration
    from models.mod import Mod
    current = Mod.get_by_id(project.json['id'])
    assert current.integration_settings.installed_jar_filename == '+first.jar'
    assert current.integration_settings.dependency_overrides == params['dependency_overrides']
    again = client.post(path, headers=headers, json=dict(
        integration_version_id='RELEASE', minecraft=['1.21.1'], modloader=['FABRIC'], dry_run=True))
    assert again.json['already_imported'] and not again.json['dependencies'], again.data
    responses['/version/NEXT'] = dict(release, id='NEXT', version_number='2')
    updated = ModIntegration.materialize(
        current, SimpleNamespace(minecraft='1.21.1', modloader='FABRIC'),
        'NEXT', 7, '/app/mods',
    )
    assert updated.created and fetch.call_count == 2
    with transaction() as cur:
        cur.execute('SELECT archive_jar_path, archive_md5 FROM modversion_download_overrides WHERE modversion_id=%s',
                    (updated.version.id,))
        assert cur.fetchone() == dict(archive_jar_path='+first.jar', archive_md5=updated.version.md5)
    with zipfile.ZipFile(Path('/app/mods') / slug / f'{slug}-{updated.version.version}.zip') as z:
        assert z.namelist() == ['mods/+first.jar'], z.namelist()
    metadata = client.get('/api/mod/' + slug + '/integration', headers=headers)
    assert [row['name'] for row in metadata.json['mod']['dependencies']] == ['ci-maven-mod']
    assert len(metadata.json['versions']) == 2

    # Verified links cannot retain an upstream source for a different JAR.
    version_url = '/api/mod/' + slug + '/' + updated.version.version
    changed = client.put(version_url, headers=headers, json={'jarmd5': 'e' * 32})
    assert changed.status_code == 409, changed.data
    unchanged = client.put(version_url, headers=headers, json={'jarmd5': jar_md5})
    assert unchanged.status_code == 200 and unchanged.json['jarfilesize'] == len(jar), unchanged.data

    # Two releases share a display version. The second local name stays
    # occupied when disconnected, including the provider-ID suffix.
    responses['/version/DUP'] = dict(release, id='DUP', version_number='2')
    duplicate = dict(integration_version_id='DUP', minecraft=['1.21.1'], modloader=['FABRIC'])
    def unlink_release(name):
        result = client.delete('/api/integration/modrinth/mod/' + slug + '/version/' + name, headers=headers)
        assert result.status_code == 200, result.data
    first = client.post(path, headers=headers, json=duplicate)
    assert first.status_code == 201, first.data
    unlink_release(first.json['version'])
    second = client.post(path, headers=headers, json=duplicate)
    assert second.status_code == 201, second.data
    assert len({first.json['version'], second.json['version'], updated.version.version}) == 3
    for response in (first, second):
        detail = client.get('/api/mod/' + slug + '/' + response.json['version'] + '/integration', headers=headers)
        assert detail.status_code == 200, detail.data

    # Clearing both settings must outlive unlinking the latest version.
    responses['/version/DEFAULT'] = dict(release, id='DEFAULT', version_number='4')
    reset = dict(duplicate, integration_version_id='DEFAULT', installed_jar_filename='',
                 dependency_overrides={}, resolve_dependencies=False)
    preview = client.post(path, headers=headers, json=dict(reset, dry_run=True))
    assert preview.status_code == 200 and 'ci-maven-mod' in str(preview.json['warnings']), preview.data
    default = client.post(path, headers=headers, json=reset)
    assert default.status_code == 201, default.data
    unlink_release(default.json['version'])
    settings = Mod.get_by_id(current.id).integration_settings
    assert not settings.installed_jar_filename and not settings.dependency_overrides

    detached = client.delete('/api/integration/modrinth/mod/' + slug, headers=headers)
    assert detached.status_code == 200, detached.data
    cleared = Mod.get_by_id(project.json['id']).integration_settings
    assert not cleared.dependency_overrides and not cleared.installed_jar_filename

    # An Update All worker may still hold the project it read before unlink.
    # Its downloaded release must not restore the link or leave any files.
    from models.mod_integration_settings import IntegrationChangedError
    folder = Path('/app/mods') / slug
    retained = set(folder.iterdir())
    responses['/version/STALE'] = dict(release, id='STALE', version_number='3')
    try:
        ModIntegration.materialize(
            current, SimpleNamespace(minecraft='1.21.1', modloader='FABRIC'),
            'STALE', 7, '/app/mods',
        )
    except IntegrationChangedError:
        pass
    else:
        raise AssertionError('A stale release was attached after unlink')
    assert set(folder.iterdir()) == retained and not Modversion.get_integration_version_ids(current.id)

    from models.build import Build
    from models.build_modversion import Build_modversion
    from models.integration import IntegrationError

    def upstream(pid, number, requires=()):
        responses['/project/' + pid] = dict(responses['/project/PROJECT'], id=pid, slug='ci-' + pid.lower())
        responses['/project/' + pid + '/members'] = responses['/project/PROJECT/members']
        dependencies = [dict(dependency_type='required', project_id=d, version_id=d + '1') for d in requires]
        version = dict(release, project_id=pid, id=pid + str(number), version_number=str(number),
                       dependencies=dependencies)
        responses['/version/' + version['id']] = version
        responses['/project/' + pid + '/version'] = [version]

    def new_build(name):
        with transaction() as cur:
            cur.execute("INSERT INTO builds(modpack_id,version,minecraft,modloader) "
                        "SELECT id,%s,'1.21.1','FABRIC' FROM modpacks LIMIT 1", (name,))
            build_id = cur.lastrowid
        return Build.get_by_id(build_id)

    def members(build):
        with transaction() as cur:
            cur.execute('''SELECT m.name FROM build_modversion b JOIN modversions v ON v.id=b.modversion_id
                           JOIN mods m ON m.id=v.mod_id WHERE b.build_id=%s''', (build.id,))
            return {row['name'] for row in cur.fetchall()}

    def add_version(pid, number, build, **options):
        mod, _ = ModIntegration.import_project('MODRINTH', pid, 7)
        return ModIntegration.materialize(mod, build, pid + str(number), 7, '/app/mods', **options).version

    def assign(v, build):
        Modversion.add_modversion_to_selected_build(v.id, v.mod_id, build.id, '0', '0')

    # Finish a second build's assignment between the dependency commit
    # and a failing parent download. Only the unused sibling should disappear.
    upstream('CHILD', 1)
    upstream('SIBLING', 1)
    upstream('PARENT', 1, ['CHILD', 'SIBLING'])
    other = new_build('ci-other')
    def fail_parent(external, file):
        if external.project_id == 'PARENT':
            child = Mod.get_by_integration('MODRINTH', 'CHILD')
            assign(Modversion.get_by_integration(child.id, 'CHILD1'), other)
            raise IntegrationError('Simulated parent download failure')
        return download(external, file)
    with patch.object(ModrinthProvider, 'download', side_effect=fail_parent):
        try:
            add_version('PARENT', 1, new_build('ci-failed'))
        except IntegrationError as error:
            assert 'Simulated parent' in str(error), error
        else:
            raise AssertionError('Expected the parent import to fail')
    assert members(other) == {'ci-child'}
    assert {p.suffix for p in Path('/app/mods/ci-child').iterdir()} == {'.jar', '.zip'}
    assert not Mod.get_by_integration('MODRINTH', 'SIBLING')
    assert not list(Path('/app/mods/ci-sibling').glob('*'))

    # A dropdown change must install the same requirements as Add Mod.
    upstream('APP', 1)
    upstream('APP', 2, ['EXTRA'])
    upstream('EXTRA', 1)
    single = new_build('ci-single')
    old = add_version('APP', 1, single)
    assign(old, single)
    latest = add_version('APP', 2, single)
    Modversion.update_modversion_in_build(old.id, latest.id, single.id)
    assert members(single) == {'ci-app', 'ci-extra'}, members(single)

    # Updating the library alone still respects the parent pack's fork.
    upstream('UPPER', 1, ['MIDDLE'])
    upstream('MIDDLE', 1, ['ORIGINAL'])
    upstream('ORIGINAL', 1)
    pack = new_build('ci-pack')
    assign(add_version('UPPER', 1, pack, dependency_overrides={'ORIGINAL': 'ci-maven-mod'}), pack)
    upstream('MIDDLE', 2, ['ORIGINAL'])
    replacement = add_version('MIDDLE', 2, pack)
    previous = Modversion.get_by_integration(replacement.mod_id, 'MIDDLE1')
    assert Build_modversion.update_all_compatible(
        pack.id, {replacement.mod_id: replacement.id}, expected_versions={replacement.mod_id: previous.id}
    ) == 1
    assert members(pack) == {'ci-maven-mod', 'ci-middle', 'ci-upper'}, members(pack)
    assert not Mod.get_by_integration('MODRINTH', 'ORIGINAL')

    # One project publishes the same release number for Forge and Paper.
    # Importing the plugin first must leave the ordinary mod slug available.
    upstream('MIXED', 1)
    responses['/project/MIXED'].update(loaders=['forge', 'paper'], server_side='required')
    forge = responses['/version/MIXED1']
    forge['loaders'] = ['forge']
    paper = dict(forge, id='PAPER1', loaders=['paper'])
    responses['/version/PAPER1'] = paper
    responses['/project/MIXED/version'].append(paper)
    variants = [('PLUGIN', 'ci-mixed-plugin', 'PAPER1', 'plugins'), ('MOD', 'ci-mixed', 'MIXED1', 'mods')]
    for kind, slug, _, _ in variants:
        added = client.post('/api/integration/modrinth/mod', headers=headers,
                            json=dict(project_id='MIXED', modtype=kind))
        assert added.status_code == 201, added.data
        row = added.json
        assert (row['name'], row['modtype'], row['integration_provider'], row['integration_project_id']) == (
            slug, kind, 'MODRINTH', 'MIXED'), row
        if kind == 'PLUGIN':
            assert row['side'] == 'SERVER' and 'MIXED' not in Mod.get_integration_project_ids('MODRINTH')

    for kind, slug, release_id, directory in variants:
        entry = Mod.get_by_integration('MODRINTH', 'MIXED', plugin=kind == 'PLUGIN')
        assert (entry.name, entry.modtype, entry.integration_provider, entry.integration_project_id) == (
            slug, kind, 'MODRINTH', 'MIXED')
        path = '/api/mod/' + slug + '/integration-versions'
        catalog = client.get(path, headers=headers)
        assert catalog.status_code == 200, catalog.data
        assert [v['integration_version_id'] for v in catalog.json['versions']] == [release_id], catalog.data
        imported = client.post(path, headers=headers,
                               json=dict(integration_version_id=release_id, minecraft=['1.21.1']))
        assert imported.status_code == 201, imported.data
        base = slug + '-' + imported.json['version']
        with zipfile.ZipFile(Path('/app/mods') / slug / (base + '.zip')) as archive:
            installed = directory + '/' + base + '.jar'
            assert archive.namelist() == [installed] and archive.read(installed) == jar, archive.namelist()

    detached = client.delete('/api/integration/modrinth/mod/ci-mixed-plugin', headers=headers)
    assert detached.status_code == 200 and detached.json['integration_provider'] is None, detached.data
    assert not Mod.get_by_integration('MODRINTH', 'MIXED', plugin=True)
    remaining = client.get('/api/mod/ci-mixed/integration', headers=headers)
    assert remaining.status_code == 200, remaining.data
    assert remaining.json['mod']['integration_project_id'] == 'MIXED', remaining.data
    assert [v['integration_version_id'] for v in remaining.json['versions']] == ['MIXED1'], remaining.data
"""
    docker("exec", "--interactive", application_container, "python", "-", token,
           input=command, timeout=90)


def exercise_mod_file_deletion(
    base_url: str, database_container: str, application_container: str, token: str
) -> None:
    """Exercise both deletion entry points against the actual repository volume."""
    from deployment_smoke import login, post_form

    mysql(
        database_container,
        """INSERT INTO mods (id, name) VALUES (900, 'ci-delete');
           INSERT INTO modversions (id, mod_id, version, md5, jarmd5) VALUES
               (900, 900, '1.0', MD5('fixture'), MD5('fixture')),
               (901, 900, '1.0', MD5('fixture'), MD5('fixture')),
               (902, 900, '2.0', MD5('fixture'), MD5('fixture')),
               (903, 900, 'keep', MD5('fixture'), MD5('fixture')),
               (904, 900, 'manual', MD5('fixture'), MD5('fixture'));
           INSERT INTO build_modversion (modversion_id, build_id) VALUES (902, 1);""",
    )
    directory = "/app/mods/ci-delete"
    retained = {"ci-delete-keep.jar", "ci-delete-keep.zip", "ci-delete-manual.jar",
                "ci-delete-manual.zip", "unrelated.zip"}
    second = {"ci-delete-2.0.jar", "ci-delete-2.0.zip"}
    originals = retained | second | {"ci-delete-1.0.jar", "ci-delete-1.0.zip"}
    with tempfile.TemporaryDirectory() as staging:
        for filename in originals:
            Path(staging, filename).write_bytes(b"fixture")
        docker("cp", staging, f"{application_container}:{directory}")

    def check_files(expected):
        result = docker("exec", application_container, "ls", "-1A", directory, capture_output=True)
        actual = set(result.stdout.splitlines())
        if actual != expected:
            raise AssertionError(f"Expected repository files {expected}, found {actual}")

    def delete_version(path, expected_status):
        status, result = write_request_json(
            f"{base_url}/api/mod/ci-delete/{path}", token, method="DELETE"
        )
        if status != expected_status:
            raise AssertionError(f"Deleting {path} returned HTTP {status}: {result}")

    delete_version("1.0?delete_files=true", 409)
    delete_version("2.0?delete_files=true", 409)
    delete_version("keep?delete_files=false", 200)
    browser, csrf = login(base_url)
    form_url = f"{base_url}/modversion/900"
    with browser.open(form_url, timeout=5) as response:
        if not re.search(rb'<input[^>]*name="delete_files"[^>]*\bchecked\b', response.read()):
            raise AssertionError("File deletion was not checked by default")
    # Unchecked checkboxes are omitted from the browser's submission.
    post_form(browser, form_url, {
        "_csrf_token": csrf, "deleteversion_submit": "1", "delete_id": "904",
    })
    # Another database row still refers to the same pair of 1.0 files.
    post_form(browser, form_url, {
        "_csrf_token": csrf, "deleteversion_submit": "1", "delete_id": "900", "delete_files": "1",
    })
    check_files(originals)
    version_ids = mysql(
        database_container, "SELECT id FROM modversions WHERE mod_id = 900 ORDER BY id;"
    ).splitlines()
    if version_ids != ["901", "902"]:
        raise AssertionError(f"Unexpected surviving mod versions: {version_ids}")

    delete_version("1.0", 200)
    check_files(retained | second)
    post_form(browser, form_url, {
        "_csrf_token": csrf, "deletemod_submit": "1", "mod_delete_id": "900", "delete_files": "1",
    })
    check_files(retained)
    if mysql(
        database_container,
        "SELECT id FROM mods WHERE id = 900; SELECT id FROM modversions WHERE mod_id = 900;",
    ):
        raise AssertionError("Management left the deleted mod or its versions in the database")


def exercise_tracking_only_delivery(application_container: str) -> None:
    """Check all three delivery queries with stale provider URLs and a manual override."""
    command = """
from models.bootstrap_manifest import BootstrapManifest
from models.build import Build
from models.database import transaction
from models.distribution import DistributionExport
from models.mcinstance import MCInstanceExport

with transaction() as cur:
    cur.execute("INSERT INTO builds (modpack_id, version) SELECT id, 'ci-tracking' FROM modpacks LIMIT 1")
    build_id = cur.lastrowid
    cur.execute("INSERT INTO maven_repositories (name, base_url) VALUES ('ci-tracking', 'https://provider.invalid/')")
    cur.execute('''INSERT INTO maven_artifacts (repository_id, group_id, artifact_id, slug, title, solderpy_loader_direct)
                   VALUES (%s, 'ci', 'test', 'ci-maven', 'CI Maven', 1)''', (cur.lastrowid,))
    artifact_id = cur.lastrowid
    cur.execute('''INSERT INTO maven_versions (maven_artifact_id, upstream_version, integration_version_id)
                   VALUES (%s, '1.2', 'external')''', (artifact_id,))
    for slug, provider in [('ci-maven', 'MAVEN'), ('ci-modrinth', 'MODRINTH'), ('ci-verified', 'MODRINTH')]:
        project = str(artifact_id) if provider == 'MAVEN' else slug
        cur.execute("INSERT INTO mods (name, integration_provider, integration_project_id) VALUES (%s, %s, %s)",
                    (slug, 'MODRINTH', slug))
        mod_id = cur.lastrowid
        if provider == 'MAVEN':
            cur.execute("UPDATE maven_artifacts SET mod_id = %s WHERE id = %s", (mod_id, artifact_id))
        cur.execute('''INSERT INTO modversions (mod_id, version, integration_version_id, md5, jarmd5)
                       VALUES (%s, 'local', 'external', MD5('zip'), MD5('jar'))''', (mod_id,))
        version_id = cur.lastrowid
        cur.execute("INSERT INTO build_modversion (build_id, modversion_id) VALUES (%s, %s)", (build_id, version_id))
        cur.execute('''INSERT INTO modversion_download_sources (modversion_id, provider, url, filename)
                       VALUES (%s, %s, 'https://provider.invalid/file.jar', 'file.jar')''', (version_id, provider))
        cur.execute('''INSERT INTO modversion_provider_ids (modversion_id, provider, project_id, version_id)
                       VALUES (%s, %s, %s, 'external')''',
                    (version_id, provider if slug != 'ci-verified' else 'CURSEFORGE', project))
        cur.execute('''INSERT INTO modversion_download_overrides (modversion_id, jar_url)
                       VALUES (%s, 'https://manual.invalid/file.jar')''', (version_id,))

build = Build.get_by_id(build_id)
bootstrap = build.get_modversions_api(include_download_overrides=True, include_download_sources=True)
_, exported = MCInstanceExport.load(build_id)
for rows in (bootstrap, exported, DistributionExport.load_packages(build_id)):
    maven, modrinth, verified = rows
    assert verified.integration_version_id == 'external' and verified.download_source_url
    for local in (maven, modrinth):
        assert not (local.integration_project_id or local.integration_provider or local.integration_version_id), local
        assert not local.download_source_url
assert exported[1].tracking_modrinth_project_id == 'ci-modrinth'
for local in bootstrap[:2]:
    download = BootstrapManifest._download(local, 'https://local.invalid/mods/', 'MOD', {})
    assert [s['provider'] for s in download['sources']] == ['override', 'solder']
with transaction() as cur:
    cur.execute("DELETE FROM modversion_provider_ids WHERE modversion_id = %s AND provider = 'MAVEN'", (bootstrap[0].id,))
assert build.get_modversions_api(include_download_sources=True)[0].download_source_url
with transaction() as cur:
    cur.execute("UPDATE maven_artifacts SET solderpy_loader_direct = 0 WHERE id = %s", (artifact_id,))
assert not build.get_modversions_api(include_download_sources=True)[0].download_source_url
"""
    docker("exec", "--interactive", application_container, "python", "-", input=command, timeout=60)


def wait_for_application(container: str, endpoint: str) -> None:
    # Allow a full 60-second health interval plus startup and polling time.
    deadline = time.monotonic() + 90
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            request_json(endpoint)
            health = docker(
                "inspect", "--format", "{{.State.Health.Status}}", container,
                capture_output=True,
            ).stdout.strip()
            if health == "healthy":
                return
            last_error = AssertionError(f"Docker health status: {health}")
        except (AssertionError, OSError, ValueError, urllib.error.URLError) as error:
            last_error = error
        if not container_running(container):
            raise RuntimeError(f"solder.py exited before becoming ready: {last_error}")
        time.sleep(1)
    raise TimeoutError(f"solder.py did not become ready: {last_error}")


def exercise_database_api(base_url: str, token: str) -> None:
    key = request_json(f"{base_url}/api/verify/ci-api-key-not-a-secret")
    if key.get("valid") != "Key validated." or key.get("name") != "CI key":
        raise AssertionError(f"API key fixture was not readable: {key}")

    client = urllib.parse.quote("ci-client-id-not-a-secret")
    modpacks = request_json(f"{base_url}/api/modpack?cid={client}")
    expected_client_packs = {
        "ci-example-pack": "CI Example Pack",
        "ci-private-pack": "CI Private Pack",
        "ci-api-variants": "CI API Variants",
    }
    if modpacks.get("modpacks") != expected_client_packs:
        raise AssertionError(f"Modpack fixture was not readable: {modpacks}")

    public_modpacks = request_json(f"{base_url}/api/modpack")
    if public_modpacks.get("modpacks") != {
        "ci-example-pack": "CI Example Pack",
        "ci-api-variants": "CI API Variants",
    }:
        raise AssertionError(f"Public modpack visibility was incorrect: {public_modpacks}")

    modpack = request_json(f"{base_url}/api/modpack/ci-example-pack?cid={client}")
    if modpack.get("builds") != ["1.0"]:
        raise AssertionError(f"Build fixture was not readable: {modpack}")

    manifest = request_json(
        f"{base_url}/api/modpack/ci-example-pack/1.0?cid={client}"
    )
    if manifest.get("minecraft") != "1.21.1":
        raise AssertionError(f"Build metadata was not readable: {manifest}")
    if [mod.get("name") for mod in manifest.get("mods", [])] != ["ci-example-mod"]:
        raise AssertionError(f"Mod-version fixture was not readable: {manifest}")

    hidden = request_json(f"{base_url}/api/modpack/ci-hidden-pack")
    if hidden.get("name") != "ci-hidden-pack":
        raise AssertionError(f"Hidden public pack was not reachable by slug: {hidden}")

    private_url = f"{base_url}/api/modpack/ci-private-pack"
    private_status, _ = request_json_with_status(private_url)
    if private_status != 404:
        raise AssertionError("Private modpack was exposed without credentials")
    private_pack = request_json(f"{private_url}?cid={client}")
    if private_pack.get("name") != "ci-private-pack":
        raise AssertionError(f"CID did not grant private-pack access: {private_pack}")
    private_by_key = request_json(
        f"{private_url}?k=ci-api-key-not-a-secret"
    )
    if private_by_key.get("name") != "ci-private-pack":
        raise AssertionError(f"API key did not grant private-pack access: {private_by_key}")

    variant_url = f"{base_url}/api/modpack/ci-api-variants"
    private_build_status, _ = request_json_with_status(
        f"{variant_url}/private"
    )
    if private_build_status != 404:
        raise AssertionError("Private build was exposed without credentials")
    request_json(f"{variant_url}/private?cid={client}")
    request_json(f"{variant_url}/private?k=ci-api-key-not-a-secret")

    unpublished_status, _ = request_json_with_status(
        f"{variant_url}/unpublished?k=ci-api-key-not-a-secret"
    )
    if unpublished_status != 404:
        raise AssertionError("Unpublished build was exposed through an API key")

    hyphenated = request_json(f"{variant_url}/1.20.1-beta-2")
    if hyphenated.get("id") != 22 or hyphenated.get("forge") != "47.3.0":
        raise AssertionError(f"Hyphenated build was parsed incorrectly: {hyphenated}")
    example_mod = next(
        (
            mod
            for mod in hyphenated.get("mods", [])
            if mod.get("name") == "ci-example-mod"
        ),
        {},
    )
    if example_mod.get("filesize") != 1024:
        raise AssertionError(f"Build manifest parity fields are missing: {hyphenated}")

    optional = request_json(f"{variant_url}/1.20.1-beta-2-optional")
    if optional.get("id") != 22:
        raise AssertionError(f"Optional build suffix was parsed incorrectly: {optional}")
    server = request_json(f"{variant_url}/1.20.1-beta-2-server")
    if server.get("id") != 22:
        raise AssertionError(f"Server build suffix was parsed incorrectly: {server}")

    server_query = request_json(
        f"{variant_url}/recommended?target=server&optional=true"
    )
    if server_query.get("version") != "1.20.1-beta-2":
        raise AssertionError(f"Recommended channel was not resolved: {server_query}")
    if server_query.get("target") != "server" or not server_query.get("optional"):
        raise AssertionError(f"Server manifest metadata was missing: {server_query}")
    if len(server_query.get("manifest_hash", "")) != 64:
        raise AssertionError(f"Server manifest hash was missing: {server_query}")
    expected_server_mods = {
        "ci-example-mod": ("BOTH", False),
        "ci-optional-both": ("BOTH", True),
        "ci-optional-server": ("SERVER", True),
        "ci-server-only": ("SERVER", False),
    }
    actual_server_mods = {
        mod["name"]: (mod.get("side"), mod.get("optional"))
        for mod in server_query.get("mods", [])
    }
    if actual_server_mods != expected_server_mods:
        raise AssertionError(
            f"Server/optional filtering was incorrect: {server_query}"
        )
    server_only = next(
        mod
        for mod in server_query["mods"]
        if mod["name"] == "ci-server-only"
    )
    if server_only.get("modtype") != "MOD":
        raise AssertionError(f"Mod type was missing from manifest: {server_only}")
    if [dependency["name"] for dependency in server_only.get("dependencies", [])] != [
        "ci-example-mod"
    ]:
        raise AssertionError(f"Dependencies were missing from manifest: {server_only}")

    comparison_url = f"{variant_url}/latest?target=server&from=previous"
    for endpoint in (
        f"{base_url}/api/mod",
        f"{base_url}/api/mod/ci-example-mod?cid={client}&k=ci-api-key-not-a-secret",
        f"{base_url}/api/mod/ci-example-mod/1.0",
        comparison_url,
    ):
        if request_json_with_status(endpoint)[0] != 401:
            raise AssertionError(f"Management read did not require a bearer token: {endpoint}")
    comparison = request_json(comparison_url, token=token).get("changes", {})
    if [mod["name"] for mod in comparison.get("added", [])] != [
        "ci-server-only"
    ]:
        raise AssertionError(f"Server additions were incorrect: {comparison}")
    if [
        change["to"]["name"] for change in comparison.get("updated", [])
    ] != ["ci-example-mod"]:
        raise AssertionError(f"Server updates were incorrect: {comparison}")
    if [mod["name"] for mod in comparison.get("removed", [])] != [
        "ci-removed-server"
    ]:
        raise AssertionError(f"Server removals were incorrect: {comparison}")

    mods = request_json(f"{base_url}/api/mod", token=token)
    if mods.get("mods", {}).get("ci-example-mod") != "CI Example Mod":
        raise AssertionError(f"Mod catalogue was not readable: {mods}")

    private_note_mod = request_json(f"{base_url}/api/mod/ci-example-mod", token=token)
    if "notes" in private_note_mod:
        raise AssertionError("Private management notes were exposed by the read API")

    server_mod = request_json(f"{base_url}/api/mod/ci-server-only", token=token)
    if server_mod.get("side") != "SERVER" or server_mod.get("modtype") != "MOD":
        raise AssertionError(f"Mod extension metadata was missing: {server_mod}")
    if [dependency["id"] for dependency in server_mod.get("dependencies", [])] != [1]:
        raise AssertionError(f"Mod dependencies were missing: {server_mod}")

    optional_server_version = request_json(
        f"{base_url}/api/mod/ci-optional-server/1.0", token=token
    )
    optional_memberships = optional_server_version.get("builds", [])
    if len(optional_memberships) != 1 or not optional_memberships[0].get("optional"):
        raise AssertionError(
            "Build-specific optional status was missing: "
            f"{optional_server_version}"
        )

    mod_version = request_json(f"{base_url}/api/mod/ci-example-mod/1.0", token=token)
    expected_url = "https://example.invalid/mods/ci-example-mod/ci-example-mod-1.0.zip"
    if mod_version.get("url") != expected_url:
        raise AssertionError(f"Mod-version URL was incorrect: {mod_version}")
    # A full-access token sees private memberships, but never unpublished build 24.
    published_ids = [build["id"] for build in mod_version.get("builds", [])]
    if published_ids != [1, 20, 21, 22, 23]:
        raise AssertionError(
            f"Mod-version published build memberships were incorrect: {mod_version}"
        )


def stage_legacy_mcil_package(
    application_container: str, database_container: str
) -> str:
    jar_data = b"legacy Technic Solder JAR"
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("mods/upstream-name.jar", jar_data)
        archive.writestr("config/legacy.cfg", b"enabled=true")
    package_data = package.getvalue()
    package_md5 = hashlib.md5(
        package_data, usedforsecurity=False
    ).hexdigest()
    jar_md5 = hashlib.md5(jar_data, usedforsecurity=False).hexdigest()

    destination = "/app/mods/ci-parent-mod"
    docker("exec", application_container, "mkdir", "-p", destination)
    with tempfile.TemporaryDirectory() as directory:
        package_path = Path(directory, "ci-parent-mod-1.21.1-1.0.zip")
        package_path.write_bytes(package_data)
        docker(
            "cp",
            str(package_path),
            f"{application_container}:{destination}/{package_path.name}",
        )
    mysql(
        database_container,
        "UPDATE modversions "
        f"SET md5 = '{package_md5}', jarmd5 = NULL, filesize = {len(package_data)} "
        "WHERE id = 3;",
    )
    return jar_md5


def exercise_synthetic_user_login(
    base_url: str,
    database_container: str,
    application_container: str,
    expected_legacy_jar_md5: str,
) -> None:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, file_pointer, code, message, headers, url):
            return None

    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cookies), NoRedirect
    )
    with opener.open(f"{base_url}/login", timeout=5) as response:
        login_page = response.read()
    token_match = re.search(
        rb'name="_csrf_token" value="([^"]+)"', login_page
    )
    if token_match is None:
        raise AssertionError("The login form did not include a CSRF token")
    csrf_token = token_match.group(1).decode("ascii")

    def form_data(values: dict[str, str]) -> bytes:
        submitted = dict(values)
        submitted["_csrf_token"] = csrf_token
        return urllib.parse.urlencode(submitted).encode()

    request = urllib.request.Request(
        f"{base_url}/login",
        data=form_data(
            {
                "username": "ci-user",
                "password": "ci-password",
            }
        ),
        method="POST",
    )
    try:
        opener.open(request, timeout=5)  # nosec B310
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/":
            raise AssertionError(
                f"Synthetic user login returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Synthetic user login did not redirect after success")

    upgraded_password = mysql(
        database_container,
        "SELECT password LIKE '$argon2id$%' FROM users WHERE username = 'ci-user';",
    )
    if upgraded_password != "1":
        raise AssertionError(
            "A successful legacy login did not upgrade the password to Argon2id"
        )

    with opener.open(f"{base_url}/", timeout=5) as response:
        dashboard_page = response.read()
        if response.status != 200:
            raise AssertionError("The management dashboard did not load")

    # Authentication intentionally clears the anonymous pre-login session,
    # including its CSRF token. Continue with the freshly authenticated token
    # rendered into the dashboard instead of reusing the login-form token.
    token_match = re.search(
        rb'name="_csrf_token" value="([^"]+)"', dashboard_page
    )
    if token_match is None:
        raise AssertionError("The dashboard did not include a fresh CSRF token")
    csrf_token = token_match.group(1).decode("ascii")

    with opener.open(f"{base_url}/integrations", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The integrations page did not load")

    with opener.open(f"{base_url}/mainsettings", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The environment settings page did not load")

    with opener.open(
        f"{base_url}/integrations/manifest/export", timeout=5
    ) as response:
        if response.status != 200:
            raise AssertionError(
                "The integration manifest export did not return HTTP 200"
            )
        disposition = response.headers.get("Content-Disposition", "")
        if "solder.py-integration-manifest.json" not in disposition:
            raise AssertionError(
                f"The integration export filename was incorrect: {disposition}"
            )
        integration_manifest = json.loads(response.read())
    if (
        integration_manifest.get("format") != "solder.py-integration-manifest"
        or integration_manifest.get("version") != 1
    ):
        raise AssertionError(
            f"The integration export header was invalid: {integration_manifest}"
        )
    maven_entries = [
        entry
        for entry in integration_manifest.get("mods", [])
        if entry.get("provider") == "maven"
    ]
    if (
        len(maven_entries) != 1
        or maven_entries[0].get("artifact_id") != "ci-maven-mod"
        or maven_entries[0].get("repository", {}).get("name") != "CI Maven"
    ):
        raise AssertionError(
            f"The Maven integration was not portable: {integration_manifest}"
        )

    with opener.open(f"{base_url}/modversion/3/manage/3", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The version management page did not load")

    mcil_jar_request = urllib.request.Request(
        f"{base_url}/modversion/3/manage/3",
        data=form_data({"jar_action_submit": "1"}),
        method="POST",
    )
    try:
        opener.open(mcil_jar_request, timeout=10)
    except urllib.error.HTTPError as error:
        if (
            error.code != 302
            or error.headers.get("Location") != "/modversion/3/manage/3"
        ):
            raise AssertionError(
                f"Creating a legacy MCIL JAR returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Creating a legacy MCIL JAR did not redirect")

    stored_jar_md5 = mysql(
        database_container,
        "SELECT jarmd5 FROM modversions WHERE id = 3;",
    )
    if stored_jar_md5 != expected_legacy_jar_md5:
        raise AssertionError(
            f"The converted MCIL JAR MD5 was not stored: {stored_jar_md5}"
        )
    stored_jar_size = mysql(
        database_container,
        "SELECT jarfilesize FROM modversions WHERE id = 3;",
    )
    if int(stored_jar_size) != len(b"legacy Technic Solder JAR"):
        raise AssertionError(
            f"The converted MCIL JAR size was not stored: {stored_jar_size}"
        )
    artifact_hash = subprocess.check_output(
        [
            "docker",
            "exec",
            application_container,
            "md5sum",
            "/app/mods/ci-parent-mod/ci-parent-mod-1.21.1-1.0.jar",
        ],
        text=True,
    ).split()[0]
    if artifact_hash != expected_legacy_jar_md5:
        raise AssertionError(f"The converted MCIL JAR was incorrect: {artifact_hash}")

    with opener.open(f"{base_url}/modversion/3/manage/3", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The converted version page did not load")

    dependency_request = urllib.request.Request(
        f"{base_url}/modversion/3",
        data=form_data(
            {"dependency_mod_id": "2", "adddependency_submit": "1"}
        ),
        method="POST",
    )
    try:
        opener.open(dependency_request, timeout=5)
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/modversion/3":
            raise AssertionError(
                f"Adding a required dependency returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Adding a required dependency did not redirect")

    with opener.open(f"{base_url}/modversion/3", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The configured dependency page did not load")

    add_parent_request = urllib.request.Request(
        f"{base_url}/modpackbuild/1",
        data=form_data(
            {
                "modversion": "3",
                "modnames": "3",
                "add_mod_submit": "1",
            }
        ),
        method="POST",
    )
    try:
        opener.open(add_parent_request, timeout=5)
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/modpackbuild/1":
            raise AssertionError(
                f"Adding a mod with dependencies returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Adding a mod with dependencies did not redirect")

    selected_build_mods = mysql(
        database_container,
        """SELECT GROUP_CONCAT(
                      CONCAT(modversions.mod_id, ':', modversions.id, ':',
                             build_modversion.optional)
                      ORDER BY modversions.mod_id SEPARATOR ',')
           FROM build_modversion
           INNER JOIN modversions
               ON build_modversion.modversion_id = modversions.id
           WHERE build_modversion.build_id = 1
             AND modversions.mod_id IN (1, 2, 3);""",
    )
    if selected_build_mods != "1:1:0,2:4:0,3:3:0":
        raise AssertionError(
            "Management did not add the parent and newest matching required "
            f"dependency to the build: {selected_build_mods}"
        )

    update_all_request = urllib.request.Request(
        f"{base_url}/modpackbuild/1",
        data=form_data(
            {"update_all_mods_submit": "1"}
        ),
        method="POST",
    )
    try:
        opener.open(update_all_request, timeout=5)
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/modpackbuild/1":
            raise AssertionError(
                f"Updating all build mods returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Updating all build mods did not redirect")

    updated_dependency = mysql(
        database_container,
        """SELECT build_modversion.modversion_id
           FROM build_modversion
           INNER JOIN modversions
               ON build_modversion.modversion_id = modversions.id
           WHERE build_modversion.build_id = 1
             AND modversions.mod_id = 2;""",
    )
    if updated_dependency != "4":
        raise AssertionError(
            "Update all selected dependency version "
            f"{updated_dependency} without verified compatibility"
        )

    with opener.open(f"{base_url}/modpackbuild/1", timeout=5) as response:
        build_editor = response.read()
        if (
            response.status != 200
            or b"CI Example Mod" not in build_editor
            or b"export=1" not in build_editor
            or b'id="export_modpack_modal"' in build_editor
            or b'id="build_version_fields"' not in build_editor
            or b'name="java_runtime"' not in build_editor
        ):
            raise AssertionError("The authenticated build editor did not render")
        build_rows, _, available_mods = build_editor.partition(b'id="build_mod_dropdown_options"')
        if b'data-side="BOTH">BOTH</span>' not in build_rows:
            raise AssertionError("Missing side badge in the build list")
        for side in ("CLIENT", "SERVER"):
            if f'data-side="{side}">{side}</span>'.encode() not in available_mods:
                raise AssertionError(f"Missing {side} badge in the Add Mod dropdown")

    with opener.open(f"{base_url}/modpackbuild/1?export=1", timeout=5) as response:
        export_editor = response.read()
        if (
            response.status != 200
            or b'id="export_modpack_modal"' not in export_editor
        ):
            raise AssertionError("The build export window did not render")

    build_settings_request = urllib.request.Request(
        f"{base_url}/modpackbuild/1",
        data=form_data(
            {
                "form-submit": "1",
                "version": "1.0",
                "mcversion": "1.21.1",
                "min_java": "1.8.0_51",
                "java_runtime": "java-runtime-delta",
                "memory": "4096",
                "forge": "",
                "modloader": "",
                "publish": "1",
            }
        ),
        method="POST",
    )
    try:
        opener.open(build_settings_request, timeout=5)
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/modpackbuild/1":
            raise AssertionError(
                "Updating the minimum Java version returned an unexpected "
                f"response: {error}"
            ) from error
    else:
        raise AssertionError("Updating the minimum Java version did not redirect")

    stored_java = mysql(
        database_container,
        "SELECT min_java, java_runtime FROM builds WHERE id = 1;",
    )
    if stored_java != "1.8.0_51\tjava-runtime-delta":
        raise AssertionError(
            "The Java requirement/runtime override was not stored: "
            f"{stored_java}"
        )
    client = urllib.parse.quote("ci-client-id-not-a-secret")
    java_manifest = request_json(
        f"{base_url}/api/modpack/ci-example-pack/1.0?cid={client}"
    )
    if java_manifest.get("java") != "1.8.0_51":
        raise AssertionError(
            f"The API changed the minimum Java version: {java_manifest}"
        )
    if java_manifest.get("java_runtime") != "java-runtime-delta":
        raise AssertionError(
            f"The API omitted the Mojang Java runtime: {java_manifest}"
        )

    add_launcher_request = urllib.request.Request(
        f"{base_url}/modpackbuild/20",
        data=form_data(
            {
                "modversion": "28",
                "modnames": "28",
                "add_mod_submit": "1",
            }
        ),
        method="POST",
    )
    try:
        opener.open(add_launcher_request, timeout=5)
    except urllib.error.HTTPError as error:
        if error.code != 302 or error.headers.get("Location") != "/modpackbuild/20":
            raise AssertionError(
                f"Adding a launcher package returned an unexpected response: {error}"
            ) from error
    else:
        raise AssertionError("Adding a launcher package did not redirect")

    stored_modloader = mysql(
        database_container,
        "SELECT forge, modloader FROM builds WHERE id = 20;",
    )
    if stored_modloader != "1.7.10-10.13.4.1614\tFORGE":
        raise AssertionError(
            "The launcher package version was not synchronized to the build: "
            f"{stored_modloader}"
        )

    with opener.open(f"{base_url}/modpackbuild/20/mcinstance", timeout=5) as response:
        if response.status != 200:
            raise AssertionError("The MCInstance export did not return HTTP 200")
        disposition = response.headers.get("Content-Disposition", "")
        if "ci-hidden-pack-1.0.mcinstance" not in disposition:
            raise AssertionError(
                f"The MCInstance export filename was incorrect: {disposition}"
            )
        exported = io.BytesIO(response.read())

    with zipfile.ZipFile(exported) as archive:
        resources = archive.read("resources.packconfig").decode("utf-8")
        optionals = archive.read("optionals.packconfig").decode("utf-8")
        metadata = archive.read("metadata.packconfig").decode("utf-8")
        if "ci-mcil-loader" in resources or "solder-mod-26" in resources:
            raise AssertionError("The MCInstanceLoader package exported itself")
        if "[ci-mcil-optional]" not in resources or "optional = true" not in resources:
            raise AssertionError("The optional MCInstance resource was not exported")
        if "option1.resources = ci-mcil-optional" not in optionals:
            raise AssertionError("The MCInstance optional menu was not exported")
        if "name = CI Hidden Pack" not in metadata:
            raise AssertionError("The MCInstance metadata did not identify the pack")

    exercise_export_archives(opener, base_url, database_container)
    exercise_advanced_choices(opener, base_url, database_container, form_data)

    duplicate_request = urllib.request.Request(
        f"{base_url}/newmod",
        data=form_data(
            {
                "pretty_name": "Duplicate CI Mod",
                "name": "ci-example-mod",
                "author": "CI",
                "description": "Duplicate handling test",
                "link": "https://example.invalid/duplicate-mod",
                "flexRadioDefault": "BOTH",
                "type": "MOD",
                "internal_note": "Synthetic duplicate",
            }
        ),
        method="POST",
    )
    try:
        opener.open(duplicate_request, timeout=5)
    except urllib.error.HTTPError as error:
        duplicate_response = error.read()
        if error.code != 409 or b"already exists" not in duplicate_response:
            raise AssertionError(
                "Duplicate mod submission did not return a useful conflict error"
            ) from error
    else:
        raise AssertionError("Duplicate mod submission unexpectedly succeeded")


def exercise_advanced_choices(opener, base_url, database_container, form_data):
    """Exercise the same individual form changes as the advanced optionals page."""
    build = "/modpackbuild/20"
    choices = build + "/optionals"

    def change(path, **fields):
        try:
            opener.open(base_url + path, data=form_data(fields), timeout=5)
        except urllib.error.HTTPError as error:
            if error.code != 302 or error.headers.get("Location") != path:
                raise
        else:
            raise AssertionError("An optional change did not redirect back to the editor")

    mysql(database_container, """
        UPDATE technic_solderpy_loader_builds SET delivery_mode = 'TECHNIC' WHERE build_id = 20;
        INSERT INTO build_optional_group_items (build_modversion_id) VALUES (20);
        INSERT INTO build_optional_groups (id, build_id, name) VALUES (101, 20, 'Graphics');
    """)
    change(choices, set_optional_mode=1, optional_mode=1)
    state = "SELECT optional FROM build_modversion WHERE id = 20"
    if mysql(database_container, state) != "1":
        raise AssertionError("Enabling advanced mode left a listed mod required")
    with opener.open(base_url + choices, timeout=5) as page:
        html = page.read()
        if b">Required</option>" in html or b">Save</button>" in html:
            raise AssertionError("Loader choices still allow Required or require manual saving")
    row = dict(save_optional_choice=1, build_modversion_id=20)
    change(choices, **row, group_id=101, optional_state=0, selected_by_default=1, sort_order=3)
    saved = mysql(database_container, """
        SELECT optional, selected_by_default, sort_order FROM build_modversion
        INNER JOIN build_optional_group_items ON build_modversion_id = build_modversion.id
        WHERE build_modversion.id = 20
    """)
    if saved != "1\t1\t3":
        raise AssertionError(f"Unexpected saved Loader choice: {saved}")
    change(choices, **row, group_id=101, optional_state=2)
    if mysql(database_container, state) != "2":
        raise AssertionError("Excluded was not preserved for a grouped mod")
    change(choices, **row, group_id="", optional_state=2)
    change(build, optional_submit=1, optional_modid=20, optional_check=0)
    if mysql(database_container, state) != "0":
        raise AssertionError("Unlisting did not restore the required mod")
    change(build, optional_submit=1, optional_modid=20, optional_check=1)
    if mysql(database_container, state) != "1":
        raise AssertionError("Newly listed mods must be optional before joining a group")
    url = f"{base_url}/api/modpack/ci-hidden-pack/1.0"
    native = request_json(url + "?target=client")
    if any(mod["name"] == "ci-example-mod" for mod in native["mods"]):
        raise AssertionError("Technic would download a Loader choice")
    manifest = request_json(url + "/bootstrap?platform=technic")
    item = next(p for p in manifest["packages"] if p["membership_id"] == 20)
    if item["install_owner"] != "loader" or item["selection"]["state"] != 1:
        raise AssertionError("An ungrouped choice was not delegated to the Loader")


def exercise_export_archives(opener, base_url, database_container):
    """Inspect actual management downloads against the disposable fixture DB."""
    def download(format_name, query=""):
        with opener.open(
            f"{base_url}/modpackbuild/20/{format_name}{query}", timeout=10
        ) as response:
            if response.status != 200:
                raise AssertionError(f"{format_name} export did not return HTTP 200")
            return response.read()

    rows = list(csv.reader(io.StringIO(download("csv").decode("utf-8"))))
    if rows[0] != ["mod_name", "mod_slug", "version", "md5", "filesize"]:
        raise AssertionError("CSV export changed its Technic-compatible header")
    if not any(row[1] == "ci-mcil-optional" for row in rows[1:]):
        raise AssertionError("CSV omitted a basic optional mod")

    with zipfile.ZipFile(io.BytesIO(download("packwiz", "?delivery=bundled"))) as archive:
        pack = tomllib.loads(archive.read("pack.toml").decode())
        index_bytes = archive.read("index.toml")
        if pack["index"]["hash"] != hashlib.sha256(index_bytes).hexdigest():
            raise AssertionError("Packwiz pack points to an incorrect index hash")
        for item in tomllib.loads(index_bytes.decode())["files"]:
            content = archive.read(item["file"])
            if item["hash"] != hashlib.sha256(content).hexdigest():
                raise AssertionError("Packwiz index points to an incorrect metadata hash")
            metadata = tomllib.loads(content.decode())
            if metadata["download"]["hash-format"] != "md5":
                raise AssertionError("Packwiz did not retain JAR MD5 verification")

    with zipfile.ZipFile(io.BytesIO(download("filedirector", "?delivery=bundled"))) as archive:
        bundle = json.loads(archive.read("config/mod-director/solder.bundle.json"))
        if not bundle["url"] or not any(
            "ci-mcil-optional" in item["url"] for item in bundle["url"]
        ):
            raise AssertionError("FileDirector omitted the fixture's optional JAR")

    # Enable only after the export-window check, which otherwise queries live
    # upstream downloader releases. This fixture never publishes or downloads them.
    mysql(database_container, "INSERT INTO solder_settings (name, value) VALUES "
          "('solderpy_loader_enabled', '1') ON DUPLICATE KEY UPDATE value = '1';")
    with zipfile.ZipFile(io.BytesIO(download("solderpy-loader", "?delivery=bundled"))) as archive:
        config = json.loads(archive.read("config/solderpy-loader.json"))
        if "api" in config or "manifestVerification" in config:
            raise AssertionError("Bundled Loader export was not local")
        for side in ("client", "server"):
            manifest = json.loads(archive.read(config["manifestFile"].replace("{target}", side)))
            if manifest["target"] != side or manifest["build"]["version"] != "1.0":
                raise AssertionError("Local Loader manifest has the wrong build or side")
            for item in manifest["packages"]:
                extension = "jar" if item["download"]["format"] == "jar" else "zip"
                slug = urllib.parse.quote(item["name"], safe="-._~")
                filename = urllib.parse.quote(f'{item["name"]}-{item["version"]}.{extension}', safe="-._~")
                if not item["download"]["url"].endswith(f"/mods/{slug}/{filename}"):
                    raise AssertionError("Local Loader produced a malformed repository URL")
    with zipfile.ZipFile(io.BytesIO(download("solderpy-loader", "?selector=latest"))) as archive:
        config = json.loads(archive.read("config/solderpy-loader.json"))
        if config.get("build") != "latest" or "manifestVerification" not in config:
            raise AssertionError("Hosted Loader export lost its channel or verification key")
        if "manifestFile" in config:
            raise AssertionError("Hosted Loader export incorrectly selected a local manifest")

    # Configuring Technic delivery must not grant access to the underlying build.
    mysql(database_container, """
        INSERT INTO technic_solderpy_loader_builds
            (build_id, version_id, version, bootstrap_path, bootstrap_md5, bootstrap_filesize)
        SELECT id, 'maven:0.3.4', '0.3.4', 'bootstrap.zip', REPEAT('a', 32), 1234
        FROM builds WHERE id IN (20, 21, 23, 24);
    """)
    for path, private in (("ci-hidden-pack/1.0", False), ("ci-private-pack/1.0", True),
                          ("ci-api-variants/private", True)):
        url = f"{base_url}/api/modpack/{path}?include=mods"
        manifest = request_json(url + ("&cid=ci-client-id-not-a-secret" if private else ""))
        if not any(mod["name"] == "solderpy-loader-bootstrap" for mod in manifest["mods"]):
            raise AssertionError(f"Technic delivery missing for {path}")
        if private and request_json_with_status(url)[0] != 404:
            raise AssertionError(f"Technic delivery exposed {path} without a client UUID")
    draft = f"{base_url}/api/modpack/ci-api-variants/unpublished?cid=ci-client-id-not-a-secret"
    if request_json_with_status(draft)[0] != 404:
        raise AssertionError("Technic delivery exposed an unpublished build")


def test_fixture(image: str, fixture: Path | None, migrate: bool) -> None:
    suffix = uuid.uuid4().hex
    network = f"solderpy-db-test-{suffix}"
    database_container = f"solderpy-mysql-{suffix}"
    application_container = f"solderpy-app-{suffix}"
    maven_container = f"solderpy-maven-{suffix}"
    failed = True

    docker("network", "create", network, capture_output=True)
    try:
        docker(
            "run",
            "--detach",
            "--name",
            database_container,
            "--network",
            network,
            "--network-alias",
            "mysql",
            "--env",
            f"MYSQL_DATABASE={DATABASE}",
            "--env",
            f"MYSQL_USER={DATABASE_USER}",
            "--env",
            f"MYSQL_PASSWORD={DATABASE_PASSWORD}",
            "--env",
            f"MYSQL_ROOT_PASSWORD={ROOT_PASSWORD}",
            MYSQL_IMAGE,
            capture_output=True,
        )
        wait_for_mysql(database_container)
        if fixture is not None:
            mysql(database_container, fixture.read_text(encoding="utf-8"))

        if migrate:
            migrate_technic_schema(image, network)
            verify_technic_migration(database_container)
            # Reproduce the single-artifact schema on an upgraded installation.
            mysql(database_container, """
                ALTER TABLE maven_artifacts DROP INDEX idx_maven_artifact_mod,
                  ADD UNIQUE INDEX uq_maven_artifact_mod (mod_id);
                INSERT INTO maven_repositories (id, name, base_url)
                  VALUES (74, 'Legacy', 'https://example.invalid/legacy/');
                INSERT INTO mods (id, name, modtype, integration_provider, integration_project_id)
                  VALUES (740, 'legacy-maven', 'MOD', 'MAVEN', '74');
                INSERT INTO maven_artifacts (id, mod_id, repository_id, group_id, artifact_id, slug, title)
                  VALUES (74, 740, 74, 'example', 'LegacyMod', 'legacy-maven', 'Legacy Mod');
            """)

        if fixture is not None:
            seed_dependency_scenario(database_container)
            seed_api_access_scenario(database_container)
            seed_mcinstance_scenario(database_container)
        start_maven_fixture(image, network, maven_container)

        application_environment = database_environment("mysql", write_api=True)
        # Exercise schema repair and management sessions across real processes.
        application_environment.extend((
            "--env", "GUNICORN_WORKERS=2", "--env", "GUNICORN_THREADS=4",
        ))
        if fixture is not None and fixture.name == "solderpy.sql":
            # This historical database has no login_attempts table. Even if a
            # deployment carries the old skip flag, startup must repair it.
            before = mysql(
                database_container,
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = 'solder' AND TABLE_NAME = 'login_attempts';",
            )
            if before != "0":
                raise AssertionError("Legacy fixture unexpectedly has login_attempts")
            # Exercise the upgrade from the URL-only override table as well as
            # first-time creation on the other two database fixtures.
            mysql(database_container, """
                CREATE TABLE modversion_download_overrides (
                    modversion_id INT NOT NULL PRIMARY KEY,
                    jar_url VARCHAR(2048) NOT NULL,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                );
                INSERT INTO modversion_download_overrides VALUES
                    (987654, 'https://example.invalid/legacy.jar', NOW(), NOW());
            """)
            application_environment.extend(("--env", "DISABLE_is_setup=true"))

        docker(
            "run",
            "--detach",
            "--name",
            application_container,
            "--network",
            network,
            "--publish",
            "127.0.0.1:0:5000",
            *application_environment,
            image,
            capture_output=True,
        )
        port_mapping = subprocess.check_output(
            ["docker", "port", application_container, "5000/tcp"], text=True
        ).strip()
        base_url = f"http://127.0.0.1:{port_mapping.rsplit(':', 1)[1]}"
        wait_for_application(application_container, f"{base_url}/health")
        if migrate:
            legacy = mysql(database_container, """
                SELECT a.id FROM mods m JOIN maven_artifacts a ON a.mod_id = m.id
                WHERE m.id = 740 AND m.integration_provider IS NULL AND m.integration_project_id IS NULL;
                SELECT GROUP_CONCAT(DISTINCT NON_UNIQUE) FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'maven_artifacts' AND COLUMN_NAME = 'mod_id';
            """)
            if legacy.splitlines() != ["74", "1"]:
                raise AssertionError(f"Legacy Maven association or index was not upgraded: {legacy}")
            mysql(database_container, """
                DELETE FROM maven_artifacts WHERE id = 74;
                DELETE FROM mods WHERE id = 740;
                DELETE FROM maven_repositories WHERE id = 74;
            """)
        if fixture is not None and fixture.name == "solderpy.sql":
            existing_url = mysql(database_container, "SELECT jar_url FROM modversion_download_overrides "
                                 "WHERE modversion_id = 987654 AND installed_jar_filename IS NULL;")
            if existing_url != "https://example.invalid/legacy.jar":
                raise AssertionError("Upgrade of the URL override table lost a stored URL")
        if fixture is None:
            # A real first boot must create the schema before exposing login.
            verify_fresh_schema(database_container)
            with urllib.request.urlopen(f"{base_url}/setup", timeout=5) as response:  # nosec B310
                if response.status != 200:
                    raise AssertionError("First-boot setup page was not available")
            from setup_smoke import exercise_initial_setup

            exercise_initial_setup(image, network, database_container)
            seed_fresh_database(database_container)
            seed_dependency_scenario(database_container)
            seed_api_access_scenario(database_container)
            seed_mcinstance_scenario(database_container)
        verify_read_only_api_startup(image, network, database_container)
        login_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = 'solder' AND TABLE_NAME = 'login_attempts';",
        )
        if login_table_count != "1":
            raise AssertionError("Management startup did not repair login_attempts")
        verify_compatible_collations(database_container)
        migrated_bootstrap_type = mysql(
            database_container,
            "SELECT modtype FROM mods WHERE id = 26;",
        )
        if migrated_bootstrap_type != "BOOTSTRAP":
            raise AssertionError(
                "Application startup did not migrate the MCIL package type "
                "to BOOTSTRAP"
            )
        write_token = seed_write_api_token(database_container)
        exercise_write_api(base_url, database_container, write_token)
        if fixture is not None and fixture.name == "solderpy.sql":
            legacy_notes = mysql(
                database_container,
                "SELECT notes FROM mods WHERE id = 1;",
            )
            if legacy_notes != "Legacy solder.py private mod note":
                raise AssertionError(
                    f"Legacy solder.py note was not preserved: {legacy_notes}"
                )
            legacy_note_column = mysql(
                database_container,
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME = 'mods' "
                "AND COLUMN_NAME = 'note';",
            )
            if legacy_note_column != "0":
                raise AssertionError("Legacy mods.note column was not removed")
            migrated_mod_type = mysql(
                database_container,
                "SELECT modtype FROM mods WHERE id = 1;",
            )
            if migrated_mod_type != "MOD":
                raise AssertionError(
                    "A legacy mod with a raw-JAR hash was not promoted to MOD"
                )
        mysql(
            database_container,
            "UPDATE modversions SET modloader = 'FORGE' WHERE id IN (26, 27, 28);",
        )
        dependency_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'mod_dependencies';",
        )
        if dependency_table_count != "1":
            raise AssertionError("Application startup did not create mod_dependencies")
        settings_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'solder_settings';",
        )
        if settings_table_count != "1":
            raise AssertionError(
                "Application startup did not create distribution settings"
            )
        verify_bootstrap_signing_key(database_container)
        advanced_optional_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' AND TABLE_NAME IN "
            "('build_optional_groups', 'build_optional_group_items');",
        )
        if advanced_optional_table_count != "2":
            raise AssertionError(
                "Application startup did not create advanced optionals"
            )
        technic_solderpy_loader_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'technic_solderpy_loader_builds';",
        )
        if technic_solderpy_loader_table_count != "1":
            raise AssertionError(
                "Application startup did not create Technic SolderPy Modpack Loader settings"
            )
        technic_delivery_column_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'technic_solderpy_loader_builds' "
            "AND COLUMN_NAME = 'delivery_mode';",
        )
        if technic_delivery_column_count != "1":
            raise AssertionError(
                "Application startup omitted the Technic delivery mode"
            )
        override_default = mysql(
            database_container,
            "SELECT CONCAT(modrinth_project_id, ':', curseforge_project_id, ':', "
            "side, ':', enabled, ':', override_solder_only, ':', built_in) "
            "FROM platform_export_overrides WHERE name = 'TX Loader';",
        )
        if override_default != "eh8us8FY:706505:CLIENT:0:0:1":
            raise AssertionError(
                "Application startup did not create the disabled TX Loader override"
            )
        maven_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME IN "
            "('maven_repositories', 'maven_artifacts', 'maven_versions');",
        )
        if maven_table_count != "3":
            raise AssertionError("Application startup did not create the Maven catalog")
        direct_source_column_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ("
            "(TABLE_NAME = 'modversion_download_overrides' AND "
            "COLUMN_NAME IN ('jar_url', 'installed_jar_filename', 'archive_jar_path', 'archive_md5')) OR "
            "(TABLE_NAME = 'modversion_download_sources' AND COLUMN_NAME IN "
            "('provider', 'url', 'filename', 'md5', 'sha1', 'sha512', "
            "'filesize')) OR "
            "(TABLE_NAME = 'maven_artifacts' AND COLUMN_NAME = "
            "'solderpy_loader_direct'));",
        )
        if direct_source_column_count != "12":
            raise AssertionError(
                "Application startup did not create direct JAR source columns"
            )
        provider_id_column_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'modversion_provider_ids' "
            "AND COLUMN_NAME IN "
            "('modversion_id', 'provider', 'project_id', 'version_id');",
        )
        if provider_id_column_count != "4":
            raise AssertionError(
                "Application startup did not create provider version IDs"
            )
        integration_schema_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' AND ("
            "(TABLE_NAME = 'mods' AND COLUMN_NAME IN "
            "('integration_provider', 'integration_project_id')) OR "
            "(TABLE_NAME = 'modversions' AND COLUMN_NAME = "
            "'integration_version_id'));",
        )
        if integration_schema_count != "3":
            raise AssertionError(
                "Application startup did not create the integration columns"
            )
        integration_table_count = mysql(
            database_container,
            "SELECT COUNT(*) FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = '{DATABASE}' "
            "AND TABLE_NAME = 'integration_credentials';",
        )
        if integration_table_count != "0":
            raise AssertionError(
                "Application startup still creates CurseForge credentials"
            )
        mysql(
            database_container,
            "INSERT INTO mod_dependencies (mod_id, dependency_mod_id) "
            "VALUES (21, 1);",
        )
        mysql(
            database_container,
            "INSERT INTO solder_settings (name, value) VALUES "
            "('mcil_enabled', '1'), ('packwiz_enabled', '1'), "
            "('filedirector_enabled', '1') "
            "ON DUPLICATE KEY UPDATE value = '1';",
        )
        verify_api_only_distribution_files(image, network)
        exercise_database_api(base_url, write_token)
        legacy_jar_md5 = stage_legacy_mcil_package(
            application_container, database_container
        )
        exercise_maven_write_api(
            base_url, database_container, application_container, write_token
        )
        exercise_synthetic_user_login(
            base_url,
            database_container,
            application_container,
            legacy_jar_md5,
        )
        if fixture is None:
            from deployment_smoke import exercise_split_deployment

            exercise_mod_file_deletion(base_url, database_container, application_container, write_token)
            exercise_tracking_only_delivery(application_container)
            exercise_provider_links(application_container, write_token)
            exercise_split_deployment(image, network, database_container, write_token)
        failed = False
        fixture_name = fixture.name if fixture is not None else "fresh database"
        print(f"Database image test passed: {fixture_name}")
    finally:
        if failed:
            for container in (
                application_container,
                maven_container,
                database_container,
            ):
                if subprocess.run(
                    ["docker", "inspect", container],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode != 0:
                    continue
                logs = subprocess.run(
                    ["docker", "logs", container],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if logs.stdout:
                    print(logs.stdout)
                if logs.stderr:
                    print(logs.stderr, file=sys.stderr)
        for container in (application_container, maven_container, database_container):
            subprocess.run(
                ["docker", "rm", "--force", container],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        subprocess.run(
            ["docker", "network", "rm", network],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def main(image: str, selection: str = "all") -> None:
    if selection in ("all", "technic"):
        test_fixture(
            image,
            ROOT / "tests" / "fixtures" / "technic_solder.sql",
            migrate=True,
        )
    if selection in ("all", "solderpy"):
        test_fixture(
            image,
            ROOT / "tests" / "fixtures" / "solderpy.sql",
            migrate=False,
        )
    if selection in ("all", "fresh"):
        test_fixture(image, None, migrate=False)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit(
            f"Usage: {sys.argv[0]} IMAGE [all|technic|solderpy|fresh]"
        )
    selected_fixture = sys.argv[2] if len(sys.argv) == 3 else "all"
    if selected_fixture not in ("all", "technic", "solderpy", "fresh"):
        raise SystemExit(f"Unknown fixture selection: {selected_fixture}")
    main(sys.argv[1], selected_fixture)
