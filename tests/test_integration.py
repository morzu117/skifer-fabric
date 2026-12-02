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
import warnings
from contextlib import closing
from datetime import datetime, timedelta, timezone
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


INTEGRATION_ENABLED = os.environ.get("SKIFER_FABRIC_INTEGRATION") == "1"
if INTEGRATION_ENABLED:
    missing_configuration = [
        name
        for name in ("SKIFER_FABRIC_DATABASE", "SKIFER_FABRIC_CONNECTION_STRING")
        if not os.environ.get(name)
    ]
    if missing_configuration:
        pytest.fail(
            "SKIFER_FABRIC_INTEGRATION=1 requires environment variables: "
            + ", ".join(missing_configuration),
            pytrace=False,
        )

pytestmark = pytest.mark.skipif(
    not INTEGRATION_ENABLED,
    reason="Real Fabric integration requires SKIFER_FABRIC_INTEGRATION=1",
)


def _connect(*, autocommit=True):
    import mssql_python

    # Keep the environment-provided secret out of a named local so --showlocals
    # cannot retain it after the driver call.
    return mssql_python.connect(
        os.environ["SKIFER_FABRIC_CONNECTION_STRING"], autocommit=autocommit
    )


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


def _rollback_if_open(connection) -> list[tuple[str, BaseException]]:
    errors = []
    try:
        depth = _fetch(connection, "SELECT @@TRANCOUNT")[0][0]
        if depth > 0:
            _execute(connection, "ROLLBACK TRANSACTION")
    except BaseException as error:  # noqa: BLE001 - teardown aggregates every failure
        errors.append(("ROLLBACK TRANSACTION", error))
    return errors


def _drop_schema_contents(connection, database: str, schema: str):
    errors: list[tuple[str, BaseException]] = []
    try:
        rows = _fetch(
            connection,
            f"SELECT [TABLE_NAME], [TABLE_TYPE] FROM "
            f"{_quote(database)}.INFORMATION_SCHEMA.TABLES "
            "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ?",
            (database, schema),
        )
    except BaseException as error:  # noqa: BLE001 - still attempt DROP SCHEMA
        rows = []
        errors.append(("list schema contents", error))
    for name, table_type in rows:
        object_type = "VIEW" if table_type == "VIEW" else "TABLE"
        try:
            _execute(connection, f"DROP {object_type} {_quote(schema)}.{_quote(name)}")
        except BaseException as error:  # noqa: BLE001 - attempt every remaining DROP
            errors.append((f"DROP {object_type} {name}", error))
    try:
        _execute(connection, f"DROP SCHEMA {_quote(schema)}")
    except BaseException as error:  # noqa: BLE001 - report with earlier DROP failures
        errors.append(("DROP SCHEMA", error))
    return errors


def _fail_cleanup(errors: list[tuple[str, BaseException]]) -> None:
    if errors:
        summary = "; ".join(
            f"{operation}: {type(error).__name__}" for operation, error in errors
        )
        pytest.fail(f"Fabric integration cleanup failures: {summary}", pytrace=False)


def _schema_name() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"skifer_it_{stamp}_{uuid4().hex}"


@pytest.fixture(scope="session", autouse=True)
def sweep_stale_schemas():
    connection = _connect()
    errors: list[tuple[str, BaseException]] = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    try:
        schemas = _fetch(
            connection,
            f"SELECT [SCHEMA_NAME] FROM {_quote(os.environ['SKIFER_FABRIC_DATABASE'])}."
            "INFORMATION_SCHEMA.SCHEMATA WHERE [SCHEMA_NAME] LIKE 'skifer_it[_]%'",
        )
        for (schema,) in schemas:
            try:
                created = datetime.strptime(
                    schema.removeprefix("skifer_it_").split("_", 1)[0],
                    "%Y%m%dT%H%M%SZ",
                ).replace(tzinfo=timezone.utc)
            except (AttributeError, ValueError):
                continue
            if created < cutoff:
                errors.extend(
                    _drop_schema_contents(
                        connection, os.environ["SKIFER_FABRIC_DATABASE"], schema
                    )
                )
    finally:
        errors.extend(_rollback_if_open(connection))
        connection.close()
    _fail_cleanup(errors)
    yield


