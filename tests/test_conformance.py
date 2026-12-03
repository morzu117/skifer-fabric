"""Shared connector-kit execution over the stateful offline emulator."""

import sqlite3
from contextlib import contextmanager

import pytest
from skifer.testing.connector_conformance import ConnectorConformance

from skifer_fabric import FabricWarehouseConnector
from tests.fabric_emulator import FabricEmulatorConnection


class EmulatedFabricConnector(FabricWarehouseConnector):
    """Mark public result cursors so only connector-owned cursors are leak-checked."""

    def execute_sql(self, sql):
        cursor = super().execute_sql(sql)
        self.connection.mark_transferred(cursor)
        return cursor


class FabricConformance(ConnectorConformance):
    """Fabric declarations and T-SQL transaction spelling for the shared kit."""

    append_checks_types = True
    joins_caller_transaction = False
    supports_caller_transactions = True
    caller_begin_sql = "BEGIN TRANSACTION"
    caller_rollback_sql = "ROLLBACK TRANSACTION"
    connector_type = EmulatedFabricConnector

    def make_connector(self):
        connection = FabricEmulatorConnection()
        cursor = connection.cursor()
        cursor.execute("CREATE SCHEMA [dbo]")
        cursor.close()
        return self.connector_type(connection, database="Warehouse", schema="dbo")

    @contextmanager
    def _connector(self):
        connector = self.make_connector()
        try:
            yield connector
        finally:
            try:
                connector.connection.assert_internal_cursors_closed()
            finally:
                connector.connection.close()


class TestFabricConnectorConformance(FabricConformance):
    """Collect every check from the runner-independent core suite."""


def _suite(connector_type):
    class FaultySuite(FabricConformance):
        pass

    FaultySuite.connector_type = connector_type
    return FaultySuite()


class CommitsCallerTransactionConnector(EmulatedFabricConnector):
    """Fault: commit the caller transaction, then publish instead of refusing."""

    def write_table(self, fqn, select_sql, mode):
        if self.connection.transaction_depth:
            self._execute_internal("COMMIT TRANSACTION")
        return super().write_table(fqn, select_sql, mode)


def test_fault_commit_is_caught_by_publication_obeys_caller_transaction_declaration():
    with pytest.raises(AssertionError, match="Expected ValueError"):
        _suite(
            CommitsCallerTransactionConnector
        ).test_publication_obeys_caller_transaction_declaration()


class MutatesBeforeTransactionRefusalConnector(EmulatedFabricConnector):
    """Fault: execute CTAS before checking the caller transaction."""

    mutation_executed = False

    def write_table(self, fqn, select_sql, mode):
        if self.connection.transaction_depth:
            parts = self._publication_parts(fqn)
            self._execute_internal(
                f"CREATE TABLE {self._local_name(parts)} AS SELECT 1 AS [id]"
            )
            type(self).mutation_executed = True
        return super().write_table(fqn, select_sql, mode)


def test_fault_mutation_before_refusal_is_caught_by_transaction_check():
    MutatesBeforeTransactionRefusalConnector.mutation_executed = False
    with pytest.raises(AssertionError, match=r"^$"):
        _suite(
            MutatesBeforeTransactionRefusalConnector
        ).test_publication_obeys_caller_transaction_declaration()
    assert MutatesBeforeTransactionRefusalConnector.mutation_executed


class NonAtomicOverwriteConnector(EmulatedFabricConnector):
    """Fault: drop the existing target before a failing replacement, without rollback."""

    def write_table(self, fqn, select_sql, mode):
        parts = self._publication_parts(fqn)
        if mode == "overwrite" and self._table_type(".".join(parts)) == "BASE TABLE":
            self._execute_internal(f"DROP TABLE {self._local_name(parts)}")
            self._execute_internal("SELECT * FROM [dbo].[missing_replacement_source]")
        return super().write_table(fqn, select_sql, mode)


def test_fault_non_atomic_overwrite_is_caught_by_failed_overwrite_preservation():
    with pytest.raises(AssertionError, match=r"^$"):
        _suite(NonAtomicOverwriteConnector).test_failed_overwrite_preserves_existing_table()


class ExtraColumnIgnoringAppendConnector(EmulatedFabricConnector):
    """Fault: silently project only target columns when the source has extras."""

    @staticmethod
    def _append_columns(fqn, target_columns, transit_columns):
        del fqn, transit_columns
        return [column.name for column in target_columns]


def test_fault_extra_column_is_caught_by_append_refuses_additional_columns():
    with pytest.raises(AssertionError, match="Expected ValueError"):
        _suite(
            ExtraColumnIgnoringAppendConnector
        ).test_append_refuses_additional_columns()


