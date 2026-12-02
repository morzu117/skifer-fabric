"""Stateful test double for connector conformance; it proves nothing about Fabric.

The design deliberately separates state from syntax.  SQLite owns tables, views,
rows, and transactional rollback in memory; sqlglot translates ordinary T-SQL
queries to SQLite after relation names are flattened.  A small explicit adapter
implements only the Fabric/SQL Server surface emitted by this connector and by
the shared conformance kit (catalog views, transaction scalars, ``sp_rename``,
and ``CREATE OR ALTER VIEW``).  This makes offline tests exercise real mutations
and rollback rather than replaying programmed replies, but cannot establish that
Microsoft Fabric accepts the syntax, metadata timing, types, locks, or driver
cursor behaviour.  Only the opt-in real-Warehouse suite can establish those.
"""

from __future__ import annotations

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


def _unquote_part(part: str) -> str:
    part = part.strip()
    if part.startswith("[") and part.endswith("]"):
        return part[1:-1].replace("]]", "]")
    return part


def _split_relation(name: str) -> list[str]:
    """Split the simple literal/bracketed names emitted by the connector."""
    parts = []
    current = []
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


class FabricEmulatorConnection:
    """Minimal DB-API connection backed by one autocommit SQLite database."""

    def __init__(self, *, database: str = "Warehouse", schema: str = "dbo"):
        self.database = database
        self.schema = schema
        self.autocommit = True
        self.transaction_depth = 0
        self._sqlite = sqlite3.connect(":memory:", isolation_level=None)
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

    def _physical_name(self, parts: Iterable[str]) -> str:
        values = list(parts)
        if len(values) == 1:
            values = [self.database, self.schema, *values]
        elif len(values) == 2:
            values = [self.database, *values]
        if len(values) != 3:
            raise ValueError(f"Expected one to three relation parts, got {values!r}")
        return "__".join(values)

    def _relation_from_table(self, table: exp.Table, ctes: set[str]) -> exp.Table:
        if not table.catalog and not table.db and table.name in ctes:
            return table
        parts = [part for part in (table.catalog, table.db, table.name) if part]
        physical = self._physical_name(parts)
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

    def catalog_rows(self, sql: str, params: tuple) -> tuple[list[tuple], tuple[str, ...]]:
        catalog, schema, table = params
        physical = self._physical_name((catalog, schema, table))
        row = self._sqlite.execute(
            "SELECT type FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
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
            if len(names) == 4:
                values += (table_type,)
            return [values], names

        detailed = "CHARACTER_MAXIMUM_LENGTH" in sql.upper()
        names = (
            "TABLE_CATALOG",
            "TABLE_SCHEMA",
            "TABLE_NAME",
            "COLUMN_NAME",
            "DATA_TYPE",
        )
        if detailed:
            names += (
                "CHARACTER_MAXIMUM_LENGTH",
                "NUMERIC_PRECISION",
                "NUMERIC_SCALE",
                "DATETIME_PRECISION",
            )
        else:
            names += ("IS_NULLABLE",)
        if row is None:
            return [], names
        columns = self._sqlite.execute(f'PRAGMA table_info("{physical}")').fetchall()
        result = []
        for _, name, declared_type, not_null, _, _ in columns:
            data_type = (declared_type or "").upper()
            if not data_type:
                observed = self._sqlite.execute(
                    f'SELECT typeof("{name}") FROM "{physical}" '
                    f'WHERE "{name}" IS NOT NULL LIMIT 1'
                ).fetchone()
                data_type = {
                    "integer": "INTEGER",
                    "real": "FLOAT",
                    "text": "VARCHAR",
                    "blob": "BLOB",
                }.get(None if observed is None else observed[0], "VARCHAR")
            prefix = (catalog, schema, table, name, data_type)
            if detailed:
                result.append((*prefix, None, None, None, None))
            else:
                result.append((*prefix, "NO" if not_null else "YES"))
        return result, names


class FabricEmulatorCursor:
    """DB-API cursor wrapper with synthetic rows for the emulated primitives."""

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
            self.connection.transaction_depth += 1
            return self
        if upper in {"COMMIT", "COMMIT TRANSACTION"}:
            if self.connection.transaction_depth == 0:
                raise sqlite3.OperationalError("No transaction to commit")
            self.connection.transaction_depth -= 1
            if self.connection.transaction_depth == 0:
                self.connection._sqlite.execute("COMMIT")
            return self
        if upper in {"ROLLBACK", "ROLLBACK TRANSACTION"}:
            if self.connection.transaction_depth == 0:
                raise sqlite3.OperationalError("No transaction to roll back")
            self.connection._sqlite.execute("ROLLBACK")
            self.connection.transaction_depth = 0
            return self
        if "INFORMATION_SCHEMA.TABLES" in upper or "INFORMATION_SCHEMA.COLUMNS" in upper:
            if params is None or len(params) != 3:
                raise ValueError("Catalog emulation requires three bound parameters")
            rows, names = self.connection.catalog_rows(sql, tuple(params))
            self._set_synthetic(rows, names)
            return self

        rename = _RENAME.fullmatch(normalized)
        if rename:
            old_literal = rename.group(1).replace("''", "'")
            new_name = rename.group(2).replace("''", "'")
            old_parts = _split_relation(old_literal)
            old_physical = self.connection._physical_name(old_parts)
            if len(old_parts) == 1:
                new_parts = [new_name]
            else:
                new_parts = [*old_parts[:-1], new_name]
            new_physical = self.connection._physical_name(new_parts)
            self._cursor.execute(
                f'ALTER TABLE "{old_physical}" RENAME TO "{new_physical}"'
            )
            return self

        view = _CREATE_OR_ALTER_VIEW.fullmatch(normalized)
        if view:
            physical = self.connection._physical_name(_split_relation(view.group(1)))
            select = self.connection.translate(view.group(2))
            self._cursor.execute(f'DROP VIEW IF EXISTS "{physical}"')
            self._cursor.execute(f'CREATE VIEW "{physical}" AS {select}')
            return self

        translated = self.connection.translate(normalized)
        if params is None:
            self._cursor.execute(translated)
        else:
            self._cursor.execute(translated, params)
        self.description = self._cursor.description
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
