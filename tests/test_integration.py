"""Opt-in real Fabric Warehouse checks; written in 48.8, never run in that point.

Enable with ``SKIFER_FABRIC_INTEGRATION=1`` and the documented environment
variables.  Every scenario names the hypothesis it is intended to settle.  Row
parity always uses ``skifer.testing.normalize`` unchanged: any mismatch must
become a motivated Conditional or Refused matrix entry, never a relaxed or
target-specific comparison.

The module imports ``mssql_python`` only inside the connection factory, so a
normal collection neither requires nor imports a DB-API driver.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import closing, suppress
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from skifer.core.ir import parse_to_ir
from skifer.core.schema_loader import parse_schema
from skifer.testing.connector_conformance import ConnectorConformance
from skifer.testing.normalize import _rows

from skifer_fabric import FabricWarehouseConnector

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = json.loads((FIXTURES / "fabric_sql.json").read_text(encoding="utf-8"))
REFERENCE = json.loads((FIXTURES / "parity_reference.json").read_text(encoding="utf-8"))


def _configured() -> bool:
    if not os.environ.get("SKIFER_FABRIC_DATABASE"):
        return False
    if os.environ.get("SKIFER_FABRIC_CONNECTION_STRING"):
        return True
    return all(
        os.environ.get(name)
        for name in (
            "SKIFER_FABRIC_SERVER",
            "SKIFER_FABRIC_USER",
            "SKIFER_FABRIC_PASSWORD",
        )
    )


pytestmark = pytest.mark.skipif(
    os.environ.get("SKIFER_FABRIC_INTEGRATION") != "1" or not _configured(),
    reason=(
        "Real Fabric integration is opt-in and requires a database plus either "
        "SKIFER_FABRIC_CONNECTION_STRING or server/user/password variables"
    ),
)


def _connection_string() -> str:
    supplied = os.environ.get("SKIFER_FABRIC_CONNECTION_STRING")
    if supplied:
        return supplied
    values = {
        "Server": os.environ["SKIFER_FABRIC_SERVER"],
        "Database": os.environ["SKIFER_FABRIC_DATABASE"],
        "User Id": os.environ["SKIFER_FABRIC_USER"],
        "Password": os.environ["SKIFER_FABRIC_PASSWORD"],
        "Encrypt": "yes",
        "TrustServerCertificate": "no",
    }
    return ";".join(f"{key}={{{value.replace('}', '}}')}}}" for key, value in values.items())


def _connect():
    import mssql_python

    return mssql_python.connect(_connection_string(), autocommit=True)


def _quote(name: str) -> str:
    return f"[{name.replace(']', ']]')}]"


def _fqn(connector, name: str) -> str:
    return ".".join(_quote(part) for part in (connector.database, connector.schema, name))


def _execute(connection, sql: str, params=None) -> None:
    with closing(connection.cursor()) as cursor:
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)


def _fetch(connection, sql: str, params=None):
    with closing(connection.cursor()) as cursor:
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)
        return [tuple(row) for row in cursor.fetchall()]


def _drop_schema_contents(connection, database: str, schema: str) -> None:
    rows = _fetch(
        connection,
        f"SELECT [TABLE_NAME], [TABLE_TYPE] FROM {_quote(database)}.INFORMATION_SCHEMA.TABLES "
        "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ?",
        (database, schema),
    )
    for name, table_type in rows:
        object_type = "VIEW" if table_type == "VIEW" else "TABLE"
        _execute(connection, f"DROP {object_type} {_quote(schema)}.{_quote(name)}")


@pytest.fixture(scope="module")
def warehouse():
    database = os.environ["SKIFER_FABRIC_DATABASE"]
    schema = f"skifer_it_{uuid4().hex}"
    connection = _connect()
    connector = FabricWarehouseConnector(connection, database=database, schema=schema)
    created = False
    try:
        _execute(connection, f"CREATE SCHEMA {_quote(schema)}")
        created = True
        yield connector
    finally:
        if created:
            with suppress(Exception):
                _execute(connection, "ROLLBACK TRANSACTION")
            try:
                _drop_schema_contents(connection, database, schema)
            finally:
                _execute(connection, f"DROP SCHEMA {_quote(schema)}")
        connection.close()


class TestRealFabricConformanceH3H6H11(ConnectorConformance):
    """Full shared kit: H3 transaction guard, H6 catalog visibility, H11 publication DDL."""

    append_checks_types = True
    joins_caller_transaction = False
    supports_caller_transactions = True
    caller_begin_sql = "BEGIN TRANSACTION"
    caller_rollback_sql = "ROLLBACK TRANSACTION"

    @pytest.fixture(autouse=True)
    def _use_warehouse(self, warehouse):
        self._warehouse = warehouse

    def make_connector(self):
        return FabricWarehouseConnector(
            self._warehouse.connection,
            database=self._warehouse.database,
            schema=self._warehouse.schema,
        )


def test_h1_ctas_accepts_a_leading_with_clause(warehouse):
    """H1: Fabric CTAS accepts a CTE at the head of the authored SELECT."""
    warehouse.write_table(
        "H1CtasWith",
        "WITH [source] AS (SELECT 1 AS [id]) SELECT [id] FROM [source]",
        "overwrite",
    )
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, 'H1CtasWith')}") == [
        (1,)
    ]


def test_h2_drop_and_sp_rename_are_atomic_for_a_concurrent_reader(warehouse):
    """H2: a reader never observes the DROP/sp_rename interval of overwrite."""
    name = f"H2Atomic_{uuid4().hex}"
    warehouse.write_table(name, "SELECT 1 AS [id]", "overwrite")
    writer_connection = _connect()
    reader_connection = _connect()
    writer = FabricWarehouseConnector(
        writer_connection, database=warehouse.database, schema=warehouse.schema
    )
    dropped = threading.Event()
    reader_started = threading.Event()
    writer_errors = []
    reader_errors = []
    observed = []
    original_execute = writer._execute_internal

    def coordinated_execute(sql):
        original_execute(sql)
        if sql.startswith("DROP TABLE "):
            dropped.set()
            assert reader_started.wait(timeout=10), "concurrent reader did not start"

    writer._execute_internal = coordinated_execute

    def overwrite():
        try:
            writer.write_table(name, "SELECT 2 AS [id]", "overwrite")
        except Exception as error:  # noqa: BLE001 - relayed to the assertion thread
            writer_errors.append(error)

    def read_during_switch():
        assert dropped.wait(timeout=10), "writer did not reach DROP TABLE"
        reader_started.set()
        try:
            observed.extend(_fetch(reader_connection, f"SELECT [id] FROM {_fqn(writer, name)}"))
        except Exception as error:  # noqa: BLE001 - the hypothesis is precisely no error
            reader_errors.append(error)

    writer_thread = threading.Thread(target=overwrite)
    reader_thread = threading.Thread(target=read_during_switch)
    try:
        writer_thread.start()
        reader_thread.start()
        writer_thread.join(timeout=30)
        reader_thread.join(timeout=30)
        assert not writer_thread.is_alive() and not reader_thread.is_alive()
        assert not writer_errors and not reader_errors
        assert observed in ([(1,)], [(2,)])
    finally:
        writer_connection.close()
        reader_connection.close()


def test_h3_trancount_detects_and_preserves_a_caller_transaction(warehouse):
    """H3: @@TRANCOUNT through mssql-python detects caller work before mutation."""
    name = f"H3Marker_{uuid4().hex}"
    warehouse.write_table(name, "SELECT 1 AS [id]", "overwrite")
    table = _fqn(warehouse, name)
    _execute(warehouse.connection, "BEGIN TRANSACTION")
    try:
        _execute(warehouse.connection, f"INSERT INTO {table} VALUES (2)")
        with pytest.raises(ValueError, match="Active transaction"):
            warehouse.write_table(name, "SELECT 3 AS [id]", "overwrite")
        assert _fetch(warehouse.connection, "SELECT @@TRANCOUNT") == [(1,)]
    finally:
        _execute(warehouse.connection, "ROLLBACK TRANSACTION")
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {table}") == [(1,)]


def test_h4_try_cast_varchar_max_persists_through_ctas(warehouse):
    """H4: TRY_CAST(... AS VARCHAR(MAX)) is legal in a persisted Warehouse table."""
    name = f"H4VarcharMax_{uuid4().hex}"
    warehouse.write_table(
        name,
        "SELECT TRY_CAST(42 AS VARCHAR(MAX)) AS [text_value]",
        "overwrite",
    )
    assert _fetch(
        warehouse.connection, f"SELECT [text_value] FROM {_fqn(warehouse, name)}"
    ) == [("42",)]


def _fabric_type(duckdb_type: str) -> str:
    if duckdb_type == "DOUBLE":
        return "FLOAT"
    if duckdb_type == "VARCHAR":
        return "VARCHAR(8000)"
    return duckdb_type


def _decode(value):
    if isinstance(value, dict) and set(value) == {"decimal"}:
        return Decimal(value["decimal"])
    return value


@pytest.fixture(scope="module")
def parity_runtime(warehouse):
    physical = {name: f"parity_{uuid4().hex}_{name}" for name in REFERENCE["dataset"]}
    for name, dataset in REFERENCE["dataset"].items():
        table = _fqn(warehouse, physical[name])
        columns = dataset["columns"]
        types = [_fabric_type(column["duckdb_type"]) for column in columns]
        declaration = ", ".join(
            f"{_quote(column['name'])} {data_type}"
            for column, data_type in zip(columns, types, strict=True)
        )
        _execute(warehouse.connection, f"CREATE TABLE {table} ({declaration})")
        names = ", ".join(_quote(column["name"]) for column in columns)
        placeholders = ", ".join(f"CAST(? AS {data_type})" for data_type in types)
        for row in dataset["rows"]:
            _execute(
                warehouse.connection,
                f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
                tuple(_decode(value) for value in row),
            )
    return physical


@pytest.mark.parametrize(
    "case",
    [case for case in GOLDEN["cases"] if "sql" in case],
    ids=lambda case: case["id"],
)
def test_h5_non_refused_case_matches_unmodified_spark_reference(
    warehouse, parity_runtime, case
):
    """H5: compare semantics via skifer.testing.normalize, never a Fabric adjustment."""
    source = next(
        (reference for reference in REFERENCE["cases"] if reference["id"] == case["id"]),
        None,
    )
    assert source is not None, (
        f"Spark reference has no rows for {case['id']!r}; generate a new Spark reference "
        "instead of omitting the case or weakening normalization"
    )
    assert source["yaml"] == case["yaml"]
    schema = yaml.safe_load(case["yaml"])
    for table in schema["tables"]:
        table["name"] = f"{warehouse.schema}.{parity_runtime[table['name']]}"
    parsed = parse_to_ir(parse_schema(yaml.safe_dump(schema)))
    expected_rows = [tuple(_decode(value) for value in row) for row in source["rows_dataframe"]]
    expected = _rows(expected_rows, source["columns"], source["columns"])
    result = warehouse.execute_schema(parsed)
    with closing(result.dataframe) as cursor:
        names = [column[0] for column in cursor.description]
        assert sorted(names) == sorted(source["columns"])
        actual = _rows(cursor.fetchall(), names, source["columns"])
    assert actual == expected, (
        f"{case['id']}\nSQL: {warehouse.compile(parsed)}\n"
        f"Expected Spark rows: {expected!r}\nActual Fabric rows: {actual!r}"
    )


def test_h6_information_schema_is_immediately_visible(warehouse):
    """H6: same-session INFORMATION_SCHEMA sees a newly created exact-case object."""
    name = f"H6Visible_{uuid4().hex}"
    _execute(
        warehouse.connection,
        f"CREATE TABLE {_fqn(warehouse, name)} ([Id] INTEGER NOT NULL, [label] VARCHAR(32))",
    )
    assert warehouse.table_exists(name)
    assert [(column.name, column.nullable) for column in warehouse.columns(name)] == [
        ("Id", False),
        ("label", True),
    ]


def test_h10_mssql_python_allows_two_active_cursors_on_one_connection(warehouse):
    """H10: mssql-python permits a second execute while the first result is unconsumed."""
    first = warehouse.execute_sql("SELECT 1 AS [first_value]")
    try:
        second = warehouse.execute_sql("SELECT 2 AS [second_value]")
        try:
            assert second.fetchall() == [(2,)]
            assert first.fetchall() == [(1,)]
        finally:
            second.close()
    finally:
        first.close()


def test_h11_ctas_drop_and_sp_rename_run_in_an_explicit_transaction(warehouse):
    """H11: existing-target overwrite accepts CTAS, DROP and sp_rename in one transaction."""
    name = f"H11Transactional_{uuid4().hex}"
    warehouse.write_table(name, "SELECT 1 AS [id]", "overwrite")
    warehouse.write_table(name, "SELECT 2 AS [id]", "overwrite")
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (2,)
    ]
