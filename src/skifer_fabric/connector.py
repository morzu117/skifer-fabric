"""An injected DB-API connection implementing Skifer's read contracts."""

from contextlib import closing, suppress
from typing import Any

from skifer.core import pipeline
from skifer.core.capability_matrix import capability
from skifer.core.connector import ColumnInfo, ConnectorCapabilities, ExecutionResult


def _parts(name: str) -> list[str]:
    if not isinstance(name, str):
        raise TypeError("Expected a relation name as text")
    if any(char in name for char in "`\"'[]"):
        raise ValueError(f"Expected an unquoted relation name: {name!r}")
    parts = name.split(".")
    if not 1 <= len(parts) <= 3 or any(not part.strip() or "\x00" in part for part in parts):
        raise ValueError(f"Expected one to three non-empty name parts: {name!r}")
    return parts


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

    def resolve_fqn(self, name: str) -> str:
        """Resolve one to three literal name components without changing their case."""
        parts = _parts(name)
        if len(parts) == 1:
            parts = [self.database, self.schema, *parts]
        elif len(parts) == 2:
            parts = [self.database, *parts]
        return ".".join(parts)

    def _catalog(self, fqn: str, view: str, projection: str, suffix: str = ""):
        parts = _parts(self.resolve_fqn(fqn))
        sql = (
            f"SELECT {projection} FROM [{parts[0]}].INFORMATION_SCHEMA.{view} "
            "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ? AND [TABLE_NAME] = ?"
            + suffix
        )
        cursor = self.connection.cursor()
        operation_error = None
        try:
            with closing(cursor):
                try:
                    cursor.execute(sql, tuple(parts))
                    rows = cursor.fetchall()
                except BaseException as exc:
                    operation_error = exc
                    raise
        except BaseException:
            if operation_error is not None:
                raise operation_error from None
            raise
        return parts, rows

    def table_exists(self, fqn: str) -> bool:
        """Return whether the catalog contains the exact resolved relation name."""
        projection = "[TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME]"
        parts, rows = self._catalog(fqn, "TABLES", projection)
        expected = tuple(parts)
        return any(tuple(row[:3]) == expected for row in rows)

    def columns(self, fqn: str) -> list[ColumnInfo]:
        """Return columns for the exact resolved relation, in catalog ordinal order."""
        projection = (
            "[TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], "
            "[COLUMN_NAME], [DATA_TYPE], [IS_NULLABLE]"
        )
        parts, rows = self._catalog(
            fqn,
            "COLUMNS",
            projection,
            " ORDER BY [ORDINAL_POSITION]",
        )
        expected = tuple(parts)
        exact_rows = [row for row in rows if tuple(row[:3]) == expected]
        if not exact_rows:
            raise LookupError(f"Relation {'.'.join(parts)!r} does not exist")
        return [
            ColumnInfo(name, data_type, nullable == "YES")
            for _, _, _, name, data_type, nullable in exact_rows
        ]

    def capability(self, key):
        return capability("fabric", key)

    def report(self, parsed):
        return pipeline.report(parsed, self)

    def compile(self, parsed) -> str:
        return pipeline.compile(parsed, self)

    def execute_schema(self, parsed) -> ExecutionResult:
        return pipeline.execute(parsed, self)
