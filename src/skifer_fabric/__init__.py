"""Microsoft Fabric execution connector for Skifer, loaded on demand."""

from importlib import import_module
from importlib.metadata import version

__version__ = version("skifer-fabric")
__all__ = ["FabricWarehouseConnector", "__version__", "semantic_engine"]

_EXPORTS = {
    "FabricWarehouseConnector": (".connector", "FabricWarehouseConnector"),
    "semantic_engine": (".semantic", "semantic_engine"),
}


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module, attribute = _EXPORTS[name]
    value = getattr(import_module(module, __name__), attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
