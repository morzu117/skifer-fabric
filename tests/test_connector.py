import re

import pytest
from skifer.core.connector import (
    CatalogContract,
    ColumnInfo,
    ExecutionContract,
    ExecutionResult,
    PublicationContract,
    RowsContract,
)
from skifer.core.ir import parse_to_ir
from skifer.core.schema_loader import parse_schema
from skifer.core.sql_compiler import SqlCompilationError

from skifer_fabric import FabricWarehouseConnector
from skifer_fabric import connector as connector_module
from tests.fakes import Connection, ProgrammingError, Reply, Row

PARAMS = ("Warehouse", "Sales", "Orders")
PREDICATE = (
    "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ? AND [TABLE_NAME] = ?"
)
TABLES = (
    "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME] "
    "FROM [Warehouse].INFORMATION_SCHEMA.TABLES " + PREDICATE
)
COLUMNS = (
    "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], "
    "[COLUMN_NAME], [DATA_TYPE], [IS_NULLABLE] "
    "FROM [Warehouse].INFORMATION_SCHEMA.COLUMNS "
    + PREDICATE
    + " ORDER BY [ORDINAL_POSITION]"
)
COMPILED = (
    "WITH [Ord] AS (SELECT * FROM [Warehouse].[Sales].[Orders]) "
    "SELECT UPPER([country]) AS [Country] FROM [Ord]"
)


def reply(sql, **kwargs):
    return Reply(re.escape(sql), **kwargs)


def execute(sql, params=None):
    return ("execute", sql, params)


def connector(connection):
    return FabricWarehouseConnector(connection, database="Warehouse", schema="Sales")


def parsed_schema(body):
    return parse_to_ir(parse_schema(body))


def test_programmed_cursor_rejects_double_close_like_dbapi_driver():
    cursor = Connection().cursor()

    cursor.close()
    with pytest.raises(ProgrammingError):
        cursor.close()


def test_constructor_defaults_schema_and_borrows_connection():
    connection = Connection()
    instance = FabricWarehouseConnector(connection, database="Warehouse")

    assert instance.connection is connection
    assert instance.database == "Warehouse"
    assert instance.schema == "dbo"
    connection.assert_done([])


@pytest.mark.parametrize("label", ["database", "schema"])
@pytest.mark.parametrize(
    "value",
    ["", "   ", "a.b", "a`b", 'a"b', "a'b", "a[b", "a]b", "a\x00b"],
)
def test_constructor_refuses_invalid_literal_components(label, value):
    connection = Connection()
    kwargs = {"database": "Warehouse", "schema": "Sales", label: value}

    with pytest.raises(ValueError, match=label):
        FabricWarehouseConnector(connection, **kwargs)
    connection.assert_done([])


@pytest.mark.parametrize("label", ["database", "schema"])
def test_constructor_refuses_non_text_components(label):
    connection = Connection()
    kwargs = {"database": "Warehouse", "schema": "Sales", label: None}

    with pytest.raises(TypeError, match=label):
        FabricWarehouseConnector(connection, **kwargs)
    connection.assert_done([])


def test_constructor_requires_callable_cursor():
    class MissingCursor:
        pass

    with pytest.raises(TypeError, match=r"cursor\(\)"):
        FabricWarehouseConnector(MissingCursor(), database="Warehouse")


def test_contracts_metadata_native_cursor_and_publication_capabilities():
    connection = Connection(reply("SELECT 42", rows=[(42,)], names=("answer",)))
    instance = connector(connection)

    assert isinstance(instance, ExecutionContract)
    assert isinstance(instance, RowsContract)
    assert isinstance(instance, CatalogContract)
    assert isinstance(instance, PublicationContract)
    assert instance.capabilities.dialect == "fabric"
    assert instance.capabilities.writes == frozenset({"overwrite", "append"})
    assert instance.append_checks_types is True
    assert instance.supports_caller_transactions is True
    assert instance.joins_caller_transaction is False
    result = instance.execute_sql_with_metadata("SELECT 42")
    assert isinstance(result, ExecutionResult)
    assert result.dataframe is connection.cursors[0]
    assert result.statement_id is None
    assert result.metadata == {"dialect": "fabric"}
    assert not result.dataframe.closed
    result.dataframe.close()
    connection.assert_done([execute("SELECT 42")])


