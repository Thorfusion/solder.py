"""Explicit database initialization, serialized across writable processes."""

import hashlib
from dataclasses import dataclass

from . import database
from .database import Database
from .errorPrinter import ErrorPrinter


def _close(connection, cursor):
    for resource in (cursor, connection):
        if resource is not None:
            try:
                resource.close()
            except Exception as error:
                ErrorPrinter.message("Could not close database resource.", error)


@dataclass(frozen=True)
class DatabaseState:
    ready: bool
    needs_setup: bool = False


_prepared = {}


def prepare_database(*, writable, migrate_technic=False):
    """Prepare once in Gunicorn's master, before workers and their timeouts start.

    Only the result is inherited by workers; all database connections are closed
    by initialize_database before forking. Direct Python starts initialize normally.
    """
    state = initialize_database(writable=writable, migrate_technic=migrate_technic)
    if state.ready:
        _prepared[(writable, migrate_technic)] = state
    return state


def initialize_database(*, writable, migrate_technic=False):
    prepared = _prepared.get((writable, migrate_technic))
    if prepared is not None:
        return prepared
    # This bypass is enabled only by the existing isolated unit-test settings.
    if database.DISABLE_is_setup:
        return DatabaseState(True)

    connection = Database.get_connection()
    if connection is None:
        return DatabaseState(False)
    cursor = None
    locked = False
    lock_name = "solderpy-schema-" + hashlib.sha256(
        str(database.db_name).encode("utf-8")
    ).hexdigest()[:40]
    try:
        cursor = connection.cursor()
        if writable:
            # Use a dedicated connection: MySQL DDL commits implicitly, but
            # connection-scoped advisory locks survive those commits.
            cursor.execute("SELECT GET_LOCK(%s, %s)", (lock_name, 120))
            locked = cursor.fetchone()[0] == 1
            if not locked:
                raise RuntimeError("Timed out waiting for database schema repair")

        status = Database.is_setup()
        needs_setup = status == 0
        if writable:
            if status == 0:
                if not Database.create_tables():
                    raise RuntimeError("Database creation failed")
                status = Database.is_setup()
            if status == 1:
                repair = (
                    Database.migratetechnic_tables
                    if migrate_technic else Database.repair_schema
                )
                if not repair():
                    raise RuntimeError("Database schema repair failed")
        if status != 1:
            raise RuntimeError("Database is unavailable or requires initialization")

        Database.verify_application_tables(cursor)
        # A read-only deployment must be started after the writable service has
        # completed upgrades; checking columns here does not change its schema.
        for table, column, _query in Database.CURRENT_COLUMN_REPAIRS:
            if not Database.column_exists(cursor, table, column):
                raise RuntimeError(f"Database requires repair: {table}.{column}")
        return DatabaseState(True, needs_setup)
    except Exception as error:
        ErrorPrinter.message("solder.py database initialization failed.", error)
        return DatabaseState(False)
    finally:
        try:
            if locked and cursor is not None:
                cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                cursor.fetchone()
        except Exception as error:
            # Closing the connection also releases its advisory locks.
            ErrorPrinter.message("Could not release schema repair lock.", error)
        finally:
            _close(connection, cursor)


def database_available():
    """Probe the live connection without repairing or creating anything."""
    if database.DISABLE_is_setup:
        return True
    connection = None
    cursor = None
    try:
        # Readiness probes must not create browser sessions or occupy a worker
        # indefinitely when the database stops responding.
        connection = Database.get_connection(notify=False, timeout=2)
        if connection is None:
            return False
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        return cursor.fetchone()[0] == 1
    except Exception:
        return False
    finally:
        _close(connection, cursor)
