"""The public package and connector import without either optional DB-API driver."""

import subprocess
import sys


def test_import_and_lazy_connector_require_neither_optional_driver():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys

from packaging.version import Version

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

sys.modules["mssql_python"] = None
sys.modules["pyodbc"] = None

import skifer_fabric

assert "skifer_fabric.connector" not in sys.modules
assert "skifer_fabric.semantic" not in sys.modules
from skifer_fabric import FabricWarehouseConnector, semantic_engine

with Path("pyproject.toml").open("rb") as stream:
    declared_version = tomllib.load(stream)["project"]["version"]

package_version = Version(skifer_fabric.__version__)
assert isinstance(package_version, Version)
assert package_version == Version(declared_version)
assert sys.modules["mssql_python"] is None
assert sys.modules["pyodbc"] is None
assert not any(
    name.startswith("mssql_python.")
    for name in sys.modules
)
assert not any(name.startswith("pyodbc.") for name in sys.modules)
assert FabricWarehouseConnector.__name__ == "FabricWarehouseConnector"
assert semantic_engine.__name__ == "semantic_engine"
assert "skifer.semantic.semantic" not in sys.modules
assert "FabricWarehouseConnector" in dir(skifer_fabric)
assert skifer_fabric.__all__ == ["FabricWarehouseConnector", "__version__", "semantic_engine"]
try:
    skifer_fabric.unknown
except AttributeError:
    pass
else:
    raise AssertionError("Unknown export accepted")
""",
        ],
        check=True,
    )