def test_execute_sql_preserves_caller_sql_byte_for_byte_and_uses_fresh_cursors():
    sql = "SELECT\t[Value]\r\nFROM [Sales].[Orders] -- untouched\n"
    connection = Connection(reply(sql), reply(sql))
    instance = connector(connection)

    first = instance.execute_sql(sql)
    # The programmed fake permits two live results; real drivers may reject this without MARS.
    second = instance.execute_sql(sql)
    assert first is not second
    assert connection.calls == [execute(sql), execute(sql)]
    connection.assert_done([execute(sql), execute(sql)], returned=(first, second))
    first.close()
    second.close()
    connection.assert_done([execute(sql), execute(sql)])


def test_execution_failure_closes_cursor_and_preserves_original_exception():
    original = RuntimeError("execute failed")
    connection = Connection(reply("SELECT 1", error=original))

    with pytest.raises(RuntimeError) as raised:
        connector(connection).execute_sql("SELECT 1")
    assert raised.value is original
    assert connection.cursors[0].closed
    connection.assert_done([execute("SELECT 1")])


def test_execution_failure_preserved_when_close_also_fails():
    original = RuntimeError("execute failed")
    connection = Connection(reply("SELECT 1", error=original))
    cursor = connection.cursor()
    cursor.close_error = RuntimeError("close failed")
    connection.cursors.clear()

    def cursor_factory():
        connection.cursors.append(cursor)
        return cursor

    connection.cursor = cursor_factory
    with pytest.raises(RuntimeError) as raised:
        connector(connection).execute_sql("SELECT 1")
    assert raised.value is original
    connection.assert_done([execute("SELECT 1")])


def test_execution_failure_is_replaced_by_baseexception_from_close():
    original = RuntimeError("execute failed")
    close_error = KeyboardInterrupt("close interrupted")
    connection = Connection(reply("SELECT 1", error=original))
    cursor = connection.cursor()
    cursor.close_error = close_error
    connection.cursors.clear()

    def cursor_factory():
        connection.cursors.append(cursor)
        return cursor

    connection.cursor = cursor_factory
    with pytest.raises(KeyboardInterrupt) as raised:
        connector(connection).execute_sql("SELECT 1")
    assert raised.value is close_error
    connection.assert_done([execute("SELECT 1")])


