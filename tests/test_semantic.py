import subprocess
import sys
from contextlib import closing

import pytest
import yaml
from skifer.observability.certification_store import SqliteCertificationStore
from skifer.semantic.access_policy import SemanticAccessDenied
from skifer.semantic.evidence import EvidencePolicy, hash_sql
from skifer.semantic.resolver import SemanticQuery
from skifer.semantic.semantic import SemanticEngine

from skifer_fabric import FabricWarehouseConnector, semantic_engine
from tests.fakes import Connection
from tests.test_connector import execute, reply


@pytest.fixture
def models_dir(tmp_path):
    model = {
        "key": "orders",
        "name": "orders",
        "table": "Sales.Orders",
        "dimensions": [{"name": "Country", "sql": "country", "type": "string"}],
        "metrics": [{"name": "Revenue", "sql": "amount", "type": "sum"}],
    }
    (tmp_path / "orders.yaml").write_text(yaml.safe_dump({"models": [model]}))
    (tmp_path / "semantic_catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "models": [
                    {
                        "key": "orders",
                        "file": "orders.yaml",
                        "dimensions": ["Country"],
                        "metrics": ["Revenue"],
                    }
                ]
            }
        )
    )
    return str(tmp_path)


@pytest.mark.parametrize("catalog,prefix", [(None, "[Sales]"), ("Warehouse", "[Warehouse].[Sales]")])
def test_semantic_end_to_end_uses_fabric_dialect_and_native_cursor(models_dir, catalog, prefix):
    sql = (
        'SELECT [country] AS [Country], SUM([amount]) AS [Revenue] FROM '
        + prefix
        + ".[Orders] GROUP BY [country]"
    )
    connection = Connection(reply(sql, rows=[("FR", 30)]))
    connector = FabricWarehouseConnector(connection, database="Warehouse", schema="Sales")
    engine = semantic_engine(models_dir, connector, catalog=catalog)

    assert engine._cache == {}
    result = engine.query_with_evidence(
        SemanticQuery("orders", metrics=["Revenue"], group_by=["Country"]),
        evidence_policy=EvidencePolicy(include_sql=True),
    )
    assert result.dataframe is connection.cursors[0]
    assert result.dataframe.fetchall() == [("FR", 30)]
    assert result.evidence.sql_dialect == "fabric"
    assert result.evidence.statement_id is None
    assert result.evidence.to_dict(include_sql=True)["sql_text"] == sql
    assert result.evidence.sql_hash == hash_sql(sql)
    result.dataframe.close()
    connection.assert_done([execute(sql)])


def test_semantic_engine_passes_fabric_and_all_options_to_core(monkeypatch, models_dir):
    connector = object()
    certification_store = object()
    expected = object()
    calls = []

    monkeypatch.setattr(
        SemanticEngine,
        "from_backend",
        lambda backend, **kwargs: calls.append((backend, kwargs)) or expected,
    )

    assert semantic_engine(
        models_dir,
        connector,
        catalog="Warehouse",
        environment="PROD",
        config={"feature": True},
        certification_store=certification_store,
    ) is expected
    assert calls == [
        (
            connector,
            {
                "models_dir": models_dir,
                "dialect": "fabric",
                "catalog": "Warehouse",
                "environment": "PROD",
                "config": {"feature": True},
                "certification_store": certification_store,
            },
        )
    ]


def test_semantic_certification_denies_before_execution(models_dir, tmp_path):
    connection = Connection()
    connector = FabricWarehouseConnector(connection, database="Warehouse", schema="Sales")
    with closing(SqliteCertificationStore(str(tmp_path / "certification.db"))) as store:
        engine = semantic_engine(
            models_dir,
            connector,
            catalog="Warehouse",
            environment="PROD",
            certification_store=store,
            config={"environments": {"prod": {"semantic_certification_policy": "enforce"}}},
        )
        with pytest.raises(SemanticAccessDenied) as denied:
            engine.query_with_evidence(SemanticQuery("orders", metrics=["Revenue"]))
        assert denied.value.reasons == ("MISSING",)
        assert denied.value.datasets == ("Sales.Orders",)
    connection.assert_done([])


def test_missing_semantic_extra_names_install_command():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import builtins
from skifer_fabric.semantic import semantic_engine

original_import = builtins.__import__

def without_semantic(name, *args, **kwargs):
    if name == "skifer.semantic.semantic":
        raise ModuleNotFoundError(name=name)
    return original_import(name, *args, **kwargs)

builtins.__import__ = without_semantic
try:
    semantic_engine(".", object())
except ModuleNotFoundError as exc:
    assert "pip install 'skifer-fabric[semantic]'" in str(exc)
else:
    raise AssertionError("semantic_engine accepted a missing semantic extra")
""",
        ],
        check=True,
    )
