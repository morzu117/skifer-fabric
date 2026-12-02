"""The public package imports without either optional DB-API driver."""

import subprocess
import sys


def test_import_requires_neither_optional_driver_and_exposes_declared_version():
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
assert skifer_fabric.__all__ == ["__version__"]
""",
        ],
        check=True,
    )
