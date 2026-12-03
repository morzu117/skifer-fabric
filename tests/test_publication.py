import re
import warnings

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
DB_NAME = "SELECT DB_NAME()"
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
TYPE_DETAILS = (
    "SELECT [TABLE_CATALOG], [TABLE_SCHEMA], [TABLE_NAME], [COLUMN_NAME], "
    "[DATA_TYPE], [CHARACTER_MAXIMUM_LENGTH], [NUMERIC_PRECISION], "
    "[NUMERIC_SCALE], [DATETIME_PRECISION] "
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


def database_reply(database=DATABASE):
    return reply(DB_NAME, rows=[(database,)])


def table_type_reply(name, table_type=None):
    rows = [] if table_type is None else [(DATABASE, SCHEMA, name, table_type)]
    return reply(TABLE_TYPE, rows=rows)


def table_type_call(name):
    return execute(TABLE_TYPE, (DATABASE, SCHEMA, name))


def columns_reply(name, columns):
    rows = [
        (DATABASE, SCHEMA, name, column, kind, nullable)
        for column, kind, nullable in columns
    ]
    return reply(COLUMNS, rows=rows)


def columns_call(name):
    return execute(COLUMNS, (DATABASE, SCHEMA, name))


def type_details_reply(name, details):
    rows = [(DATABASE, SCHEMA, name, *detail) for detail in details]
    return reply(TYPE_DETAILS, rows=rows)


def type_details_call(name):
    return execute(TYPE_DETAILS, (DATABASE, SCHEMA, name))


@pytest.fixture(autouse=True)
def fixed_transit_uuid(monkeypatch):
    class FixedUuid:
        hex = "a" * 32

    monkeypatch.setattr(connector_module, "uuid4", FixedUuid)


def preflight(target_type=None):
    return [
        database_reply(),
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET, target_type),
        table_type_reply(TRANSIT),
    ]


def preflight_calls():
    return [
        execute(DB_NAME),
        execute(TRANCOUNT),
        table_type_call(TARGET),
        table_type_call(TRANSIT),
    ]


def mutation_precheck():
    return reply(TRANCOUNT, rows=[(0,)])


def mutation_precheck_call():
    return execute(TRANCOUNT)


def restored_target():
    return table_type_reply(TARGET, "BASE TABLE")


def restored_target_call():
    return table_type_call(TARGET)


def test_view_uses_one_statement_and_preserves_with_comment_and_whitespace_exactly():
    select = "WITH [s] AS (SELECT 1 AS [id])\r\nSELECT [id] FROM [s]; -- caller comment\n"
    ddl = f"CREATE OR ALTER VIEW [Sales].[Current] AS {select}"
    connection = Connection(
        database_reply(), reply(TRANCOUNT, rows=[(0,)]), reply(ddl)
    )

    connector(connection).create_or_replace_view("Current", select)

    connection.assert_done([execute(DB_NAME), execute(TRANCOUNT), execute(ddl)])


def test_view_accepts_a_set_operation_without_rewriting_it():
    select = "SELECT 1 AS [id] UNION ALL SELECT 2 AS [id]"
    ddl = f"CREATE OR ALTER VIEW [Sales].[Current] AS {select}"
    connection = Connection(
        database_reply(), reply(TRANCOUNT, rows=[(0,)]), reply(ddl)
    )

    connector(connection).create_or_replace_view("Current", select)

    connection.assert_done([execute(DB_NAME), execute(TRANCOUNT), execute(ddl)])


