import re

import pytest
from skifer.core.ir import parse_to_ir
from skifer.core.pipeline import PublicationRefused
from skifer.core.schema_loader import parse_schema

from skifer_fabric import FabricWarehouseConnector
from skifer_fabric import connector as connector_module
from tests.fakes import Connection, Reply

DATABASE = "Warehouse"
SCHEMA = "Sales"
TARGET = "Result"
TRANSIT = f"{TARGET}__skifer_transit_{'a' * 32}"
TRANCOUNT = "SELECT @@TRANCOUNT"
PREDICATE = (
    "WHERE [TABLE_CATALOG] = ? AND [TABLE_SCHEMA] = ? AND [TABLE_NAME] = ?"
)
TABLE_TYPE = (
    "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], [TABLE_TYPE] "
    "FROM [Warehouse].INFORMATION_SCHEMA.TABLES " + PREDICATE
)
COLUMNS = (
    "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], "
    "[COLUMN_NAME], [DATA_TYPE], [IS_NULLABLE] "
    "FROM [Warehouse].INFORMATION_SCHEMA.COLUMNS "
    + PREDICATE
    + " ORDER BY [ORDINAL_POSITION]"
)
TARGET_LOCAL = "[Sales].[Result]"
TRANSIT_LOCAL = f"[Sales].[{TRANSIT}]"
SELECT = "SELECT 1 AS [id], 'first' AS [label]"
CTAS = f"CREATE TABLE {TRANSIT_LOCAL} AS {SELECT}"
RENAME = f"EXEC sp_rename N'{TRANSIT_LOCAL}', N'Result'"
CLEANUP = f"DROP TABLE IF EXISTS {TRANSIT_LOCAL}"


def reply(sql, **kwargs):
    return Reply(re.escape(sql), **kwargs)


def execute(sql, params=None):
    return ("execute", sql, params)


def connector(connection):
    return FabricWarehouseConnector(connection, database=DATABASE, schema=SCHEMA)


def table_type_reply(name, table_type=None):
    rows = [] if table_type is None else [(DATABASE, SCHEMA, name, table_type)]
    return reply(TABLE_TYPE, rows=rows)


def table_type_call(name):
    return execute(TABLE_TYPE, (DATABASE, SCHEMA, name))


def columns_reply(name, columns):
    rows = [(DATABASE, SCHEMA, name, column, kind, nullable) for column, kind, nullable in columns]
    return reply(COLUMNS, rows=rows)


def columns_call(name):
    return execute(COLUMNS, (DATABASE, SCHEMA, name))


@pytest.fixture(autouse=True)
def fixed_transit_uuid(monkeypatch):
    class FixedUuid:
        hex = "a" * 32

    monkeypatch.setattr(connector_module, "uuid4", FixedUuid)


def preflight(target_type=None):
    return [
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET, target_type),
        table_type_reply(TRANSIT),
    ]


def preflight_calls():
    return [execute(TRANCOUNT), table_type_call(TARGET), table_type_call(TRANSIT)]


def test_view_uses_one_statement_and_preserves_with_comment_and_whitespace_exactly():
    select = "WITH [s] AS (SELECT 1 AS [id])\r\nSELECT [id] FROM [s]; -- caller comment\n"
    ddl = f"CREATE OR ALTER VIEW [Sales].[Current] AS {select}"
    connection = Connection(reply(TRANCOUNT, rows=[(0,)]), reply(ddl))

    connector(connection).create_or_replace_view("Current", select)

    connection.assert_done([execute(TRANCOUNT), execute(ddl)])


def test_view_accepts_a_set_operation_without_rewriting_it():
    select = "SELECT 1 AS [id] UNION ALL SELECT 2 AS [id]"
    ddl = f"CREATE OR ALTER VIEW [Sales].[Current] AS {select}"
    connection = Connection(reply(TRANCOUNT, rows=[(0,)]), reply(ddl))

    connector(connection).create_or_replace_view("Current", select)

    connection.assert_done([execute(TRANCOUNT), execute(ddl)])


@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "DELETE FROM dbo.source",
        "SELECT * INTO dbo.changed FROM dbo.source",
        "WITH changed AS (DELETE FROM dbo.source OUTPUT deleted.id) SELECT * FROM changed",
    ],
)
def test_publication_refuses_unsafe_sql_by_tree_before_any_emission(api, sql):
    connection = Connection()
    instance = connector(connection)

    with pytest.raises(ValueError, match="SELECT"):
        if api == "view":
            instance.create_or_replace_view("Result", sql)
        else:
            instance.write_table("Result", sql, api)

    connection.assert_done([])


@pytest.mark.parametrize("mode", ["unknown", "merge", None])
def test_write_refuses_undeclared_modes_before_parsing_or_emission(mode):
    connection = Connection()

    with pytest.raises(ValueError, match="Unsupported write mode"):
        connector(connection).write_table("Result", "not even SQL", mode)

    connection.assert_done([])


@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_refuses_another_database_before_emission(api):
    connection = Connection()
    instance = connector(connection)

    with pytest.raises(ValueError, match="current database"):
        if api == "view":
            instance.create_or_replace_view("Other.Sales.Result", SELECT)
        else:
            instance.write_table("Other.Sales.Result", SELECT, api)

    connection.assert_done([])