class AcceptsNonSelectConnector(EmulatedFabricConnector):
    """Fault: accept a non-SELECT view definition without validation."""

    def create_or_replace_view(self, fqn, select_sql):
        del fqn, select_sql


def test_fault_non_select_is_caught_by_view_refuses_a_non_select():
    with pytest.raises(AssertionError, match="Expected ValueError"):
        _suite(AcceptsNonSelectConnector).test_view_refuses_a_non_select()


class LeaksInternalCursorConnector(EmulatedFabricConnector):
    """Fault: leave a connector-owned scalar cursor open."""

    def table_exists(self, fqn):
        cursor = self.connection.cursor()
        cursor.execute("SELECT DB_NAME()")
        return super().table_exists(fqn)


def test_fault_cursor_leak_is_caught_after_catalog_unknown_check():
    with pytest.raises(AssertionError, match="Connector-owned cursors were not closed"):
        _suite(
            LeaksInternalCursorConnector
        ).test_catalog_reports_an_unknown_table_as_absent()


class UnboundedFetchConnector(EmulatedFabricConnector):
    """Fault: fetch one more row than the caller's bound."""

    def fetch_rows(self, result, limit):
        return super().fetch_rows(result, limit + 1)


def test_fault_unbounded_fetch_is_caught_by_fetch_rows_is_bounded():
    with pytest.raises(AssertionError, match=r"3 != 2"):
        _suite(UnboundedFetchConnector).test_fetch_rows_is_bounded()


class QuotedResolveConnector(EmulatedFabricConnector):
    """Fault: return SQL syntax instead of the literal FQN contract value."""

    def resolve_fqn(self, name):
        return ".".join(f"[{part}]" for part in super().resolve_fqn(name).split("."))


def test_fault_quoted_fqn_is_caught_by_resolve_fqn_accepts_one_to_three_parts():
    with pytest.raises(AssertionError, match="Expected an unquoted FQN"):
        _suite(
            QuotedResolveConnector
        ).test_resolve_fqn_accepts_one_to_three_parts()


class SwallowsCommitFailureConnector(EmulatedFabricConnector):
    """Fault: hide a failed COMMIT after the implementation rolls back."""

    def _execute_internal(self, sql):
        if sql == "COMMIT TRANSACTION":
            raise sqlite3.OperationalError("injected COMMIT failure")
        return super()._execute_internal(sql)

    def write_table(self, fqn, select_sql, mode):
        try:
            return super().write_table(fqn, select_sql, mode)
        except sqlite3.OperationalError as error:
            if str(error) != "injected COMMIT failure":
                raise
            return None


def test_fault_swallowed_commit_failure_is_caught_by_overwrite_readback():
    with pytest.raises(AssertionError, match="replaced"):
        _suite(SwallowsCommitFailureConnector).test_write_table_overwrites_then_reads_back()


class LeaksCursorOnErrorConnector(EmulatedFabricConnector):
    """Fault: close internal cursors on success only, not when execute raises."""

    def _execute_internal(self, sql):
        cursor = self.connection.cursor()
        cursor.execute(sql)
        cursor.close()


def test_fault_cursor_leak_on_error_is_caught_after_failed_overwrite_check():
    with pytest.raises(AssertionError, match="Connector-owned cursors were not closed"):
        _suite(LeaksCursorOnErrorConnector).test_failed_overwrite_preserves_existing_table()


class IgnoresAppendFacetsConnector(EmulatedFabricConnector):
    """Fault: compare DATA_TYPE but ignore its length, precision and scale facets."""

    @staticmethod
    def _check_append_type_details(*args, **kwargs):
        del args, kwargs


class IgnoresAppendTypesConnector(EmulatedFabricConnector):
    """Fault: accept matching column names without comparing any type information."""

    @staticmethod
    def _append_columns(fqn, target_columns, transit_columns):
        del fqn, transit_columns
        return [column.name for column in target_columns]

    @staticmethod
    def _check_append_type_details(*args, **kwargs):
        del args, kwargs


def test_fault_ignored_append_types_is_caught_by_type_declaration_control():
    with pytest.raises(AssertionError, match="Expected ValueError"):
        _suite(IgnoresAppendTypesConnector).test_append_type_check_matches_declaration()


