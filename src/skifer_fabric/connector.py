"""An injected DB-API connection implementing Skifer's SQL contracts."""

import warnings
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


def _escape_string_literal(value: str) -> str:
    """Escape text embedded between the quotes of a T-SQL string literal."""
    return value.replace("'", "''")


def _add_exception_note(exc: BaseException, note: str) -> None:
    """Use native exception notes, with a Python 3.10 package fallback."""
    add_note = getattr(exc, "add_note", None)
    if add_note is not None:
        add_note(note)
        return
    notes = getattr(exc, "__notes__", None)
    if notes is None:
        notes = []
        exc.__notes__ = notes
    notes.append(note)


def _warn_without_raising(message: str) -> None:
    """Emit a warning without letting an ``error`` filter change the outcome."""
    try:
        warnings.warn(message, RuntimeWarning, stacklevel=2)
    except Exception:  # noqa: BLE001, S110 - warning cannot undo publication
        pass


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

    def _scalar(self, sql: str):
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql)
            row = cursor.fetchone()
        except BaseException:
            with suppress(Exception):
                cursor.close()
            raise
        with suppress(Exception):
            cursor.close()
        if row is None or not row:
            raise ValueError(f"Could not read the required scalar value from {sql}")
        return row[0]

    def _transaction_depth(self) -> int:
        depth = self._scalar("SELECT @@TRANCOUNT")
        if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
            raise ValueError(f"Invalid @@TRANCOUNT value: {depth!r}")
        return depth

    def _refuse_open_transaction(self, *, before: str = "publication") -> None:
        if getattr(self.connection, "autocommit", None) is not True:
            raise ValueError(
                "Fabric publication requires an autocommit connection; use "
                "pyodbc.connect(..., autocommit=True) or the mssql-python equivalent"
            )
        depth = self._transaction_depth()
        if depth != 0:
            raise ValueError(
                f"Active transaction before {before}: @@TRANCOUNT is {depth}; "
                "commit or roll back before publication"
            )

    def _require_current_database(self) -> None:
        current = self._scalar("SELECT DB_NAME()")
        if current != self.database:
            raise ValueError(
                f"Publication requires current database {self.database!r}; got {current!r}"
            )

    def _require_committed_transaction(self) -> None:
        try:
            depth = self._transaction_depth()
        except Exception:  # noqa: BLE001 - the connector COMMIT already completed
            _warn_without_raising(
                "COMMIT completed; transaction depth could not be re-read"
            )
            return
        if depth != 0:
            raise ValueError(
                "The connector COMMIT TRANSACTION was executed, but an encompassing "
                f"transaction remains (@@TRANCOUNT is {depth}); publication is not "
                "guaranteed durable"
            )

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

    def _column_type_details(self, fqn: str) -> list[tuple]:
        projection = (
            "[TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], [COLUMN_NAME], [DATA_TYPE], "
            "[CHARACTER_MAXIMUM_LENGTH], [NUMERIC_PRECISION], [NUMERIC_SCALE], "
            "[DATETIME_PRECISION]"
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
        return [tuple(row[3:]) for row in exact_rows]

    @staticmethod
    def _transit_name(target: str) -> str:
        suffix = f"__skifer_transit_{uuid4().hex}"
        return f"{target[: 128 - len(suffix)]}{suffix}"

    def _drop_transit(
        self,
        local_name: str,
        transit_fqn: str,
        *,
        succeeded: bool,
        publication_error: BaseException | None,
    ) -> None:
        # Cleanup must never hide the publication result. BaseException deliberately
        # remains visible, while an ordinary driver error is reported without replacing
        # either a successful publication or the original publication exception.
        try:
            self._execute_internal(f"DROP TABLE IF EXISTS {local_name}")
        except Exception as exc:  # noqa: BLE001 - cleanup must not replace success
            message = f"Could not remove orphan transit table {transit_fqn!r}: {exc}"
            if succeeded:
                _warn_without_raising(message)
            elif publication_error is not None:
                _add_exception_note(
                    publication_error,
                    message,
                )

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

    @staticmethod
    def _check_append_type_details(
        fqn: str,
        names: list[str],
        target_type_details: list[tuple],
        transit_type_details: list[tuple],
    ) -> None:
        target_details = {row[0]: row[1:] for row in target_type_details}
        transit_details = {row[0]: row[1:] for row in transit_type_details}
        detail_mismatches = [
            (name, target_details.get(name), transit_details.get(name))
            for name in names
            if target_details.get(name) != transit_details.get(name)
        ]
        if detail_mismatches:
            raise ValueError(
                "Append type details (DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, "
                "NUMERIC_PRECISION, NUMERIC_SCALE, DATETIME_PRECISION) must match "
                f"table {fqn!r}: {detail_mismatches}"
            )

    def create_or_replace_view(self, fqn: str, select_sql: str) -> None:
        select = _select(select_sql)
        target_parts = self._publication_parts(fqn)
        self._require_current_database()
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
        self._require_current_database()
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
        transit_may_exist = False
        cleanup_transit = True
        succeeded = False
        publication_error = None
        commit_attempted = False
        target_fqn = ".".join(target_parts)
        try:
            if target_type is not None:
                self._refuse_open_transaction(before="BEGIN TRANSACTION")
                self._execute_internal("BEGIN TRANSACTION")
                in_transaction = True
            else:
                self._refuse_open_transaction(before="transit CTAS")
            transit_may_exist = True
            self._execute_internal(f"CREATE TABLE {transit_local} AS {select}")
            if mode == "overwrite":
                if target_type is None:
                    self._execute_internal(
                        "EXEC sp_rename "
                        f"N'{_escape_string_literal(transit_local)}', "
                        f"N'{_escape_string_literal(target_parts[2])}'"
                    )
                else:
                    self._execute_internal(f"DROP TABLE {self._local_name(target_parts)}")
                    self._execute_internal(
                        "EXEC sp_rename "
                        f"N'{_escape_string_literal(transit_local)}', "
                        f"N'{_escape_string_literal(target_parts[2])}'"
                    )
            else:
                transit_columns = self.columns(transit_fqn)
                target_columns = self.columns(target_fqn)
                names = self._append_columns(fqn, target_columns, transit_columns)
                transit_type_details = self._column_type_details(transit_fqn)
                target_type_details = self._column_type_details(target_fqn)
                self._check_append_type_details(
                    fqn,
                    names,
                    target_type_details,
                    transit_type_details,
                )
                ordered = ", ".join(_quote(name) for name in names)
                self._execute_internal(
                    f"INSERT INTO {self._local_name(target_parts)} ({ordered}) "
                    f"SELECT {ordered} FROM {transit_local}"
                )
            if in_transaction:
                commit_attempted = True
                self._execute_internal("COMMIT TRANSACTION")
                in_transaction = False
                self._require_committed_transaction()
            succeeded = True
        except BaseException as exc:
            publication_error = exc
            if in_transaction:
                rollback_succeeded = False
                try:
                    self._execute_internal("ROLLBACK TRANSACTION")
                    rollback_succeeded = True
                except BaseException as rollback_exc:
                    if isinstance(rollback_exc, Exception):
                        try:
                            depth_detail = f"@@TRANCOUNT is {self._transaction_depth()}"
                        except BaseException:  # noqa: BLE001 - diagnostic best effort
                            depth_detail = "@@TRANCOUNT could not be read"
                    else:
                        depth_detail = "@@TRANCOUNT was not re-read after the interruption"
                    commit_detail = (
                        " COMMIT TRANSACTION was attempted and may have completed."
                        if commit_attempted
                        else ""
                    )
                    _add_exception_note(
                        exc,
                        f"ROLLBACK TRANSACTION failed.{commit_detail} Diagnostic: "
                        f"{depth_detail}. Publication durability and transit state are "
                        "uncertain.",
                    )
                    cleanup_transit = False
                    _add_exception_note(
                        exc,
                        f"Verify transit table {transit_fqn!r} and target "
                        f"{target_fqn!r}; the transit may have been committed, rolled "
                        "back, or left pending because rollback was not confirmed.",
                    )
                    if not isinstance(rollback_exc, Exception):
                        raise
                target_restored = False
                if rollback_succeeded:
                    try:
                        target_restored = self._table_type(target_fqn) == "BASE TABLE"
                    except BaseException:  # noqa: BLE001 - catalog check best effort
                        target_restored = False
                if rollback_succeeded and not target_restored:
                    cleanup_transit = False
                    _add_exception_note(
                        exc,
                        f"Verify transit table {transit_fqn!r} and target "
                        f"{target_fqn!r}; target restoration was not confirmed after "
                        "rollback.",
                    )
            raise
        finally:
            if transit_may_exist and cleanup_transit:
                self._drop_transit(
                    transit_local,
                    transit_fqn,
                    succeeded=succeeded,
                    publication_error=publication_error,
                )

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