@pytest.fixture
def warehouse():
    database = os.environ["SKIFER_FABRIC_DATABASE"]
    schema = _schema_name()
    connection = _connect()
    connector = FabricWarehouseConnector(connection, database=database, schema=schema)
    created = False
    try:
        _execute(connection, f"CREATE SCHEMA {_quote(schema)}")
        created = True
        yield connector
    finally:
        errors = _rollback_if_open(connection)
        if created:
            errors.extend(_drop_schema_contents(connection, database, schema))
        connection.close()
        _fail_cleanup(errors)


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


def test_h2_drop_and_sp_rename_are_atomic_for_a_concurrent_reader(
    warehouse, record_property
):
    """H2: classify a submitted read while DROP/rename is uncommitted.

    The writer pauses at COMMIT only after both DROP and ``sp_rename`` ran.  It
    waits until the reader has submitted ``execute`` and then gives that call a
    bounded interval to finish.  An old snapshot, a read blocked until commit,
    or a non-absence error are observations; only a missing-table result refutes
    H2.
    """
    name = f"H2Atomic_{uuid4().hex}"
    warehouse.write_table(name, "SELECT 1 AS [id]", "overwrite")
    writer_connection = _connect()
    reader_connection = _connect()
    writer = FabricWarehouseConnector(
        writer_connection, database=warehouse.database, schema=warehouse.schema
    )
    switch_complete = threading.Event()
    reader_submitted = threading.Event()
    reader_finished = threading.Event()
    commit_complete = threading.Event()
    writer_errors = []
    reader_errors = []
    observed = []
    completed_before_commit = []
    original_execute = writer._execute_internal

    def coordinated_execute(sql):
        if sql == "COMMIT TRANSACTION":
            assert reader_submitted.wait(timeout=10), "reader did not submit its query"
            completed_before_commit.append(reader_finished.wait(timeout=1))
            original_execute(sql)
            commit_complete.set()
            return
        original_execute(sql)
        if sql.startswith("EXEC sp_rename "):
            switch_complete.set()

    writer._execute_internal = coordinated_execute

    def overwrite():
        try:
            writer.write_table(name, "SELECT 2 AS [id]", "overwrite")
        except Exception as error:  # noqa: BLE001 - relayed to the assertion thread
            writer_errors.append(error)

    def read_during_switch():
        assert switch_complete.wait(timeout=10), "writer did not finish DROP + sp_rename"
        cursor = reader_connection.cursor()
        try:
            reader_submitted.set()
            cursor.execute(f"SELECT [id] FROM {_fqn(writer, name)}")
            observed.extend(tuple(row) for row in cursor.fetchall())
        except Exception as error:  # noqa: BLE001 - the hypothesis is precisely no error
            reader_errors.append(error)
        finally:
            reader_finished.set()
            cursor.close()

    writer_thread = threading.Thread(target=overwrite)
    reader_thread = threading.Thread(target=read_during_switch)
    cleanup_errors = []
    try:
        writer_thread.start()
        reader_thread.start()
        writer_thread.join(timeout=30)
        reader_thread.join(timeout=30)
        assert not writer_thread.is_alive() and not reader_thread.is_alive()
        assert not writer_errors
        assert completed_before_commit

        if reader_errors:
            message = str(reader_errors[0]).lower()
            missing_markers = ("invalid object", "does not exist", "not found", "no such table")
            outcome = (
                "table_absent"
                if any(marker in message for marker in missing_markers)
                else f"reader_error:{type(reader_errors[0]).__name__}"
            )
        elif completed_before_commit[0]:
            outcome = "old_snapshot" if observed == [(1,)] else f"precommit_rows:{observed!r}"
        else:
            assert commit_complete.is_set()
            outcome = "blocked_until_commit"

        record_property("h2_observation", outcome)
        warnings.warn(f"H2 observation: {outcome}", RuntimeWarning, stacklevel=1)
        assert outcome != "table_absent", "H2 refuted: reader observed an absent table"
    finally:
        cleanup_errors.extend(_rollback_if_open(writer_connection))
        cleanup_errors.extend(_rollback_if_open(reader_connection))
        writer_connection.close()
        reader_connection.close()
        _fail_cleanup(cleanup_errors)


