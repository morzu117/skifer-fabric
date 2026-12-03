"""Stateful test double for connector conformance; it proves nothing about Fabric.

SQLite owns rows and transactional rollback, while this adapter deliberately makes
the parts relevant to the connector stricter: schemas are explicit, identifiers are
case-sensitive, cross-database writes are rejected, catalog predicates are matched
by name, type facets are retained, and every statement in a submitted batch runs.
Only the opt-in real-Warehouse suite can establish actual Fabric behaviour.
"""

from __future__ import annotations

import copy
import re
import sqlite3
from collections.abc import Iterable

import sqlglot
from sqlglot import exp

_RENAME = re.compile(
    r"EXEC\s+sp_rename\s+N'((?:''|[^'])+)'\s*,\s*N'((?:''|[^'])+)'\s*\Z",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_OR_ALTER_VIEW = re.compile(
    r"CREATE\s+OR\s+ALTER\s+VIEW\s+(.+?)\s+AS\s+(.+)\Z",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_SCHEMA = re.compile(r"CREATE\s+SCHEMA\s+(.+)\Z", re.IGNORECASE | re.DOTALL)
_DROP_SCHEMA = re.compile(r"DROP\s+SCHEMA\s+(.+)\Z", re.IGNORECASE | re.DOTALL)
_CATALOG_PARAMETER = re.compile(
    r"\[?(TABLE_CATALOG|TABLE_SCHEMA|TABLE_NAME)\]?\s*=\s*\?",
    re.IGNORECASE,
)


def _unquote_part(part: str) -> str:
    part = part.strip()
    if part.startswith("[") and part.endswith("]"):
        return part[1:-1].replace("]]", "]")
    return part


def _split_relation(name: str) -> list[str]:
    """Split the simple literal/bracketed names emitted by the connector."""
    parts: list[str] = []
    current: list[str] = []
    bracketed = False
    index = 0
    while index < len(name):
        char = name[index]
        if char == "[" and not bracketed:
            bracketed = True
        elif char == "]" and bracketed:
            if index + 1 < len(name) and name[index + 1] == "]":
                current.extend((char, char))
                index += 1
            else:
                bracketed = False
        elif char == "." and not bracketed:
            parts.append(_unquote_part("".join(current)))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    parts.append(_unquote_part("".join(current)))
    return parts


def _integer(value) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


class FabricEmulatorConnection:
    """Minimal DB-API connection backed by a strict in-memory SQLite database."""

    def __init__(
        self,
        *,
        database: str = "Warehouse",
        schema: str = "dbo",
        autocommit: bool = True,
    ):
        self.database = database
        self.schema = schema
        self.autocommit = autocommit
        self.transaction_depth = 0
        self._sqlite = sqlite3.connect(":memory:", isolation_level=None)
        self._sqlite.execute("PRAGMA case_sensitive_like = ON")
        self.schemas: set[tuple[str, str]] = set()
        self.type_details: dict[str, list[tuple]] = {}
        self._type_snapshot: dict[str, list[tuple]] | None = None
        self.cursors: list[FabricEmulatorCursor] = []
        self.transferred_cursors: set[FabricEmulatorCursor] = set()

    def cursor(self):
        cursor = FabricEmulatorCursor(self)
        self.cursors.append(cursor)
        return cursor

    def mark_transferred(self, cursor) -> None:
        self.transferred_cursors.add(cursor)

    def assert_internal_cursors_closed(self) -> None:
        leaked = [
            cursor
            for cursor in self.cursors
            if not cursor.closed and cursor not in self.transferred_cursors
        ]
        if leaked:
            statements = [cursor.last_sql for cursor in leaked]
            raise AssertionError(f"Connector-owned cursors were not closed: {statements!r}")

    def close_transferred_cursors(self) -> None:
        for cursor in self.transferred_cursors:
            if not cursor.closed:
                cursor.close()

    def close(self) -> None:
        self.close_transferred_cursors()
        self._sqlite.close()

    def _qualified_parts(self, parts: Iterable[str]) -> list[str]:
        values = list(parts)
        if len(values) == 1:
            values = [self.database, self.schema, *values]
        elif len(values) == 2:
            values = [self.database, *values]
        if len(values) != 3:
            raise ValueError(f"Expected one to three relation parts, got {values!r}")
        return values

    def _physical_name(self, parts: Iterable[str]) -> str:
        return "__".join(self._qualified_parts(parts))

    def _require_schema(self, parts: Iterable[str]) -> list[str]:
        values = self._qualified_parts(parts)
        if (values[0], values[1]) not in self.schemas:
            raise sqlite3.OperationalError(
                f"invalid schema {values[0]}.{values[1]} (case-sensitive)"
            )
        return values

    def _require_writable(self, parts: Iterable[str]) -> list[str]:
        values = self._require_schema(parts)
        if values[0] != self.database:
            raise sqlite3.OperationalError(
                f"writes to another database are forbidden: {values[0]}"
            )
        return values

    def _relation_exists_exact(self, physical: str) -> bool:
        return (
            self._sqlite.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ? COLLATE BINARY "
                "AND type IN ('table', 'view')",
                (physical,),
            ).fetchone()
            is not None
        )

    def _relation_from_table(self, table: exp.Table, ctes: set[str]) -> exp.Table:
        if not table.catalog and not table.db and table.name in ctes:
            return table
        parts = [part for part in (table.catalog, table.db, table.name) if part]
        values = self._require_schema(parts)
        physical = self._physical_name(values)
        folded = self._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE lower(name) = lower(?) "
            "AND type IN ('table', 'view')",
            (physical,),
        ).fetchone()
        if folded is not None and not self._relation_exists_exact(physical):
            raise sqlite3.OperationalError(f'no such table: "{physical}"')
        return exp.Table(
            this=exp.Identifier(this=physical, quoted=True),
            alias=table.args.get("alias"),
        )

    def translate(self, sql: str) -> str:
        tree = sqlglot.parse_one(sql, read="tsql")
        ctes = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
        tree = tree.transform(
            lambda node: self._relation_from_table(node, ctes)
            if isinstance(node, exp.Table)
            else node
        )
        return tree.sql(dialect="sqlite")

    @staticmethod
    def _data_type_details(
        data_type: exp.DataType,
    ) -> tuple[str, int | None, int | None, int | None, int | None]:
        rendered = data_type.sql(dialect="tsql").upper()
        base = rendered.split("(", 1)[0]
        values: list[str] = []
        if "(" in rendered and rendered.endswith(")"):
            values = [value.strip() for value in rendered.split("(", 1)[1][:-1].split(",")]
        character_length = None
        precision = None
        scale = None
        datetime_precision = None
        if base in {"CHAR", "NCHAR", "VARCHAR", "NVARCHAR"}:
            character_length = (
                -1
                if values and values[0] == "MAX"
                else _integer(values[0]) if values else None
            )
        elif base in {"DECIMAL", "NUMERIC"}:
            precision = _integer(values[0]) if values else None
            scale = _integer(values[1]) if len(values) > 1 else None
        elif base in {"DATETIME2", "DATETIMEOFFSET", "TIME"}:
            datetime_precision = _integer(values[0]) if values else None
        return base, character_length, precision, scale, datetime_precision

    def _metadata_from_create(self, tree: exp.Create) -> tuple[str, list[tuple]] | None:
        schema = tree.this if isinstance(tree.this, exp.Schema) else None
        table = schema.this if schema is not None else tree.this
        if not isinstance(table, exp.Table):
            return None
        parts = [part for part in (table.catalog, table.db, table.name) if part]
        values = self._require_writable(parts)
        physical = self._physical_name(values)
        details: list[tuple] = []
        if schema is not None:
            for definition in schema.expressions:
                if not isinstance(definition, exp.ColumnDef):
                    continue
                kind = definition.args.get("kind")
                if not isinstance(kind, exp.DataType):
                    continue
                nullable = not any(
                    isinstance(constraint.args.get("kind"), exp.NotNullColumnConstraint)
                    for constraint in definition.args.get("constraints") or []
                )
                details.append((definition.name, *self._data_type_details(kind), nullable))
        return physical, details

    def _metadata_from_select(self, tree: exp.Expression, physical: str) -> list[tuple]:
        select = tree.args.get("expression") if isinstance(tree, exp.Create) else tree
        if not isinstance(select, exp.Query):
            return []
        details: list[tuple] = []
        for projection in select.selects:
            name = projection.alias_or_name
            expression = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(expression, exp.Cast) and isinstance(
                expression.args.get("to"), exp.DataType
            ):
                facets = self._data_type_details(expression.args["to"])
            elif isinstance(expression, exp.Literal) and expression.is_string:
                facets = ("VARCHAR", 8000, None, None, None)
            elif isinstance(expression, exp.Literal):
                facets = ("INTEGER", None, 10, 0, None)
            elif isinstance(expression, exp.Column):
                source = next(iter(select.find_all(exp.Table)), None)
                source_details = []
                if source is not None:
                    source_parts = [
                        part for part in (source.catalog, source.db, source.name) if part
                    ]
                    source_details = self.type_details.get(
                        self._physical_name(source_parts), []
                    )
                found = next(
                    (row for row in source_details if row[0] == expression.name), None
                )
                facets = (
                    found[1:6]
                    if found
                    else ("VARCHAR", 8000, None, None, None)
                )
            else:
                facets = ("VARCHAR", 8000, None, None, None)
            details.append((name, *facets, True))
        if not details:
            columns = self._sqlite.execute(f'PRAGMA table_info("{physical}")').fetchall()
            details = [
                (
                    name,
                    (declared or "VARCHAR").upper(),
                    None,
                    None,
                    None,
                    None,
                    not bool(not_null),
                )
                for _, name, declared, not_null, _, _ in columns
            ]
        return details

    def catalog_rows(self, sql: str, params: tuple) -> tuple[list[tuple], tuple[str, ...]]:
        parameter_names = [match.upper() for match in _CATALOG_PARAMETER.findall(sql)]
        if len(parameter_names) != len(params):
            raise ValueError("Catalog parameters must match named WHERE predicates")
        filters = dict(zip(parameter_names, params, strict=True))
        catalog = filters.get("TABLE_CATALOG", self.database)
        schema = filters.get("TABLE_SCHEMA", self.schema)
        table = filters.get("TABLE_NAME")
        if table is None:
            raise ValueError("Catalog emulation requires a TABLE_NAME predicate")
        physical = self._physical_name((catalog, schema, table))
        row = self._sqlite.execute(
            "SELECT type FROM sqlite_master WHERE name = ? COLLATE BINARY "
            "AND type IN ('table', 'view')",
            (physical,),
        ).fetchone()
        if "INFORMATION_SCHEMA.TABLES" in sql.upper():
            names = ("TABLE_CATALOG", "TABLE_SCHEMA", "TABLE_NAME")
            if "TABLE_TYPE" in sql.upper():
                names += ("TABLE_TYPE",)
            if row is None:
                return [], names
            table_type = "BASE TABLE" if row[0] == "table" else "VIEW"
            values = (catalog, schema, table)
            return [values + ((table_type,) if len(names) == 4 else ())], names

        detailed = "CHARACTER_MAXIMUM_LENGTH" in sql.upper()
        names = (
            "TABLE_CATALOG",
            "TABLE_SCHEMA",
            "TABLE_NAME",
            "COLUMN_NAME",
            "DATA_TYPE",
        )
        names += (
            (
                "CHARACTER_MAXIMUM_LENGTH",
                "NUMERIC_PRECISION",
                "NUMERIC_SCALE",
                "DATETIME_PRECISION",
            )
            if detailed
            else ("IS_NULLABLE",)
        )
        if row is None:
            return [], names
        details = self.type_details.get(physical)
        if details is None:
            columns = self._sqlite.execute(f'PRAGMA table_info("{physical}")').fetchall()
            details = [
                (
                    name,
                    (declared or "VARCHAR").upper(),
                    None,
                    None,
                    None,
                    None,
                    not bool(not_null),
                )
                for _, name, declared, not_null, _, _ in columns
            ]
        result = []
        for name, data_type, char_length, precision, scale, dt_precision, nullable in details:
            prefix = (catalog, schema, table, name, data_type)
            result.append(
                (*prefix, char_length, precision, scale, dt_precision)
                if detailed
                else (*prefix, "YES" if nullable else "NO")
            )
        return result, names