@pytest.mark.parametrize(
    ("select", "accepted"),
    [
        # T-SQL nests block comments, so the trailing alias remains code: one SELECT.
        pytest.param(
            "SELECT 1 /* outer /* nested */ still outer */ AS [id]",
            True,
            id="nested-block-comment-is-one-statement",
        ),
        # The semicolon belongs to the national string literal: one SELECT.
        pytest.param(
            "SELECT N'a;b' AS [value]",
            True,
            id="semicolon-in-national-string-is-data",
        ),
        # The semicolon belongs to the delimited identifier: one SELECT.
        pytest.param(
            "SELECT 1 AS [a;b]",
            True,
            id="semicolon-in-bracketed-identifier-is-data",
        ),
        # T-SQL tooling treats GO on its own line as a batch separator: two batches.
        pytest.param(
            "SELECT 1 AS [id]\nGO\nSELECT 2 AS [id]",
            False,
            id="go-separates-two-batches",
        ),
        # A final semicolon only terminates the single SELECT.
        pytest.param(
            "SELECT 1 AS [id];",
            True,
            id="final-semicolon-terminates-one-statement",
        ),
        # Everything after -- is a comment: one SELECT.
        pytest.param(
            "SELECT 1 AS [id] -- final",
            True,
            id="final-line-comment-is-not-code",
        ),
        # T-SQL does not execute tokens inside this block comment: one SELECT.
        pytest.param(
            "SELECT 1 AS [id] /* ; DROP TABLE x */",
            True,
            id="drop-text-in-comment-is-not-code",
        ),
    ],
)
def test_tsql_differential_corpus_is_refused_or_emitted_byte_for_byte(select, accepted):
    connection = Connection()
    instance = connector(connection)
    if not accepted:
        with pytest.raises(ValueError, match="SELECT"):
            instance.create_or_replace_view("Current", select)
        connection.assert_done([])
        return

    ddl = f"CREATE OR ALTER VIEW [Sales].[Current] AS {select}"
    connection.replies.extend(
        [database_reply(), reply(TRANCOUNT, rows=[(0,)]), reply(ddl)]
    )

    instance.create_or_replace_view("Current", select)

    connection.assert_done([execute(DB_NAME), execute(TRANCOUNT), execute(ddl)])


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


@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_refuses_connection_in_another_database_without_mutation(api):
    connection = Connection(database_reply("OtherWarehouse"))
    instance = connector(connection)

    with pytest.raises(ValueError, match="requires current database"):
        if api == "view":
            instance.create_or_replace_view("Result", SELECT)
        else:
            instance.write_table("Result", SELECT, api)

    connection.assert_done([execute(DB_NAME)])


@pytest.mark.parametrize("autocommit", [False, None])
@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_requires_explicit_true_autocommit_before_mutation(autocommit, api):
    connection = Connection(database_reply(), autocommit=autocommit)
    if autocommit is None:
        del connection.autocommit
    instance = connector(connection)

    with pytest.raises(ValueError, match=r"autocommit=True"):
        if api == "view":
            instance.create_or_replace_view("Result", SELECT)
        else:
            instance.write_table("Result", SELECT, api)

    connection.assert_done([execute(DB_NAME)])


@pytest.mark.parametrize("api", ["view", "overwrite", "append"])
def test_publication_refuses_active_caller_transaction_before_mutation(api):
    connection = Connection(database_reply(), reply(TRANCOUNT, rows=[(1,)]))
    instance = connector(connection)

    with pytest.raises(ValueError, match="Active transaction"):
        if api == "view":
            instance.create_or_replace_view("Result", SELECT)
        else:
            instance.write_table("Result", SELECT, api)

    connection.assert_done([execute(DB_NAME), execute(TRANCOUNT)])


def test_overwrite_absent_target_renames_transit_then_cleans_up():
    connection = Connection(
        *preflight(), mutation_precheck(), reply(CTAS), reply(RENAME), reply(CLEANUP)
    )

    connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(RENAME),
            execute(CLEANUP),
        ]
    )


def test_table_ctas_preserves_a_with_query_and_comment_byte_for_byte():
    select = "WITH [s] AS (SELECT 1 AS [id])\nSELECT [id] FROM [s] -- kept byte for byte\n"
    ctas = f"CREATE TABLE {TRANSIT_LOCAL} AS {select}"
    connection = Connection(
        *preflight(), mutation_precheck(), reply(ctas), reply(RENAME), reply(CLEANUP)
    )

    connector(connection).write_table("Result", select, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(ctas),
            execute(RENAME),
            execute(CLEANUP),
        ]
    )


def test_overwrite_existing_table_switches_in_one_explicit_connector_transaction():
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME),
        reply("COMMIT TRANSACTION"),
        reply(TRANCOUNT, rows=[(0,)]),
        reply(CLEANUP),
    )

    connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("COMMIT TRANSACTION"),
            execute(TRANCOUNT),
            execute(CLEANUP),
        ]
    )


def test_second_transaction_check_refuses_implicit_transaction_before_mutation():
    connection = Connection(
        *preflight("BASE TABLE"), reply(TRANCOUNT, rows=[(1,)])
    )

    with pytest.raises(ValueError, match="before BEGIN TRANSACTION"):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done([*preflight_calls(), execute(TRANCOUNT)])