def test_h3_autocommit_false_is_refused_before_any_mutation_or_begin(warehouse):
    """H3: the connector rejects autocommit=False without issuing BEGIN or DDL."""
    name = f"H3Marker_{uuid4().hex}"
    connection = _connect(autocommit=False)
    connector = FabricWarehouseConnector(
        connection, database=warehouse.database, schema=warehouse.schema
    )
    internal_sql = []
    original_execute = connector._execute_internal

    def observed_execute(sql):
        internal_sql.append(sql)
        return original_execute(sql)

    connector._execute_internal = observed_execute
    try:
        with pytest.raises(ValueError, match=r"autocommit=True"):
            connector.write_table(name, "SELECT 3 AS [id]", "overwrite")
        assert internal_sql == []
        assert not connector.table_exists(name)
    finally:
        cleanup_errors = _rollback_if_open(connection)
        connection.close()
        _fail_cleanup(cleanup_errors)


def test_h4_try_cast_varchar_max_persists_through_ctas(warehouse):
    """H4: compiled VARCHAR(MAX) preserves its facet and more than 8000 characters."""
    name = f"H4VarcharMax_{uuid4().hex}"
    source_name = f"H4Source_{uuid4().hex}"
    source = _fqn(warehouse, source_name)
    long_text = "7" * 9001
    _execute(
        warehouse.connection,
        f"CREATE TABLE {source} ([order_id] VARCHAR(MAX), [amount] FLOAT)",
    )
    _execute(
        warehouse.connection,
        f"INSERT INTO {source} ([order_id], [amount]) VALUES (?, ?)",
        (long_text, 1.5),
    )
    bounded = next(case for case in GOLDEN["cases"] if case["id"] == "bounded_casts")
    schema = yaml.safe_load(bounded["yaml"])
    schema["tables"][0]["name"] = f"{warehouse.schema}.{source_name}"
    compiled = warehouse.compile(parse_to_ir(parse_schema(yaml.safe_dump(schema))))

    warehouse.write_table(name, compiled, "overwrite")

    assert _fetch(
        warehouse.connection,
        f"SELECT [text] FROM {_fqn(warehouse, name)}",
    ) == [(long_text,)]
    assert _fetch(
        warehouse.connection,
        f"SELECT [CHARACTER_MAXIMUM_LENGTH] FROM "
        f"{_quote(warehouse.database)}.INFORMATION_SCHEMA.COLUMNS "
        "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ? "
        "AND [TABLE_NAME] = ? AND [COLUMN_NAME] = ?",
        (warehouse.database, warehouse.schema, name, "text"),
    ) == [(-1,)]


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


@pytest.fixture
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
    """H5: compare semantics via normalize, never a Fabric adjustment.

    The executed SQL intentionally differs from the frozen golden only in table
    names: each logical fixture is rebound to this test's unique physical schema
    so parallel or interrupted real runs cannot share state.
    """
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


def test_h10_records_two_active_cursor_behaviour(warehouse, record_property):
    """H10: observe, without presuming, whether a second execute is accepted or busy."""
    large_result = """
        WITH [digits] AS (
            SELECT [value] FROM (VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)) AS d([value])
        )
        SELECT TOP (50000) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) AS [row_number]
        FROM [digits] AS a
        CROSS JOIN [digits] AS b
        CROSS JOIN [digits] AS c
        CROSS JOIN [digits] AS d
        CROSS JOIN [digits] AS e
    """
    first = warehouse.execute_sql(large_result)
    try:
        assert first.fetchone() is not None
        try:
            second = warehouse.execute_sql("SELECT 2 AS [second_value]")
        except Exception as error:
            message = str(error).lower()
            busy_markers = ("busy", "pending results", "unconsumed", "another command")
            if not any(marker in message for marker in busy_markers):
                raise
            outcome = "busy"
        else:
            try:
                assert [tuple(row) for row in second.fetchall()] == [(2,)]
                outcome = "accepted"
            finally:
                second.close()
    finally:
        first.close()
    record_property("h10_observation", outcome)
    warnings.warn(f"H10 observation: {outcome}", RuntimeWarning, stacklevel=1)
    assert outcome in {"accepted", "busy"}