class FabricEmulatorCursor:
    """DB-API cursor wrapper with synthetic rows for emulated primitives."""

    def __init__(self, connection: FabricEmulatorConnection):
        self.connection = connection
        self._cursor = connection._sqlite.cursor()
        self.closed = False
        self.description = None
        self.last_sql: str | None = None
        self._synthetic_rows: list[tuple] | None = None

    @staticmethod
    def _description(names: Iterable[str]):
        return [(name, None, None, None, None, None, None) for name in names]

    def _set_synthetic(self, rows: list[tuple], names: Iterable[str]) -> None:
        self._synthetic_rows = list(rows)
        self.description = self._description(names)

    def execute(self, sql, params=None):
        if self.closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed cursor")
        self.last_sql = sql
        statements = [
            statement
            for statement in sqlglot.parse(sql, read="tsql")
            if not isinstance(statement, exp.Semicolon)
        ]
        if len(statements) > 1:
            if params is not None:
                raise ValueError("Parameters are unsupported for multi-statement batches")
            for statement in statements:
                self._execute_one(statement.sql(dialect="tsql"), None)
            return self
        return self._execute_one(sql, params)

    def _execute_one(self, sql, params=None):
        normalized = sql.strip().rstrip(";")
        upper = normalized.upper()
        self._synthetic_rows = None
        self.description = None

        if upper == "SELECT DB_NAME()":
            self._set_synthetic([(self.connection.database,)], ("DB_NAME()",))
            return self
        if upper == "SELECT @@TRANCOUNT":
            self._set_synthetic(
                [(self.connection.transaction_depth,)], ("@@TRANCOUNT",)
            )
            return self
        if upper in {"BEGIN", "BEGIN TRANSACTION"}:
            if self.connection.transaction_depth == 0:
                self.connection._sqlite.execute("BEGIN")
                self.connection._type_snapshot = copy.deepcopy(
                    self.connection.type_details
                )
            self.connection.transaction_depth += 1
            return self
        if upper in {"COMMIT", "COMMIT TRANSACTION"}:
            if self.connection.transaction_depth == 0:
                raise sqlite3.OperationalError("No transaction to commit")
            self.connection.transaction_depth -= 1
            if self.connection.transaction_depth == 0:
                self.connection._sqlite.execute("COMMIT")
                self.connection._type_snapshot = None
            return self
        if upper in {"ROLLBACK", "ROLLBACK TRANSACTION"}:
            if self.connection.transaction_depth == 0:
                raise sqlite3.OperationalError("No transaction to roll back")
            self.connection._sqlite.execute("ROLLBACK")
            self.connection.transaction_depth = 0
            if self.connection._type_snapshot is not None:
                self.connection.type_details = self.connection._type_snapshot
            self.connection._type_snapshot = None
            return self
        if "INFORMATION_SCHEMA.TABLES" in upper or "INFORMATION_SCHEMA.COLUMNS" in upper:
            if params is None:
                raise ValueError("Catalog emulation requires bound parameters")
            rows, names = self.connection.catalog_rows(sql, tuple(params))
            self._set_synthetic(rows, names)
            return self

        create_schema = _CREATE_SCHEMA.fullmatch(normalized)
        if create_schema:
            schema = _unquote_part(create_schema.group(1))
            key = (self.connection.database, schema)
            if key in self.connection.schemas:
                raise sqlite3.OperationalError(f"schema already exists: {schema}")
            self.connection.schemas.add(key)
            return self
        drop_schema = _DROP_SCHEMA.fullmatch(normalized)
        if drop_schema:
            schema = _unquote_part(drop_schema.group(1))
            prefix = f"{self.connection.database}__{schema}__"
            remaining = self.connection._sqlite.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE ? "
                "AND type IN ('table', 'view')",
                (f"{prefix}%",),
            ).fetchall()
            if remaining:
                raise sqlite3.OperationalError(f"schema is not empty: {schema}")
            try:
                self.connection.schemas.remove((self.connection.database, schema))
            except KeyError as exc:
                raise sqlite3.OperationalError(f"invalid schema {schema}") from exc
            return self

        rename = _RENAME.fullmatch(normalized)
        if rename:
            old_literal = rename.group(1).replace("''", "'")
            new_name = rename.group(2).replace("''", "'")
            old_parts = self.connection._require_writable(_split_relation(old_literal))
            old_physical = self.connection._physical_name(old_parts)
            new_parts = [*old_parts[:-1], new_name]
            new_physical = self.connection._physical_name(new_parts)
            if not self.connection._relation_exists_exact(old_physical):
                raise sqlite3.OperationalError(f"no such table: {old_physical}")
            self._cursor.execute(
                f'ALTER TABLE "{old_physical}" RENAME TO "{new_physical}"'
            )
            if old_physical in self.connection.type_details:
                self.connection.type_details[new_physical] = (
                    self.connection.type_details.pop(old_physical)
                )
            return self

        view = _CREATE_OR_ALTER_VIEW.fullmatch(normalized)
        if view:
            parts = self.connection._require_writable(_split_relation(view.group(1)))
            physical = self.connection._physical_name(parts)
            select = self.connection.translate(view.group(2))
            self._cursor.execute(f'DROP VIEW IF EXISTS "{physical}"')
            self._cursor.execute(f'CREATE VIEW "{physical}" AS {select}')
            return self

        tree = sqlglot.parse_one(normalized, read="tsql")
        metadata = (
            self.connection._metadata_from_create(tree)
            if isinstance(tree, exp.Create)
            else None
        )
        mutation_target = None
        if isinstance(tree, (exp.Create, exp.Drop, exp.Insert, exp.Alter)):
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            if isinstance(target, exp.Table):
                parts = [
                    part for part in (target.catalog, target.db, target.name) if part
                ]
                values = self.connection._require_writable(parts)
                mutation_target = self.connection._physical_name(values)
                if (
                    isinstance(tree, (exp.Drop, exp.Alter))
                    and not self.connection._relation_exists_exact(mutation_target)
                    and not (isinstance(tree, exp.Drop) and tree.args.get("exists"))
                ):
                    raise sqlite3.OperationalError(
                        f"no such table: {mutation_target}"
                    )

        translated = self.connection.translate(normalized)
        if params is None:
            self._cursor.execute(translated)
        else:
            self._cursor.execute(translated, params)
        self.description = self._cursor.description

        if isinstance(tree, exp.Create) and metadata is not None:
            physical, details = metadata
            self.connection.type_details[physical] = (
                details or self.connection._metadata_from_select(tree, physical)
            )
        elif isinstance(tree, exp.Drop) and mutation_target is not None:
            self.connection.type_details.pop(mutation_target, None)
        return self

    def fetchone(self):
        if self._synthetic_rows is not None:
            return self._synthetic_rows.pop(0) if self._synthetic_rows else None
        return self._cursor.fetchone()

    def fetchall(self):
        if self._synthetic_rows is not None:
            rows, self._synthetic_rows = self._synthetic_rows, []
            return rows
        return self._cursor.fetchall()

    def fetchmany(self, size=None):
        if self._synthetic_rows is not None:
            size = 1 if size is None else size
            rows = self._synthetic_rows[:size]
            self._synthetic_rows = self._synthetic_rows[size:]
            return rows
        return self._cursor.fetchmany(size)

    def close(self):
        if not self.closed:
            self._cursor.close()
            self.closed = True