def test_post_commit_transaction_check_reports_encompassing_transaction():
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME),
        reply("COMMIT TRANSACTION"),
        reply(TRANCOUNT, rows=[(1,)]),
        reply(CLEANUP),
    )

    with pytest.raises(ValueError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    message = str(raised.value)
    assert "connector COMMIT TRANSACTION was executed" in message
    assert "encompassing transaction remains" in message
    assert "not guaranteed durable" in message
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("COMMIT TRANSACTION"),
            execute(TRANCOUNT),
            execute(CLEANUP),
        ]
    )


def test_post_commit_depth_read_failure_warns_but_publication_succeeds():
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME),
        reply("COMMIT TRANSACTION"),
        reply(TRANCOUNT, error=RuntimeError("connection lost")),
        reply(CLEANUP),
    )

    with pytest.warns(
        RuntimeWarning,
        match="COMMIT completed; transaction depth could not be re-read",
    ):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("COMMIT TRANSACTION"),
            execute(TRANCOUNT),
            execute(CLEANUP),
        ]
    )


def test_committed_append_depth_warning_filter_error_does_not_fail_publication():
    columns = [("id", "bigint", "NO"), ("label", "varchar", "YES")]
    details = [
        ("id", "bigint", None, 19, 0, None),
        ("label", "varchar", 100, None, None, None),
    ]
    insert = (
        f"INSERT INTO {TARGET_LOCAL} ([id], [label]) "
        f"SELECT [id], [label] FROM {TRANSIT_LOCAL}"
    )
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        columns_reply(TRANSIT, columns),
        columns_reply(TARGET, columns),
        type_details_reply(TRANSIT, details),
        type_details_reply(TARGET, details),
        reply(insert),
        reply("COMMIT TRANSACTION"),
        reply(TRANCOUNT, error=RuntimeError("connection lost")),
        reply(CLEANUP),
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            type_details_call(TRANSIT),
            type_details_call(TARGET),
            execute(insert),
            execute("COMMIT TRANSACTION"),
            execute(TRANCOUNT),
            execute(CLEANUP),
        ]
    )


def test_overwrite_refuses_a_view_before_creating_transit():
    connection = Connection(
        database_reply(),
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET, "VIEW"),
    )

    with pytest.raises(ValueError, match="expected BASE TABLE"):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [execute(DB_NAME), execute(TRANCOUNT), table_type_call(TARGET)]
    )


@pytest.mark.parametrize("target_type", [None, "VIEW"])
def test_append_refuses_absent_target_or_view_before_creating_transit(target_type):
    connection = Connection(
        database_reply(),
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET, target_type),
    )

    with pytest.raises(ValueError, match="expected BASE TABLE"):
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [execute(DB_NAME), execute(TRANCOUNT), table_type_call(TARGET)]
    )


def test_existing_transit_name_is_refused_before_mutation():
    connection = Connection(
        database_reply(),
        reply(TRANCOUNT, rows=[(0,)]),
        table_type_reply(TARGET),
        table_type_reply(TRANSIT, "BASE TABLE"),
    )

    with pytest.raises(ValueError, match="existing transit"):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(preflight_calls())


def test_append_checks_exact_names_and_full_types_then_inserts_in_target_order():
    target_columns = [("id", "bigint", "NO"), ("label", "varchar", "YES")]
    transit_columns = [("label", "varchar", "YES"), ("id", "bigint", "NO")]
    target_details = [
        ("id", "bigint", None, 19, 0, None),
        ("label", "varchar", 100, None, None, None),
    ]
    transit_details = list(reversed(target_details))
    insert = (
        f"INSERT INTO {TARGET_LOCAL} ([id], [label]) "
        f"SELECT [id], [label] FROM {TRANSIT_LOCAL}"
    )
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        columns_reply(TRANSIT, transit_columns),
        columns_reply(TARGET, target_columns),
        type_details_reply(TRANSIT, transit_details),
        type_details_reply(TARGET, target_details),
        reply(insert),
        reply("COMMIT TRANSACTION"),
        reply(TRANCOUNT, rows=[(0,)]),
        reply(CLEANUP),
    )

    connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            type_details_call(TRANSIT),
            type_details_call(TARGET),
            execute(insert),
            execute("COMMIT TRANSACTION"),
            execute(TRANCOUNT),
            execute(CLEANUP),
        ]
    )