def _assert_append_facet_mismatch_is_refused(connector):
    cursor = connector.connection.cursor()
    cursor.execute(
        "CREATE TABLE [dbo].[facet_target] "
        "([text_value] VARCHAR(12), [amount] DECIMAL(9, 2), [stamp] DATETIME2(3))"
    )
    cursor.close()
    try:
        connector.write_table(
            "facet_target",
            "SELECT CAST('x' AS VARCHAR(24)) AS [text_value], "
            "CAST(1 AS DECIMAL(10, 3)) AS [amount], "
            "CAST('2026-01-01' AS DATETIME2(6)) AS [stamp]",
            "append",
        )
    except ValueError:
        return
    raise AssertionError("Expected append type facets to be compared")


def test_append_facets_are_emulated_and_the_ignoring_variant_is_caught():
    correct = _suite(EmulatedFabricConnector).make_connector()
    try:
        _assert_append_facet_mismatch_is_refused(correct)
    finally:
        correct.connection.assert_internal_cursors_closed()
        correct.connection.close()

    faulty = _suite(IgnoresAppendFacetsConnector).make_connector()
    try:
        with pytest.raises(AssertionError, match="append type facets"):
            _assert_append_facet_mismatch_is_refused(faulty)
    finally:
        faulty.connection.assert_internal_cursors_closed()
        faulty.connection.close()


class SkipsDatabaseGuardConnector(EmulatedFabricConnector):
    """Fault: publish even when DB_NAME() disagrees with connector.database."""

    def _require_current_database(self):
        return None


def test_db_name_guard_variant_is_caught_before_any_mutation():
    connection = FabricEmulatorConnection(database="Warehouse")
    setup = connection.cursor()
    setup.execute("CREATE SCHEMA [dbo]")
    setup.close()
    correct = EmulatedFabricConnector(connection, database="Warehouse", schema="dbo")
    original_scalar = correct._scalar

    def wrong_database(sql):
        return "OtherWarehouse" if sql == "SELECT DB_NAME()" else original_scalar(sql)

    correct._scalar = wrong_database
    try:
        with pytest.raises(ValueError, match="requires current database"):
            correct.write_table("guarded", "SELECT 1 AS [id]", "overwrite")
        assert not correct.table_exists("guarded")

        faulty = SkipsDatabaseGuardConnector(
            connection, database="Warehouse", schema="dbo"
        )
        with pytest.raises(AssertionError, match="DB_NAME guard"):
            try:
                faulty.write_table("guarded", "SELECT 1 AS [id]", "overwrite")
            except ValueError:
                pass
            else:
                raise AssertionError("DB_NAME guard did not refuse publication")
    finally:
        connection.assert_internal_cursors_closed()
        connection.close()


def test_autocommit_false_is_configurable_and_refused_without_begin():
    connection = FabricEmulatorConnection(autocommit=False)
    setup = connection.cursor()
    setup.execute("CREATE SCHEMA [dbo]")
    setup.close()
    connector = EmulatedFabricConnector(connection, database="Warehouse", schema="dbo")

    with pytest.raises(ValueError, match=r"autocommit=True"):
        connector.write_table("target", "SELECT 1 AS [id]", "overwrite")

    assert connection.transaction_depth == 0
    assert all(cursor.last_sql != "BEGIN TRANSACTION" for cursor in connection.cursors)
    connection.assert_internal_cursors_closed()
    connection.close()


def test_emulator_requires_explicit_schema_and_rejects_cross_database_writes():
    connection = FabricEmulatorConnection()
    cursor = connection.cursor()
    with pytest.raises(sqlite3.OperationalError, match="invalid schema"):
        cursor.execute("CREATE TABLE [missing].[target] ([id] INTEGER)")
    cursor.execute("CREATE SCHEMA [dbo]")
    connection.schemas.add(("Other", "dbo"))
    with pytest.raises(sqlite3.OperationalError, match="another database"):
        cursor.execute("CREATE TABLE [Other].[dbo].[target] ([id] INTEGER)")
    cursor.close()
    connection.close()


def test_emulator_is_case_sensitive_executes_batches_and_binds_catalog_by_name():
    connection = FabricEmulatorConnection()
    cursor = connection.cursor()
    cursor.execute("CREATE SCHEMA [dbo]")
    cursor.execute(
        "CREATE TABLE [dbo].[CaseExact] ([id] INTEGER); "
        "INSERT INTO [dbo].[CaseExact] VALUES (7)"
    )
    cursor.execute("SELECT [id] FROM [dbo].[CaseExact]")
    assert cursor.fetchall() == [(7,)]
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        cursor.execute("SELECT [id] FROM [dbo].[caseexact]")

    cursor.execute(
        "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME] "
        "FROM [Warehouse].INFORMATION_SCHEMA.TABLES "
        "WHERE [TABLE_NAME] = ? AND [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ?",
        ("CaseExact", "Warehouse", "dbo"),
    )
    assert cursor.fetchall() == [("Warehouse", "dbo", "CaseExact")]
    cursor.close()
    connection.close()


