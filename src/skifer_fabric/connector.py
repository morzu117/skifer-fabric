"""An injected DB-API connection implementing Skifer's SQL contracts."""

from contextlib import suppress
from typing import Any
from uuid import uuid4

import sqlglot
from skifer.core import pipeline
from skifer.core.capability_matrix import capability
from skifer.core.connector import ColumnInfo, ConnectorCapabilities, ExecutionResult, WriteMode
from sqlglot import exp
from sqlglot.errors import SqlglotError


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


def _quote(name: str) -> str:
    """Quote a platform-returned or already validated T-SQL identifier."""
    return f"[{name.replace(']', ']]')}]"


def _select(sql: str) -> str:
    """Validate one read-only Fabric query and return the authored bytes unchanged."""
    if not isinstance(sql, str):
        raise TypeError("Provide exactly one valid SELECT statement as text")
    try:
        statements = [
            statement
            for statement in sqlglot.parse(sql, read="fabric")
            if not isinstance(statement, exp.Semicolon)
        ]
    except SqlglotError as exc:
        raise ValueError("Provide exactly one valid SELECT statement") from exc
    if len(statements) != 1 or not isinstance(
        statements[0], (exp.Select, exp.SetOperation)
    ):
        raise ValueError("Provide exactly one SELECT statement; no additional statements")
    statement = statements[0]
    forbidden = (
        exp.Into,
        exp.DDL,
        exp.DML,
        # sqlglot models these DDL statements outside its DDL base class.
        exp.Alter,
        exp.Drop,
        exp.TruncateTable,
    )
    if any(statement.find_all(*forbidden)):
        raise ValueError("Provide exactly one read-only SELECT statement")
    return sql