@pytest.mark.parametrize(
    ("kind", "target_detail", "transit_detail"),
    [
        (
            "decimal",
            ("value", "decimal", None, 38, 10, None),
            ("value", "decimal", None, 10, 2, None),
        ),
        (
            "varchar",
            ("value", "varchar", 100, None, None, None),
            ("value", "varchar", 20, None, None, None),
        ),
        (
            "datetime2",
            ("value", "datetime2", None, None, None, 7),
            ("value", "datetime2", None, None, None, 3),
        ),
    ],
)
def test_append_refuses_different_type_details_before_insert_and_cleans_transit(
    kind, target_detail, transit_detail
):
    columns = [("value", kind, "YES")]
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        columns_reply(TRANSIT, columns),
        columns_reply(TARGET, columns),
        type_details_reply(TRANSIT, [transit_detail]),
        type_details_reply(TARGET, [target_detail]),
        reply("ROLLBACK TRANSACTION"),
        restored_target(),
        reply(CLEANUP),
    )

    with pytest.raises(ValueError, match="type details"):
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            type_details_call(TRANSIT),
            type_details_call(TARGET),
            execute("ROLLBACK TRANSACTION"),
            restored_target_call(),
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
def test_append_name_and_data_type_refusals_clean_transit(
    target_columns, transit_columns, message
):
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        columns_reply(TRANSIT, transit_columns),
        columns_reply(TARGET, target_columns),
        reply("ROLLBACK TRANSACTION"),
        restored_target(),
        reply(CLEANUP),
    )

    with pytest.raises(ValueError, match=message):
        connector(connection).write_table("Result", SELECT, "append")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            execute("ROLLBACK TRANSACTION"),
            restored_target_call(),
            execute(CLEANUP),
        ]
    )


def test_ctas_failure_cleans_transit_and_preserves_original_exception():
    original = RuntimeError("ctas failed")
    connection = Connection(
        *preflight(), mutation_precheck(), reply(CTAS, error=original), reply(CLEANUP)
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(CLEANUP),
        ]
    )


@pytest.mark.parametrize("failed_statement", ["drop", "rename"])
def test_overwrite_failure_cleans_only_after_rollback_restores_target(failed_statement):
    original = RuntimeError(f"{failed_statement} failed")
    drop_error = original if failed_statement == "drop" else None
    rename_error = original if failed_statement == "rename" else None
    replies = [
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}", error=drop_error),
    ]
    expected = [
        *preflight_calls(),
        mutation_precheck_call(),
        execute("BEGIN TRANSACTION"),
        execute(CTAS),
        execute(f"DROP TABLE {TARGET_LOCAL}"),
    ]
    if failed_statement == "rename":
        replies.append(reply(RENAME, error=rename_error))
        expected.append(execute(RENAME))
    replies.extend([reply("ROLLBACK TRANSACTION"), restored_target(), reply(CLEANUP)])
    expected.extend(
        [execute("ROLLBACK TRANSACTION"), restored_target_call(), execute(CLEANUP)]
    )
    connection = Connection(*replies)

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done(expected)


def test_failed_commit_and_rollback_notes_uncertain_outcome_and_transit_to_verify():
    original = RuntimeError("commit reply lost")
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME),
        reply("COMMIT TRANSACTION", error=original),
        reply("ROLLBACK TRANSACTION", error=RuntimeError("rollback failed")),
        reply(TRANCOUNT, rows=[(0,)]),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    notes = getattr(original, "__notes__", [])
    assert any(
        "COMMIT TRANSACTION was attempted and may have completed" in note
        and "uncertain" in note
        for note in notes
    )
    assert any(
        "Verify transit table" in note
        and TRANSIT in note
        and "Warehouse.Sales.Result" in note
        for note in notes
    )
    assert all("Preserved" not in note for note in notes)
    assert all("remain in a transaction" not in note for note in notes)
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("COMMIT TRANSACTION"),
            execute("ROLLBACK TRANSACTION"),
            execute(TRANCOUNT),
        ]
    )


def test_keyboard_interrupt_during_rollback_is_reraised_after_origin_is_noted():
    original = RuntimeError("rename failed")
    interruption = KeyboardInterrupt("stop rollback")
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME, error=original),
        reply("ROLLBACK TRANSACTION", error=interruption),
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is interruption
    notes = getattr(original, "__notes__", [])
    assert any("ROLLBACK TRANSACTION failed" in note for note in notes)
    assert any("Verify transit table" in note and TRANSIT in note for note in notes)
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("ROLLBACK TRANSACTION"),
        ]
    )