def test_fetch_rows_is_bounded_returns_string_keyed_dicts_and_closes_cursor():
    connection = Connection(
        reply(
            "SELECT rows",
            rows=[(1, "a"), (2, "b"), (3, "c")],
            names=("id", "label"),
        )
    )
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")

    assert instance.fetch_rows(cursor, 2) == [
        {"id": 1, "label": "a"},
        {"id": 2, "label": "b"},
    ]
    assert cursor.fetchmany_calls == [2]
    assert cursor.rows == [(3, "c")]
    assert cursor.closed
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_accepts_iterable_non_tuple_rows():
    rows = [Row(7, "driver row"), (8, "tuple")]
    connection = Connection(reply("SELECT rows", rows=rows, names=("id", "kind")))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")

    assert instance.fetch_rows(cursor, 2) == [
        {"id": 7, "kind": "driver row"},
        {"id": 8, "kind": "tuple"},
    ]
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_truncates_driver_result_that_exceeds_limit():
    connection = Connection(
        reply("SELECT rows", rows=[(1,), (2,), (3,), (4,), (5,)], names=("id",))
    )
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    cursor.fetchmany_extra_rows = 2

    assert instance.fetch_rows(cursor, 2) == [{"id": 1}, {"id": 2}]
    assert cursor.fetchmany_calls == [2]
    assert cursor.rows == [(5,)]
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_converts_dbapi_column_names_to_strings():
    connection = Connection(reply("SELECT rows", rows=[("x",)], names=(123,)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")

    assert instance.fetch_rows(cursor, 1) == [{"123": "x"}]
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_zero_skips_fetchmany_and_closes_cursor():
    connection = Connection(reply("SELECT rows", rows=[(1,)], names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    cursor.fetchmany_error = AssertionError("fetchmany must not be called")

    assert instance.fetch_rows(cursor, 0) == []
    assert cursor.fetchmany_calls == []
    assert cursor.rows == [(1,)]
    connection.assert_done([execute("SELECT rows")])


@pytest.mark.parametrize(
    ("limit", "error", "message"),
    [
        (-1, ValueError, "non-negative"),
        (1.5, TypeError, "integer"),
        ("1", TypeError, "integer"),
        (True, TypeError, "integer"),
    ],
)
def test_fetch_rows_refuses_invalid_limit_before_reading_and_closes(limit, error, message):
    connection = Connection(reply("SELECT rows", rows=[(1,)], names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    cursor.fetchmany_error = AssertionError("fetchmany must not be called")

    with pytest.raises(error, match=message):
        instance.fetch_rows(cursor, limit)
    assert cursor.fetchmany_calls == []
    assert cursor.rows == [(1,)]
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_refuses_duplicate_names_before_reading_and_closes():
    connection = Connection(reply("SELECT rows", rows=[(1, 2)], names=("id", "id")))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    cursor.fetchmany_error = AssertionError("fetchmany must not be called")

    with pytest.raises(ValueError, match=r"Duplicate result columns: \['id'\]"):
        instance.fetch_rows(cursor, 1)
    assert cursor.fetchmany_calls == []
    assert cursor.rows == [(1, 2)]
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_without_description_skips_fetchmany_and_closes():
    connection = Connection(reply("UPDATE rows"))
    instance = connector(connection)
    cursor = instance.execute_sql("UPDATE rows")
    cursor.fetchmany_error = AssertionError("fetchmany must not be called")

    assert instance.fetch_rows(cursor, 10) == []
    assert cursor.fetchmany_calls == []
    connection.assert_done([execute("UPDATE rows")])


def test_fetch_rows_propagates_fetchmany_error_and_closes():
    connection = Connection(reply("SELECT rows", names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    read_error = RuntimeError("read failed")
    cursor.fetchmany_error = read_error

    with pytest.raises(RuntimeError) as raised:
        instance.fetch_rows(cursor, 1)
    assert raised.value is read_error
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_propagates_close_error_without_read_error():
    connection = Connection(reply("SELECT rows", names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    close_error = RuntimeError("close failed")
    cursor.close_error = close_error

    with pytest.raises(RuntimeError) as raised:
        instance.fetch_rows(cursor, 1)
    assert raised.value is close_error
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_preserves_read_error_when_close_also_fails():
    connection = Connection(reply("SELECT rows", names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    read_error = RuntimeError("read failed")
    cursor.fetchmany_error = read_error
    cursor.close_error = RuntimeError("close failed")

    with pytest.raises(RuntimeError) as raised:
        instance.fetch_rows(cursor, 1)
    assert raised.value is read_error
    connection.assert_done([execute("SELECT rows")])


def test_fetch_rows_read_error_is_replaced_by_baseexception_from_close():
    connection = Connection(reply("SELECT rows", names=("id",)))
    instance = connector(connection)
    cursor = instance.execute_sql("SELECT rows")
    cursor.fetchmany_error = RuntimeError("read failed")
    close_error = KeyboardInterrupt("close interrupted")
    cursor.close_error = close_error

    with pytest.raises(KeyboardInterrupt) as raised:
        instance.fetch_rows(cursor, 1)
    assert raised.value is close_error
    connection.assert_done([execute("SELECT rows")])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Orders", "Warehouse.Sales.Orders"),
        ("Other.Orders", "Warehouse.Other.Orders"),
        ("Lakehouse.Other.Orders", "Lakehouse.Other.Orders"),
        ("MiXeD", "Warehouse.Sales.MiXeD"),
    ],
)
def test_resolve_fqn_preserves_case_and_resolves_one_to_three_parts(name, expected):
    connection = Connection()

    assert connector(connection).resolve_fqn(name) == expected
    assert connection.cursors == []
    connection.assert_done([])


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "a..b",
        ".a",
        "a.",
        "a. .b",
        "a.b.c.d",
        "a\x00b",
        "`a",
        'a"',
        "a'",
        "a[",
        "a]",
    ],
)
def test_resolve_fqn_refuses_invalid_or_quoted_names_before_sql(name):
    connection = Connection()

    with pytest.raises(ValueError):
        connector(connection).resolve_fqn(name)
    assert connection.cursors == []
    connection.assert_done([])


@pytest.mark.parametrize("name", [None, 1, ["Orders"]])
def test_resolve_fqn_refuses_non_text_names_before_sql(name):
    connection = Connection()

    with pytest.raises(TypeError):
        connector(connection).resolve_fqn(name)
    assert connection.cursors == []
    connection.assert_done([])


def test_table_exists_uses_bound_parameters_and_checks_all_names_exactly():
    connection = Connection(
        reply(TABLES, rows=[PARAMS]),
        reply(TABLES),
        reply(TABLES, rows=[("warehouse", "Sales", "Orders")]),
    )
    instance = connector(connection)

    assert instance.table_exists("Orders")
    assert not instance.table_exists("Missing")
    assert not instance.table_exists("Orders")
    assert connection.calls == [
        execute(TABLES, PARAMS),
        execute(TABLES, ("Warehouse", "Sales", "Missing")),
        execute(TABLES, PARAMS),
    ]
    connection.assert_done(
        [
            execute(TABLES, PARAMS),
            execute(TABLES, ("Warehouse", "Sales", "Missing")),
            execute(TABLES, PARAMS),
        ]
    )


@pytest.mark.parametrize(
    "row",
    [
        ("warehouse", "Sales", "Orders"),
        ("Warehouse", "sales", "Orders"),
        ("Warehouse", "Sales", "orders"),
    ],
)
def test_table_exists_rejects_catalog_rows_whose_case_differs(row):
    connection = Connection(reply(TABLES, rows=[row]))

    assert not connector(connection).table_exists("Orders")
    connection.assert_done([execute(TABLES, PARAMS)])


def test_catalog_uses_the_resolved_first_part_as_the_database():
    sql = TABLES.replace("[Warehouse]", "[Lakehouse]")
    params = ("Lakehouse", "Other", "Orders")
    connection = Connection(reply(sql, rows=[params]))

    assert connector(connection).table_exists("Lakehouse.Other.Orders")
    connection.assert_done([execute(sql, params)])


def test_columns_uses_bound_parameters_preserves_order_types_and_nullability():
    rows = [
        (*PARAMS, "Id", "bigint", "NO"),
        (*PARAMS, "Label", "varchar", "YES"),
        (*PARAMS, "Mystery", "decimal", "UNKNOWN"),
    ]
    connection = Connection(reply(COLUMNS, rows=rows))

    assert connector(connection).columns("Orders") == [
        ColumnInfo("Id", "bigint", False),
        ColumnInfo("Label", "varchar", True),
        ColumnInfo("Mystery", "decimal", False),
    ]
    connection.assert_done([execute(COLUMNS, PARAMS)])


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [("warehouse", "Sales", "Orders", "Id", "bigint", "NO")],
        [("Warehouse", "sales", "Orders", "Id", "bigint", "NO")],
        [("Warehouse", "Sales", "orders", "Id", "bigint", "NO")],
    ],
)
def test_columns_raises_lookup_error_when_absent_or_catalog_case_differs(rows):
    connection = Connection(reply(COLUMNS, rows=rows))

    with pytest.raises(LookupError, match="Warehouse.Sales.Orders"):
        connector(connection).columns("Orders")
    connection.assert_done([execute(COLUMNS, PARAMS)])


@pytest.mark.parametrize(
    "payload",
    [
        "Orders' OR 1=1",
        "Orders] WHERE 1=1",
        "Lakehouse].x.y",
        "db]--.s.t",
        "db'.s.t",
    ],
)
@pytest.mark.parametrize("method", ["table_exists", "columns"])
def test_catalog_injection_payload_never_reaches_a_cursor(payload, method):
    connection = Connection()

    with pytest.raises(ValueError, match="unquoted relation name"):
        getattr(connector(connection), method)(payload)
    assert connection.cursors == []
    connection.assert_done([])


@pytest.mark.parametrize(
    ("method", "sql"),
    [("table_exists", TABLES), ("columns", COLUMNS)],
)
def test_catalog_driver_error_is_preserved_and_internal_cursor_is_closed(method, sql):
    original = RuntimeError("catalog failed")
    connection = Connection(reply(sql, error=original))

    with pytest.raises(RuntimeError) as raised:
        getattr(connector(connection), method)("Orders")
    assert raised.value is original
    assert connection.cursors[0].closed
    connection.assert_done([execute(sql, PARAMS)])


def test_catalog_driver_error_is_preserved_when_close_also_fails():
    socket_error = OSError("socket failed")
    original = RuntimeError("catalog failed")
    original.__cause__ = socket_error
    connection = Connection(reply(TABLES, error=original))
    cursor = connection.cursor()
    cursor.close_error = RuntimeError("close failed")
    connection.cursors.clear()

    def cursor_factory():
        connection.cursors.append(cursor)
        return cursor

    connection.cursor = cursor_factory
    with pytest.raises(RuntimeError) as raised:
        connector(connection).table_exists("Orders")
    assert raised.value is original
    assert raised.value.__cause__ is socket_error
    assert cursor.closed
    connection.assert_done([execute(TABLES, PARAMS)])


def test_compile_and_execute_schema_use_resolved_bracketed_fqns_and_transfer_cursor():
    parsed = parsed_schema(
        """
        tables: [{name: Orders, alias: Ord}]
        select_final: [[country, Country, [upper]]]
        """
    )
    connection = Connection(reply(COMPILED, rows=[("FR",)], names=("Country",)))
    instance = connector(connection)

    assert instance.compile(parsed) == COMPILED
    result = instance.execute_schema(parsed)
    assert result.dataframe.fetchall() == [("FR",)]
    assert not result.dataframe.closed
    connection.assert_done([execute(COMPILED)], returned=(result.dataframe,))
    result.dataframe.close()
    connection.assert_done([execute(COMPILED)])


@pytest.mark.parametrize(
    "body",
    [
        """
        tables: [{name: Orders, alias: Ord}]
        select_final: [[sku, prefix, ["split:-,0"]]]
        """,
        """
        tables: [{name: Orders, alias: Ord, filter: ["sku:contains:[x]"]}]
        select_final: [[sku, sku]]
        """,
    ],
)
@pytest.mark.parametrize("method", ["compile", "execute_schema"])
def test_compile_and_execute_schema_refuse_unsafe_yaml_before_sql(body, method):
    connection = Connection()

    with pytest.raises(SqlCompilationError):
        getattr(connector(connection), method)(parsed_schema(body))
    assert connection.cursors == []
    connection.assert_done([])


def test_capability_and_pipeline_methods_delegate_to_shared_orchestration(monkeypatch):
    connection = Connection()
    instance = connector(connection)
    parsed = object()
    status = object()
    result = object()
    calls = []

    monkeypatch.setattr(
        connector_module,
        "capability",
        lambda target, key: calls.append(("capability", target, key)) or status,
    )
    monkeypatch.setattr(
        connector_module.pipeline,
        "report",
        lambda value, backend: calls.append(("report", value, backend)) or {"shared": True},
    )
    monkeypatch.setattr(
        connector_module.pipeline,
        "compile",
        lambda value, backend: calls.append(("compile", value, backend)) or "SELECT shared",
    )
    monkeypatch.setattr(
        connector_module.pipeline,
        "execute",
        lambda value, backend: calls.append(("execute", value, backend)) or result,
    )
    monkeypatch.setattr(
        connector_module.pipeline,
        "publish",
        lambda value, backend, fqn, mode: calls.append(
            ("publish", value, backend, fqn, mode)
        ),
    )

    assert instance.capability("op:upper") is status
    assert instance.report(parsed) == {"shared": True}
    assert instance.compile(parsed) == "SELECT shared"
    assert instance.execute_schema(parsed) is result
    assert instance.publish_schema(parsed, "Result", "overwrite") is None
    assert calls == [
        ("capability", "fabric", "op:upper"),
        ("report", parsed, instance),
        ("compile", parsed, instance),
        ("execute", parsed, instance),
        ("publish", parsed, instance, "Result", "overwrite"),
    ]
    connection.assert_done([])


def test_report_refuses_split_without_creating_a_cursor():
    parsed = parse_to_ir(
        parse_schema(
            """
            tables: [{name: Orders, alias: ord}]
            select_final: [[sku, prefix, ["split:-,0"]]]
            """
        )
    )
    connection = Connection()

    status = connector(connection).report(parsed)["op:split"]
    assert status.kind == "refused"
    assert status.reason
    assert connection.cursors == []
    connection.assert_done([])
