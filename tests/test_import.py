"""The public package imports without either optional DB-API driver."""

import subprocess
import sys


def test_import_loads_neither_optional_driver_and_exposes_installed_version():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from importlib.metadata import version
import sys

import skifer_fabric

assert skifer_fabric.__version__ == version("skifer-fabric")
assert not any(
    name == "mssql_python" or name.startswith("mssql_python.")
    for name in sys.modules
)
assert not any(name == "pyodbc" or name.startswith("pyodbc.") for name in sys.modules)
assert skifer_fabric.__all__ == ["__version__"]
""",
        ],
        check=True,
    )
