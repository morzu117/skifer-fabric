"""Byte stability and parsed syntax only: no Fabric result is proved here."""

import hashlib
import json
from pathlib import Path

import pytest
import sqlglot
from skifer.core.capability_matrix import MATRIX
from skifer.core.ir import parse_to_ir
from skifer.core.schema_loader import parse_schema
from skifer.core.sql_compiler import SqlCompilationError, compile_select
from sqlglot import exp

from scripts.render_capabilities import END, START, table

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests/fixtures/fabric_sql.json").read_text())
REFERENCE_BYTES = (ROOT / "tests/fixtures/parity_reference.json").read_bytes()
REFERENCE = json.loads(REFERENCE_BYTES)
REFUSAL_PROOFS = {
    "split_literal": ("matrix", ("op:split",)),
    "date_formats": ("matrix", ("op:to_date",)),
    "functional_dependency_first_last": ("matrix", ("agg:first", "agg:last")),
    "aggregates_having": ("guard:having_select_alias", ()),
}


def test_provenance_coverage_and_no_supported_capability():
    assert len(GOLDEN["skifer_commit"]) == 40
    assert GOLDEN["sqlglot_version"]
    assert len(GOLDEN["cases"]) == 24
    assert sum("sql" in case for case in GOLDEN["cases"]) == 20
    assert {case["id"] for case in GOLDEN["cases"] if "refused" in case} == {
        "split_literal",
        "date_formats",
        "functional_dependency_first_last",
        "aggregates_having",
    }
    assert all(status.kind in {"conditional", "refused"} for status in MATRIX["fabric"].values())


def test_spark_reference_identity_and_integrity_guard_are_unchanged():
    assert REFERENCE["skifer_commit"] == "05a7ffc967c0b32c6327098222ab0f1233b15b6b"
    assert len(REFERENCE["cases"]) == 23
    assert hashlib.sha256(REFERENCE_BYTES).hexdigest() == (
        "72e5a80ded41ff4cc1ce8387e19fa6c9737da20b941624c021e3514e73e6fcdd"
    )


def test_every_frozen_refusal_maps_to_refused_matrix_keys_or_a_named_guard():
    refused = {case["id"]: case["refused"] for case in GOLDEN["cases"] if "refused" in case}
    assert set(refused) == set(REFUSAL_PROOFS)
    for case_id, (construction, keys) in REFUSAL_PROOFS.items():
        if construction == "matrix":
            assert keys
            assert all(MATRIX["fabric"][key].kind == "refused" for key in keys)
            assert all(repr(key) in refused[case_id] for key in keys)
        else:
            assert construction == "guard:having_select_alias"
            assert "HAVING cannot reference a SELECT alias" in refused[case_id]


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=lambda case: case["id"])
def test_frozen_fabric_sql_is_byte_stable_and_reparseable(case):
    parsed = parse_to_ir(parse_schema(case["yaml"]))
    if "refused" in case:
        with pytest.raises(SqlCompilationError) as error:
            compile_select(parsed, dialect="fabric")
        assert str(error.value) == case["refused"]
        return

    assert compile_select(parsed, dialect="fabric") == case["sql"]
    statements = sqlglot.parse(case["sql"], read="fabric")
    assert len(statements) == 1 and isinstance(statements[0], exp.Select)
    identifiers = list(statements[0].find_all(exp.Identifier))
    assert identifiers and all(identifier.args.get("quoted") for identifier in identifiers)
    assert all(f"[{identifier.name.replace(']', ']]')}]" in case["sql"] for identifier in identifiers)


def test_readme_capabilities_are_generated_from_core():
    generated = (ROOT / "README.md").read_text().split(START)[1].split(END)[0].strip()
    assert generated == table()
