"""An injected DB-API connection implementing Skifer's execution contracts."""

from contextlib import suppress
from typing import Any

from skifer.core import pipeline
from skifer.core.capability_matrix import capability
from skifer.core.connector import ConnectorCapabilities, ExecutionResult


def _literal_component(label: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text")
    if not value.strip() or "." in value or any(char in value for char in "`\"'[]\x00"):
        raise ValueError(f"{label} must be one non-empty, unquoted literal identifier")
    return value


class FabricWarehouseConnector:
    """Borrow an open connection; never configure or close it.

    Native result cursors are transferred to the caller; cursors consumed or used
    internally by the connector are closed. Keep at most one unconsumed result per
    connection: without MARS, an ODBC driver may reject another execute until the
    transferred cursor is consumed or closed. Use one connection per thread.
    """

    # Writes stay disabled until Plan 48.7 implements and verifies publication.
    capabilities = ConnectorCapabilities("fabric", frozenset())

    def __init__(self, connection, *, database, schema="dbo"):
        self.database = _literal_component("database", database)
        self.schema = _literal_component("schema", schema)
        if not callable(getattr(connection, "cursor", None)):
            raise TypeError("An open DB-API connection with cursor() is required")
        self.connection = connection

    def execute_sql(self, sql):
        """Execute caller SQL unchanged and return a fresh native cursor."""
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql)
        except BaseException:
            with suppress(Exception):
                cursor.close()
            raise
        return cursor

    def execute_sql_with_metadata(self, sql) -> ExecutionResult:
        """Execute caller SQL without manufacturing a platform statement identifier."""
        return ExecutionResult(
            dataframe=self.execute_sql(sql),
            statement_id=None,
            metadata={"dialect": "fabric"},
        )

    def fetch_rows(self, result: Any, limit: int) -> list[dict[str, Any]]:
        """Consume at most ``limit`` rows and always release the native cursor."""
        read_error = None
        try:
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise TypeError("limit must be an integer")
            if limit < 0:
                raise ValueError("limit must be non-negative")
            if result.description is None:
                return []
            columns = [str(column[0]) for column in result.description]
            duplicates = sorted({name for name in columns if columns.count(name) > 1})
            if duplicates:
                raise ValueError(f"Duplicate result columns: {duplicates}; use unique aliases")
            if limit == 0:
                return []
            rows = result.fetchmany(limit)[:limit]
            return [dict(zip(columns, row, strict=True)) for row in rows]
        except BaseException as exc:
            read_error = exc
            raise
        finally:
            try:
                result.close()
            except Exception:
                if read_error is None:
                    raise

    def capability(self, key):
        return capability("fabric", key)

    def report(self, parsed):
        return pipeline.report(parsed, self)
