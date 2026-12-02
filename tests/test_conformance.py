"""Shared connector-kit execution over the stateful offline emulator."""

from contextlib import contextmanager
from sqlite3 import OperationalError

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
    with pytest.raises(AssertionError):
        _suite(
            CommitsCallerTransactionConnector
        ).test_publication_obeys_caller_transaction_declaration()


class MutatesBeforeTransactionRefusalConnector(EmulatedFabricConnector):
    """Fault: execute CTAS before checking the caller transaction."""

    mutation_executed = False

    def write_table(self, fqn, select_sql, mode):
        if self.connection.transaction_depth:
            self._execute_internal(
                "CREATE TABLE [dbo].[mutation_before_guard] AS SELECT 1 AS [id]"
            )
            type(self).mutation_executed = True
        return super().write_table(fqn, select_sql, mode)


@pytest.mark.xfail(
    strict=False,
    reason=(
        "core-kit gap: a pre-guard mutation inside the caller transaction is rolled back "
        "before the kit inspects state"
    ),
)
def test_fault_mutation_before_refusal_should_be_caught_by_transaction_check():
    MutatesBeforeTransactionRefusalConnector.mutation_executed = False
    _suite(
        MutatesBeforeTransactionRefusalConnector
    ).test_publication_obeys_caller_transaction_declaration()
    assert MutatesBeforeTransactionRefusalConnector.mutation_executed


class NonAtomicOverwriteConnector(EmulatedFabricConnector):
    """Fault: swallow a replacement failure after dropping the existing target."""

    def write_table(self, fqn, select_sql, mode):
        parts = self._publication_parts(fqn)
        if mode == "overwrite" and self._table_type(".".join(parts)) == "BASE TABLE":
            self._execute_internal(f"DROP TABLE {self._local_name(parts)}")
            try:
                self._execute_internal("SELECT * FROM [dbo].[missing_replacement_source]")
            except Exception:  # noqa: BLE001 - the faulty variant swallows every failure
                return None
        return super().write_table(fqn, select_sql, mode)


def test_fault_non_atomic_overwrite_is_caught_by_overwrite_readback():
    with pytest.raises(OperationalError, match="no such table"):
        _suite(
            NonAtomicOverwriteConnector
        ).test_write_table_overwrites_then_reads_back()


class ExtraColumnIgnoringAppendConnector(EmulatedFabricConnector):
    """Fault: silently project only target columns when the source has extras."""

    @staticmethod
    def _append_columns(fqn, target_columns, transit_columns):
        del fqn, transit_columns
        return [column.name for column in target_columns]


def test_fault_extra_column_is_caught_by_append_refuses_additional_columns():
    with pytest.raises(AssertionError):
        _suite(
            ExtraColumnIgnoringAppendConnector
        ).test_append_refuses_additional_columns()


class AcceptsNonSelectConnector(EmulatedFabricConnector):
    """Fault: accept a non-SELECT view definition without validation."""

    def create_or_replace_view(self, fqn, select_sql):
        del fqn, select_sql


def test_fault_non_select_is_caught_by_view_refuses_a_non_select():
    with pytest.raises(AssertionError):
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
    with pytest.raises(AssertionError):
        _suite(UnboundedFetchConnector).test_fetch_rows_is_bounded()


class QuotedResolveConnector(EmulatedFabricConnector):
    """Fault: return SQL syntax instead of the literal FQN contract value."""

    def resolve_fqn(self, name):
        return ".".join(f"[{part}]" for part in super().resolve_fqn(name).split("."))


def test_fault_quoted_fqn_is_caught_by_resolve_fqn_accepts_one_to_three_parts():
    with pytest.raises(AssertionError):
        _suite(
            QuotedResolveConnector
        ).test_resolve_fqn_accepts_one_to_three_parts()