FAULT_VARIANTS_BY_CONTROL = {
    "test_resolve_fqn_accepts_one_to_three_parts": "QuotedResolveConnector",
    "test_catalog_reports_an_unknown_table_as_absent": "LeaksInternalCursorConnector",
    "test_write_table_overwrites_then_reads_back": "SwallowsCommitFailureConnector",
    "test_failed_overwrite_preserves_existing_table": (
        "NonAtomicOverwriteConnector / LeaksCursorOnErrorConnector"
    ),
    "test_append_refuses_additional_columns": "ExtraColumnIgnoringAppendConnector",
    "test_append_type_check_matches_declaration": "IgnoresAppendTypesConnector",
    "test_view_refuses_a_non_select": "AcceptsNonSelectConnector",
    "test_publication_obeys_caller_transaction_declaration": (
        "CommitsCallerTransactionConnector / MutatesBeforeTransactionRefusalConnector"
    ),
    "test_fetch_rows_is_bounded": "UnboundedFetchConnector",
}

CONTROL_EXEMPTIONS = {
    "test_declares_behavior_flags": "declarative shape; direct positive assertion is exhaustive",
    "test_implements_all_four_contracts": "runtime protocol membership has no useful connector mutation",
    "test_capabilities_are_valid": "value-object type check is exhaustive",
    "test_contract_version_is_current": "constant equality is exhaustive",
    "test_resolve_fqn_refuses_quoted_names": "direct refusal corpus already exercises every quote family",
    "test_resolve_fqn_refuses_empty_or_excess_parts": "direct refusal corpus covers every invalid arity",
    "test_catalog_reports_a_created_table_as_present": "stateful positive catalog round-trip",
    "test_catalog_refuses_columns_for_an_unknown_table": "stateful missing-object refusal",
    "test_catalog_returns_column_information": "stateful ColumnInfo shape and names",
    "test_view_replaces_then_reads_back": "kit intentionally exempts append-capable connectors",
    "test_write_table_overwrites_with_an_empty_result": "stateful empty-schema preservation",
    "test_write_table_appends_to_an_existing_table": "stateful row-preserving append",
    "test_append_refuses_an_absent_table": "direct target-kind refusal",
    "test_append_refuses_a_view": "direct target-kind refusal with readback",
    "test_append_refuses_missing_columns": "symmetric companion to the extra-column variant",
    "test_write_table_refuses_an_unknown_mode": "direct mode refusal plus readback",
    "test_view_refuses_multiple_statements": "multi-statement emulator regression proves side effects execute",
    "test_table_refuses_a_non_select": "same parser guard as the view non-select variant",
    "test_table_refuses_multiple_statements": "multi-statement emulator regression proves side effects execute",
    "test_statement_id_is_platform_issued_or_absent": "closed union of None/string return shapes",
    "test_fetch_rows_returns_a_list": "return-container type assertion is exhaustive",
    "test_fetch_rows_returns_dicts_with_string_keys": "row/key shape assertion is exhaustive",
    "test_fetch_rows_refuses_a_negative_limit": "direct boundary refusal",
    "test_fetch_rows_refuses_duplicate_column_names": "direct ambiguity refusal",
    "test_fetch_rows_honors_zero_limit": "direct zero boundary and exact empty result",
}


def _kit_control_names():
    return {
        name
        for name, value in vars(ConnectorConformance).items()
        if name.startswith("test_") and callable(value)
    }


def test_every_shared_kit_control_has_a_fault_variant_or_motivated_exemption():
    controls = _kit_control_names()
    variants = set(FAULT_VARIANTS_BY_CONTROL)
    exemptions = set(CONTROL_EXEMPTIONS)
    assert not variants & exemptions
    assert variants | exemptions == controls
    assert all(reason.strip() for reason in CONTROL_EXEMPTIONS.values())


@pytest.mark.parametrize("control", sorted(_kit_control_names()))
def test_internal_cursor_closure_wrapper_applies_to_every_kit_control(control, monkeypatch):
    calls = 0
    original = FabricEmulatorConnection.assert_internal_cursors_closed

    def observed(connection):
        nonlocal calls
        calls += 1
        return original(connection)

    monkeypatch.setattr(FabricEmulatorConnection, "assert_internal_cursors_closed", observed)
    getattr(FabricConformance(), control)()
    assert calls > 0, f"{control} did not pass through the cursor-closure wrapper"