def test_h11_ctas_drop_and_sp_rename_run_in_an_explicit_transaction(warehouse):
    """H11: DROP sees depth one; a post-DROP failure rolls back without loss."""
    name = f"H11Transactional_{uuid4().hex}"
    warehouse.write_table(name, "SELECT 1 AS [id]", "overwrite")
    observed_depth = []
    original_execute = warehouse._execute_internal

    def fail_after_drop(sql):
        if sql.startswith("DROP TABLE "):
            observed_depth.extend(row[0] for row in _fetch(warehouse.connection, "SELECT @@TRANCOUNT"))
        if sql.startswith("EXEC sp_rename "):
            raise RuntimeError("injected failure after DROP")
        return original_execute(sql)

    warehouse._execute_internal = fail_after_drop
    with pytest.raises(RuntimeError, match="injected failure after DROP"):
        warehouse.write_table(name, "SELECT 2 AS [id]", "overwrite")

    assert observed_depth == [1]
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (1,)
    ]

    warehouse._execute_internal = original_execute
    warehouse.write_table(name, "SELECT 2 AS [id]", "overwrite")
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (2,)
    ]


def test_h12_warehouse_accepts_create_or_alter_view(warehouse):
    """H12: a Warehouse accepts the connector's CREATE OR ALTER VIEW statement."""
    name = f"H12View_{uuid4().hex}"

    warehouse.create_or_replace_view(name, "SELECT 12 AS [id]")
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (12,)
    ]

    warehouse.create_or_replace_view(name, "SELECT 120 AS [id]")
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (120,)
    ]


def test_h13_db_name_reliably_identifies_the_current_database(warehouse):
    """H13: DB_NAME() reliably identifies the current Warehouse database."""
    observed = [
        _fetch(warehouse.connection, "SELECT DB_NAME()")[0][0]
        for _ in range(3)
    ]
    assert observed == [warehouse.database] * 3


def test_h14_two_part_ddl_and_sp_rename_run_in_the_current_database(warehouse):
    """H14: two-part DDL and sp_rename run in the verified current database."""
    original = f"H14Original_{uuid4().hex}"
    renamed = f"H14Renamed_{uuid4().hex}"
    original_local = f"{_quote(warehouse.schema)}.{_quote(original)}"

    assert _fetch(warehouse.connection, "SELECT DB_NAME()") == [(warehouse.database,)]
    _execute(
        warehouse.connection,
        f"CREATE TABLE {original_local} AS SELECT 14 AS [id]",
    )
    _execute(
        warehouse.connection,
        f"EXEC sp_rename N'{original_local}', N'{renamed}'",
    )

    assert not warehouse.table_exists(original)
    assert warehouse.table_exists(renamed)
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, renamed)}") == [
        (14,)
    ]


def test_h15_autocommit_true_preserves_explicit_publication_transactions(warehouse):
    """H15: autocommit=True preserves explicit publication transactions."""
    name = f"H15Transactional_{uuid4().hex}"
    assert warehouse.connection.autocommit is True

    warehouse.write_table(name, "SELECT 15 AS [id]", "overwrite")
    warehouse.write_table(name, "SELECT 150 AS [id]", "overwrite")

    assert _fetch(warehouse.connection, "SELECT @@TRANCOUNT") == [(0,)]
    assert _fetch(warehouse.connection, f"SELECT [id] FROM {_fqn(warehouse, name)}") == [
        (150,)
    ]