def test_successful_rollback_without_restored_target_notes_objects_to_verify():
    original = RuntimeError("rename failed")
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        reply(f"DROP TABLE {TARGET_LOCAL}"),
        reply(RENAME, error=original),
        reply("ROLLBACK TRANSACTION"),
        table_type_reply(TARGET),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    assert any(
        TRANSIT in note and "Warehouse.Sales.Result" in note
        for note in getattr(original, "__notes__", [])
    )
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            execute(f"DROP TABLE {TARGET_LOCAL}"),
            execute(RENAME),
            execute("ROLLBACK TRANSACTION"),
            restored_target_call(),
        ]
    )


def test_insert_failure_rolls_back_checks_target_and_cleans_transit():
    original = RuntimeError("insert failed")
    columns = [("id", "bigint", "NO"), ("label", "varchar", "YES")]
    details = [
        ("id", "bigint", None, 19, 0, None),
        ("label", "varchar", 100, None, None, None),
    ]
    insert = (
        f"INSERT INTO {TARGET_LOCAL} ([id], [label]) "
        f"SELECT [id], [label] FROM {TRANSIT_LOCAL}"
    )
    connection = Connection(
        *preflight("BASE TABLE"),
        mutation_precheck(),
        reply("BEGIN TRANSACTION"),
        reply(CTAS),
        columns_reply(TRANSIT, columns),
        columns_reply(TARGET, columns),
        type_details_reply(TRANSIT, details),
        type_details_reply(TARGET, details),
        reply(insert, error=original),
        reply("ROLLBACK TRANSACTION"),
        restored_target(),
        reply(CLEANUP),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "append")

    assert raised.value is original
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute("BEGIN TRANSACTION"),
            execute(CTAS),
            columns_call(TRANSIT),
            columns_call(TARGET),
            type_details_call(TRANSIT),
            type_details_call(TARGET),
            execute(insert),
            execute("ROLLBACK TRANSACTION"),
            restored_target_call(),
            execute(CLEANUP),
        ]
    )


def test_success_path_cleanup_failure_warns_with_orphan_transit_name():
    cleanup_error = RuntimeError("cleanup failed")
    connection = Connection(
        *preflight(),
        mutation_precheck(),
        reply(CTAS),
        reply(RENAME),
        reply(CLEANUP, error=cleanup_error),
    )

    with pytest.warns(RuntimeWarning, match=TRANSIT):
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(RENAME),
            execute(CLEANUP),
        ]
    )


def test_success_cleanup_warning_filter_error_does_not_fail_publication():
    connection = Connection(
        *preflight(),
        mutation_precheck(),
        reply(CTAS),
        reply(RENAME),
        reply(CLEANUP, error=RuntimeError("cleanup failed")),
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        connector(connection).write_table("Result", SELECT, "overwrite")

    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(RENAME),
            execute(CLEANUP),
        ]
    )


def test_success_cleanup_warning_does_not_swallow_keyboard_interrupt(monkeypatch):
    interruption = KeyboardInterrupt("stop warning")

    def interrupt_warning(*args, **kwargs):
        raise interruption

    monkeypatch.setattr(connector_module.warnings, "warn", interrupt_warning)
    connection = Connection(
        *preflight(),
        mutation_precheck(),
        reply(CTAS),
        reply(RENAME),
        reply(CLEANUP, error=RuntimeError("cleanup failed")),
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is interruption
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(RENAME),
            execute(CLEANUP),
        ]
    )


def test_failed_publication_cleanup_failure_notes_orphan_transit():
    original = RuntimeError("ctas failed")
    connection = Connection(
        *preflight(),
        mutation_precheck(),
        reply(CTAS, error=original),
        reply(CLEANUP, error=RuntimeError("cleanup failed")),
    )

    with pytest.raises(RuntimeError) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    assert any(
        "orphan transit table" in note and TRANSIT in note
        for note in getattr(original, "__notes__", [])
    )
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(CLEANUP),
        ]
    )


def test_keyboard_interrupt_is_not_swallowed_and_transit_cleanup_is_attempted():
    original = KeyboardInterrupt("stop")
    connection = Connection(
        *preflight(), mutation_precheck(), reply(CTAS, error=original), reply(CLEANUP)
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        connector(connection).write_table("Result", SELECT, "overwrite")

    assert raised.value is original
    connection.assert_done(
        [
            *preflight_calls(),
            mutation_precheck_call(),
            execute(CTAS),
            execute(CLEANUP),
        ]
    )


def test_sp_rename_literal_escaping_doubles_single_quotes():
    assert connector_module._escape_string_literal("a'b''c") == "a''b''''c"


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
