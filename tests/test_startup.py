from contextlib import ExitStack
import unittest
from unittest.mock import Mock, patch

from tests.environment import configure_test_environment

configure_test_environment()

from models import startup
from models.database import Database


class DatabaseStartupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("models.database.DISABLE_is_setup", False))
        stack.enter_context(patch.dict(startup._prepared, {}, clear=True))
        stack.enter_context(patch("models.startup.ErrorPrinter.message"))
        self.cursor = Mock()
        self.cursor.fetchone.return_value = (1,)
        self.connection = Mock()
        self.connection.cursor.return_value = self.cursor
        self.connect = stack.enter_context(patch.object(
            Database, "get_connection", return_value=self.connection,
        ))
        self.status = stack.enter_context(patch.object(Database, "is_setup", return_value=1))
        self.create = stack.enter_context(patch.object(Database, "create_tables", return_value=True))
        self.repair = stack.enter_context(patch.object(Database, "repair_schema", return_value=True))
        self.migrate = stack.enter_context(patch.object(Database, "migratetechnic_tables", return_value=True))
        self.verify = stack.enter_context(patch.object(Database, "verify_application_tables"))
        self.column = stack.enter_context(patch.object(Database, "column_exists", return_value=True))
        stack.enter_context(patch.object(Database, "CURRENT_COLUMN_REPAIRS", (
            ("modversions", "jarfilesize", "unused in read-only startup"),
        )))

    def assert_no_mutations(self):
        self.create.assert_not_called()
        self.repair.assert_not_called()
        self.migrate.assert_not_called()
        self.connection.commit.assert_not_called()

    def test_read_only_startup_checks_schema_without_lock_or_repairs(self):
        state = startup.initialize_database(writable=False, migrate_technic=True)
        self.assertTrue(state.ready)
        self.assert_no_mutations()
        self.cursor.execute.assert_not_called()
        self.verify.assert_called_once_with(self.cursor)
        self.column.assert_called_once_with(self.cursor, "modversions", "jarfilesize")
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_read_only_empty_database_is_unready_without_creating_tables(self):
        self.status.return_value = 0
        self.assertFalse(startup.initialize_database(writable=False).ready)
        self.assert_no_mutations()
        self.cursor.execute.assert_not_called()

    def test_read_only_old_schema_is_unready_without_repair(self):
        self.column.return_value = False
        self.assertFalse(startup.initialize_database(writable=False).ready)
        self.assert_no_mutations()

    def test_lock_covers_schema_inspection_repair_and_verification(self):
        events = []
        self.cursor.execute.side_effect = lambda sql, params: events.append(sql.split("(")[0])
        self.status.side_effect = lambda: events.append("inspect") or 1
        self.repair.side_effect = lambda: events.append("repair") or True
        self.verify.side_effect = lambda cursor: events.append("verify")
        self.assertTrue(startup.initialize_database(writable=True).ready)
        self.assertEqual(events, [
            "SELECT GET_LOCK", "inspect", "repair", "verify", "SELECT RELEASE_LOCK",
        ])
        acquire, release = self.cursor.execute.call_args_list
        self.assertEqual(acquire.args[1][0], release.args[1][0])
        self.assertLessEqual(len(acquire.args[1][0]), 64)
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_lock_timeout_never_runs_repairs_or_releases_another_lock(self):
        self.cursor.fetchone.return_value = (0,)
        self.assertFalse(startup.initialize_database(writable=True).ready)
        self.assert_no_mutations()
        self.status.assert_not_called()
        self.assertEqual(len(self.cursor.execute.call_args_list), 1)
        self.assertIn("GET_LOCK", self.cursor.execute.call_args.args[0])
        self.connection.close.assert_called_once()

    def test_failed_repair_releases_lock_and_closes_connection(self):
        self.repair.return_value = False
        self.assertFalse(startup.initialize_database(writable=True).ready)
        self.assertIn("RELEASE_LOCK", self.cursor.execute.call_args.args[0])
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_verification_exception_releases_lock(self):
        self.verify.side_effect = RuntimeError("required table missing")
        self.assertFalse(startup.initialize_database(writable=True).ready)
        self.assertIn("RELEASE_LOCK", self.cursor.execute.call_args.args[0])
        self.connection.close.assert_called_once()

    def test_fresh_database_is_created_repaired_and_exposes_setup(self):
        self.status.side_effect = (0, 1)
        state = startup.initialize_database(writable=True)
        self.assertTrue(state.ready)
        self.assertTrue(state.needs_setup)
        self.create.assert_called_once()
        self.repair.assert_called_once()

    def test_technic_startup_uses_technic_repair(self):
        self.assertTrue(startup.initialize_database(writable=True, migrate_technic=True).ready)
        self.migrate.assert_called_once()
        self.repair.assert_not_called()

    def test_failed_connection_is_unready(self):
        self.connect.return_value = None
        self.assertFalse(startup.initialize_database(writable=True).ready)
        self.assert_no_mutations()

    def test_failed_master_preparation_allows_retry(self):
        self.connect.side_effect = (None, self.connection)
        self.assertFalse(startup.prepare_database(writable=False).ready)
        self.assertTrue(startup.initialize_database(writable=False).ready)

    def test_prefork_preparation_closes_connections_and_workers_reuse_only_state(self):
        state = startup.prepare_database(writable=True)
        self.assertTrue(state.ready)
        self.connection.close.assert_called_once()
        self.cursor.close.assert_called_once()
        self.connect.reset_mock()
        self.repair.reset_mock()
        self.assertIs(startup.initialize_database(writable=True), state)
        self.connect.assert_not_called()
        self.repair.assert_not_called()

    def test_prepared_result_is_specific_to_the_deployment_role(self):
        startup.prepare_database(writable=False)
        self.connect.reset_mock()
        startup.initialize_database(writable=True)
        self.connect.assert_called_once()
        self.repair.assert_called_once()

    def test_live_health_probe_is_read_only_and_closes_resources(self):
        self.assertTrue(startup.database_available())
        self.cursor.execute.assert_called_once_with("SELECT 1")
        self.assert_no_mutations()
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_live_health_probe_handles_database_failure(self):
        self.cursor.execute.side_effect = RuntimeError("database unavailable")
        self.assertFalse(startup.database_available())
        self.connection.close.assert_called_once()