@pytest.mark.parametrize("autocommit", [False, None])
@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_requires_explicit_true_autocommit_before_emission(autocommit, api):
    connection = Connection(autocommit=autocommit)
    if autocommit is None:
        del connection.autocommit
    instance = connector(connection)

    with pytest.raises(ValueError, match=r"autocommit=True"):
        if api == "view":
            instance.create_or_replace_view("Result", SELECT)
        else:
            instance.write_table("Result", SELECT, api)

    connection.assert_done([])


@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_refuses_active_caller_transaction_before_mutation(api):
    connection = Connection(reply(TRANCOUNT, rows=[(1,)]))
    instance = connector(connection)

    with pytest.raises(ValueError, match="Active caller transaction"):
        if api == "view":
            instance.create_or_replace_view("Result", SELECT)
        else:
            instance.write_table("Result", SELECT, api)

    connection.assert_done([execute(TRANCOUNT)])


def test_overwrite_absent_target_renames_transit_then_cleans_up():
    connection = Connection(
        *preflight(), reply(CTAS), reply(RENAME), reply(CLEANUP)
    )

    connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [*preflight_calls(), execute(CTAS), execute(RENAME), execute(CLEANUP)]
    )


def test_table_ctas_preserves_a_with_query_and_comment_byte_for_byte():
    select = "WITH [s] AS (SELECT 1 AS [id])\nSELECT [id] FROM [s] -- kept byte for byte\n"
    ctas = f"CREATE TABLE {TRANSIT_LOCAL} AS {select}"
    connection = Connection(
        *preflight(), reply(ctas), reply(RENAME), reply(CLEANUP)
    )

    connector(connection).write_table("Result", select, "overwrite")

    connection.assert_done(
        [*preflight_calls(), execute(ctas), execute(RENAME), execute(CLEANUP)]
    )


def test_overwrite_existing_table_switches_in_one_explicit_connector_transaction():
    connection = Connection(
        *preflight("BASE TABLE"),
        reply(CTAS),
        reply("BEGIN TRANSACTION"),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME),
        reply("COMMIT TRANSACTION"),
        reply(CLEANUP),
    )

    connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            execute(CTAS),
            execute("BEGIN TRANSACTION"),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("COMMIT TRANSACTION"),
            execute(CLEANUP),
        ]
    )


def test_overwrite_refuses_a_view_before_creating_transit():
    connection = Connection(
        reply(TRANCOUNT, rows=[(0,)]), table_type_reply(TARGET, "VIEW")
    )

    with pytest.raises(ValueError, match="expected BASE TABLE"):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done([execute(TRANCOUNT), table_type_call(TARGET)])


@pytest.mark.parametrize("target_type", [None, "VIEW"])
def test_append_refuses_absent_target_or_view_before_creating_transit(target_type):
    connection = Connection(
        reply(TRANCOUNT, rows=[(0,)]), table_type_reply(TARGET, target_type)
    )

    with pytest.raises(ValueError, match="expected BASE TABLE"):
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done([execute(TRANCOUNT), table_type_call(TARGET)])


def test_existing_transit_name_is_refused_before_mutation():
    connection = Connection(
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET),
        table_type_reply(TRANSIT, "BASE TABLE"),
    )

    with pytest.raises(ValueError, match="existing transit"):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(preflight_calls())


def test_append_checks_exact_names_and_types_then_inserts_in_target_order():
    target_columns = [("id", "bigint", "NO"), ("label", "varchar", "YES")]
    transit_columns = [("label", "varchar", "YES"), ("id", "bigint", "NO")]
    insert = (
        f"INSERT INTO {TARGET_LOCAL} ([id], [label]) "
        f"SELECT [id], [label] FROM {TRANSIT_LOCAL}"
    )
    connection = Connection(
        *preflight("BASE TABLE"),
        reply(CTAS),
        columns_reply(TRANSIT, transit_columns),
        columns_reply(TARGET, target_columns),
        reply("BEGIN TRANSACTION"),
        reply(insert),
        reply("COMMIT TRANSACTION"),
        reply(CLEANUP),
    )

    connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            execute("BEGIN TRANSACTION"),
            execute(insert),
            execute("COMMIT TRANSACTION"),
            execute(CLEANUP),
        ]
    )


@pytest.mark.parametrize(
    ("target_columns", "transit_columns", "message"),
    [
        (
            [("id", "bigint", "NO"), ("label", "varchar", "YES")],
            [("id", "bigint", "NO")],
            "missing",
        ),
        (
            [("id", "bigint", "NO")],
            [("id", "bigint", "NO"), ("extra", "int", "YES")],
            "extra",
        ),
        (
            [("id", "bigint", "NO")],
            [("id", "bigint", "NO"), ("id", "bigint", "NO")],
            "duplicates",
        ),
        (
            [("id", "bigint", "NO"), ("id", "bigint", "NO")],
            [("id", "bigint", "NO")],
            "duplicates",
        ),
        (
            [("id", "bigint", "NO")],
            [("id", "int", "NO")],
            "DATA_TYPE",
        ),
    ],
)
def test_append_refusals_after_ctas_always_clean_transit(
    target_columns, transit_columns, message
):
    connection = Connection(
        *preflight("BASE TABLE"),
        reply(CTAS),
        columns_reply(TRANSIT, transit_columns),
        columns_reply(TARGET, target_columns),
        reply(CLEANUP),
    )

    with pytest.raises(ValueError, match=message):
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            execute(CLEANUP),
        ]
    )


