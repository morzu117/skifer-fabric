"""Freeze Fabric syntax from a clean Skifer checkout.

Usage: python scripts/freeze_sql.py --skifer-repo /path/to/skifer

The 24 cases are imported from that checkout's
``tests/parity/test_three_way_parity.py``.  The resulting fixture proves only
compiler stability and parseability, never Warehouse execution parity.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _checkout_sha(skifer_repo: Path) -> str:
    status = subprocess.check_output(
        ["git", "-C", str(skifer_repo), "status", "--porcelain"], text=True
    )
    if status:
        raise RuntimeError("--skifer-repo must be a clean checkout")
    return subprocess.check_output(
        ["git", "-C", str(skifer_repo), "rev-parse", "HEAD"], text=True
    ).strip()


def freeze(skifer_repo: Path) -> dict:
    core = skifer_repo.resolve()
    sha = _checkout_sha(core)
    sys.path[:0] = [str(core), str(core / "src")]

    import sqlglot
    from skifer.core import sql_compiler
    from skifer.core.ir import parse_to_ir
    from skifer.core.schema_loader import parse_schema
    from skifer.core.sql_compiler import SqlCompilationError, compile_select
    from sqlglot import exp
    from tests.parity.test_three_way_parity import CASES

    if not Path(sql_compiler.__file__).resolve().is_relative_to(core):
        raise RuntimeError("The imported Skifer core does not come from --skifer-repo")

    cases = []
    for case in CASES:
        frozen = {"id": case.id, "yaml": case.yaml}
        try:
            rendered = compile_select(parse_to_ir(parse_schema(case.yaml)), dialect="fabric")
        except SqlCompilationError as error:
            frozen["refused"] = str(error)
        else:
            statements = sqlglot.parse(rendered, read="fabric")
            if len(statements) != 1:
                raise AssertionError(f"{case.id}: Fabric rendering is not one statement")
            identifiers = list(statements[0].find_all(exp.Identifier))
            if not identifiers or not all(item.args.get("quoted") for item in identifiers):
                raise AssertionError(f"{case.id}: expected bracket-quoted identifiers")
            frozen["sql"] = rendered
        cases.append(frozen)
    return {
        "skifer_commit": sha,
        "sqlglot_version": sqlglot.__version__,
        "cases": cases,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skifer-repo", required=True, type=Path)
    args = parser.parse_args()
    frozen = freeze(args.skifer_repo)
    path = ROOT / "tests/fixtures/fabric_sql.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(frozen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    compiled = sum("sql" in case for case in frozen["cases"])
    refused = sum("refused" in case for case in frozen["cases"])
    print(f"{compiled} compiled, {refused} refused")


if __name__ == "__main__":
    main()