class FabricWarehouseConnector:
    """Borrow an open connection; never configure or close it.

    Native result cursors are transferred to the caller; cursors consumed or used
    internally by the connector are closed. Keep at most one unconsumed result per
    connection: without MARS, an ODBC driver may reject another execute until the
    transferred cursor is consumed or closed. Use one connection per thread.
    """

    capabilities = ConnectorCapabilities("fabric", {"overwrite", "append"})
    append_checks_types = True
    supports_caller_transactions = True
    joins_caller_transaction = False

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
        try:
            cursor.execute(sql, tuple(parts))
            rows = cursor.fetchall()
        except BaseException:
            with suppress(Exception):
                cursor.close()
            raise
        cursor.close()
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

    def _execute_internal(self, sql: str) -> None:
        """Execute connector-owned SQL and always close its cursor."""
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql)
        except BaseException:
            with suppress(Exception):
                cursor.close()
            raise
        # A driver close failure cannot make an already executed mutation un-happen.
        # Keep cleanup best-effort while never swallowing non-Exception interrupts.
        with suppress(Exception):
            cursor.close()

    def _refuse_open_transaction(self) -> None:
        if getattr(self.connection, "autocommit", None) is not True:
            raise ValueError(
                "Fabric publication requires an autocommit connection; use "
                "pyodbc.connect(..., autocommit=True) or the mssql-python equivalent"
            )
        cursor = self.connection.cursor()
        try:
            cursor.execute("SELECT @@TRANCOUNT")
            row = cursor.fetchone()
        except BaseException:
            with suppress(Exception):
                cursor.close()
            raise
        with suppress(Exception):
            cursor.close()
        if row is None or not row:
            raise ValueError("Could not determine caller transaction state with @@TRANCOUNT")
        if row[0] != 0:
            raise ValueError("Active caller transaction: commit or roll back before publication")

    def _publication_parts(self, fqn: str) -> list[str]:
        parts = _parts(self.resolve_fqn(fqn))
        if parts[0] != self.database:
            raise ValueError(
                f"Publication is limited to current database {self.database!r}; got {parts[0]!r}"
            )
        return parts

    @staticmethod
    def _local_name(parts: list[str]) -> str:
        return f"{_quote(parts[1])}.{_quote(parts[2])}"

    def _table_type(self, fqn: str) -> str | None:
        projection = (
            "[TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], [TABLE_TYPE]"
        )
        parts, rows = self._catalog(fqn, "TABLES", projection)
        expected = tuple(parts)
        exact_rows = [row for row in rows if tuple(row[:3]) == expected]
        return None if not exact_rows else exact_rows[0][3]

    @staticmethod
    def _transit_name(target: str) -> str:
        suffix = f"__skifer_transit_{uuid4().hex}"
        return f"{target[: 128 - len(suffix)]}{suffix}"

    def _drop_transit(self, local_name: str) -> None:
        # Cleanup must never hide the publication error (and is also best-effort
        # after success). BaseException deliberately remains visible.
        with suppress(Exception):
            self._execute_internal(f"DROP TABLE IF EXISTS {local_name}")

    @staticmethod
    def _append_columns(
        fqn: str,
        target_columns: list[ColumnInfo],
        transit_columns: list[ColumnInfo],
    ) -> list[str]:
        target_names = [column.name for column in target_columns]
        transit_names = [column.name for column in transit_columns]
        target_duplicates = sorted(
            {name for name in target_names if target_names.count(name) > 1}
        )
        transit_duplicates = sorted(
            {name for name in transit_names if transit_names.count(name) > 1}
        )
        if target_duplicates or transit_duplicates:
            raise ValueError(
                f"Append columns must be unique for {fqn!r}: target duplicates "
                f"{target_duplicates}, transit duplicates {transit_duplicates}"
            )
        target_set = set(target_names)
        transit_set = set(transit_names)
        missing = sorted(target_set - transit_set)
        extra = sorted(transit_set - target_set)
        if missing or extra:
            raise ValueError(
                f"Append columns must match table {fqn!r}: missing {missing}, extra {extra}"
            )
        transit_types = {column.name: column.type for column in transit_columns}
        mismatches = [
            (column.name, column.type, transit_types[column.name])
            for column in target_columns
            if transit_types[column.name] != column.type
        ]
        if mismatches:
            raise ValueError(
                f"Append DATA_TYPE values must match table {fqn!r}: {mismatches}"
            )
        return target_names

    def create_or_replace_view(self, fqn: str, select_sql: str) -> None:
        select = _select(select_sql)
        target_parts = self._publication_parts(fqn)
        self._refuse_open_transaction()
        self._execute_internal(
            f"CREATE OR ALTER VIEW {self._local_name(target_parts)} AS {select}"
        )

    def write_table(self, fqn: str, select_sql: str, mode: WriteMode) -> None:
        if mode not in self.capabilities.writes:
            raise ValueError(
                f"Unsupported write mode {mode!r}; expected {sorted(self.capabilities.writes)}"
            )
        select = _select(select_sql)
        target_parts = self._publication_parts(fqn)
        self._refuse_open_transaction()

        target_type = self._table_type(".".join(target_parts))
        if mode == "append" and target_type != "BASE TABLE":
            detail = "absent" if target_type is None else f"TABLE_TYPE is {target_type!r}"
            raise ValueError(f"Cannot append to {fqn!r}: {detail}; expected BASE TABLE")
        if mode == "overwrite" and target_type not in (None, "BASE TABLE"):
            raise ValueError(
                f"Cannot overwrite {fqn!r}: TABLE_TYPE is {target_type!r}; "
                "expected BASE TABLE"
            )

        transit = self._transit_name(target_parts[2])
        transit_parts = [target_parts[0], target_parts[1], transit]
        transit_fqn = ".".join(transit_parts)
        transit_local = self._local_name(transit_parts)
        if self._table_type(transit_fqn) is not None:
            raise ValueError(f"Refusing existing transit table {transit_fqn!r}")

        # T-SQL cannot put a CTE inside a derived table. Materializing the authored
        # query directly avoids both an INSERT wrapper and rewriting caller SQL; H1
        # (a leading WITH after CTAS) remains to be proved against a real Warehouse.
        in_transaction = False
        try:
            self._execute_internal(f"CREATE TABLE {transit_local} AS {select}")
            if mode == "overwrite":
                if target_type is None:
                    self._execute_internal(
                        f"EXEC sp_rename N'{transit_local}', N'{target_parts[2]}'"
                    )
                    return
                self._execute_internal("BEGIN TRANSACTION")
                in_transaction = True
                self._execute_internal(f"DROP TABLE {self._local_name(target_parts)}")
                self._execute_internal(
                    f"EXEC sp_rename N'{transit_local}', N'{target_parts[2]}'"
                )
            else:
                transit_columns = self.columns(transit_fqn)
                target_columns = self.columns(".".join(target_parts))
                names = self._append_columns(fqn, target_columns, transit_columns)
                ordered = ", ".join(_quote(name) for name in names)
                self._execute_internal("BEGIN TRANSACTION")
                in_transaction = True
                self._execute_internal(
                    f"INSERT INTO {self._local_name(target_parts)} ({ordered}) "
                    f"SELECT {ordered} FROM {transit_local}"
                )
            self._execute_internal("COMMIT TRANSACTION")
            in_transaction = False
        except BaseException:
            if in_transaction:
                with suppress(Exception):
                    self._execute_internal("ROLLBACK TRANSACTION")
            raise
        finally:
            self._drop_transit(transit_local)

    def capability(self, key):
        return capability("fabric", key)

    def report(self, parsed):
        return pipeline.report(parsed, self)

    def compile(self, parsed) -> str:
        return pipeline.compile(parsed, self)

    def execute_schema(self, parsed) -> ExecutionResult:
        return pipeline.execute(parsed, self)

    def publish_schema(self, parsed, fqn, mode) -> None:
        pipeline.publish(parsed, self, fqn, mode)