def test_ctas_failure_cleans_transit_and_preserves_original_exception():
    original = RuntimeError("ctas failed")
    connection = Connection(
        *preflight(), reply(CTAS, error=original), reply(CLEANUP)
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done([*preflight_calls(), execute(CTAS), execute(CLEANUP)])


@pytest.mark.parametrize("failed_statement", ["drop", "rename"])
def test_overwrite_transaction_failure_rolls_back_cleans_and_preserves_origin(
    failed_statement,
):
    original = RuntimeError(f"{failed_statement} failed")
    drop_error = original if failed_statement == "drop" else None
    rename_error = original if failed_statement == "rename" else None
    replies = [
        *preflight("BASE TABLE"),
        reply(CTAS),
        reply("BEGIN TRANSACTION"),
        reply(f"DROP TABLE {TARGET_LOCAL}", error=drop_error),
    ]
    expected = [
        *preflight_calls(),
        execute(CTAS),
        execute("BEGIN TRANSACTION"),
        execute(f"DROP TABLE {TARGET_LOCAL}"),
    ]
    if failed_statement == "rename":
        replies.append(reply(RENAME, error=rename_error))
        expected.append(execute(RENAME))
    replies.extend([reply("ROLLBACK TRANSACTION"), reply(CLEANUP)])
    expected.extend([execute("ROLLBACK TRANSACTION"), execute(CLEANUP)])
    connection = Connection(*replies)

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done(expected)


def test_insert_failure_rolls_back_cleans_and_preserves_original_exception():
    original = RuntimeError("insert failed")
    columns = [("id", "bigint", "NO"), ("label", "varchar", "YES")]
    insert = (
        f"INSERT INTO {TARGET_LOCAL} ([id], [label]) "
        f"SELECT [id], [label] FROM {TRANSIT_LOCAL}"
    )
    connection = Connection(
        *preflight("BASE TABLE"),
        reply(CTAS),
        columns_reply(TRANSIT, columns),
        columns_reply(TARGET, columns),
        reply("BEGIN TRANSACTION"),
        reply(insert, error=original),
        reply("ROLLBACK TRANSACTION"),
        reply(CLEANUP),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "append")

    assert raised.value is original
    connection.assert_done(
        [
            *preflight_calls(),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            execute("BEGIN TRANSACTION"),
            execute(insert),
            execute("ROLLBACK TRANSACTION"),
            execute(CLEANUP),
        ]
    )


def test_rollback_and_cleanup_failures_do_not_mask_original_exception():
    original = RuntimeError("drop failed")
    connection = Connection(
        *preflight("BASE TABLE"),
        reply(CTAS),
        reply("BEGIN TRANSACTION"),
        reply(f"DROP TABLE {TARGET_LOCAL}", error=original),
        reply("ROLLBACK TRANSACTION", error=RuntimeError("rollback failed")),
        reply(CLEANUP, error=RuntimeError("cleanup failed")),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done(
        [
            *preflight_calls(),
            execute(CTAS),
            execute("BEGIN TRANSACTION"),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute("ROLLBACK TRANSACTION"),
            execute(CLEANUP),
        ]
    )


def test_keyboard_interrupt_is_not_swallowed_and_transit_cleanup_is_attempted():
    original = KeyboardInterrupt("stop")
    connection = Connection(
        *preflight(), reply(CTAS, error=original), reply(CLEANUP)
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done([*preflight_calls(), execute(CTAS), execute(CLEANUP)])


def test_transit_names_are_unique_hex_suffixed_and_bounded(monkeypatch):
    class FakeUuid:
        def __init__(self, value):
            self.hex = value

    values = iter([FakeUuid("1" * 32), FakeUuid("2" * 32)])
    monkeypatch.setattr(connector_module, "uuid4", lambda: next(values))

    first = connector_module.FabricWarehouseConnector._transit_name("x" * 128)
    second = connector_module.FabricWarehouseConnector._transit_name("x" * 128)

    assert len(first) == len(second) == 128
    assert first != second
    assert first.endswith(f"__skifer_transit_{'1' * 32}")
    assert second.endswith(f"__skifer_transit_{'2' * 32}")


def test_publish_schema_refuses_core_data_product_scope_before_emission():
    parsed = parse_to_ir(
        parse_schema(
            """
            data_product: {id: finance.orders, version: 1.0.0, owner: finance}
            tables: [{name: Orders, alias: Ord}]
            select_final: [[id, id]]
            """
        )
    )
    connection = Connection()

    with pytest.raises(PublicationRefused, match="SkiferEngine"):
        connector(connection).publish_schema(parsed, "Result", "overwrite")

    connection.assert_done([])
