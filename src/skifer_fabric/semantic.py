"""Thin construction of the core semantic runtime with Fabric rendering."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from skifer.semantic.semantic import SemanticEngine


def semantic_engine(
    models_dir,
    connector,
    *,
    catalog=None,
    environment="DEV",
    config=None,
    certification_store=None,
) -> "SemanticEngine":
    """Build the optional semantic runtime around the injected connector."""
    try:
        from skifer.semantic.semantic import SemanticEngine
    except ModuleNotFoundError as exc:
        if not (exc.name or "").startswith("skifer.semantic"):
            raise
        raise ModuleNotFoundError(
            "semantic_engine requires the semantic extra: "
            "pip install 'skifer-fabric[semantic]'",
            name=exc.name,
        ) from exc

    return SemanticEngine.from_backend(
        connector,
        models_dir=models_dir,
        dialect="fabric",
        catalog=catalog,
        environment=environment,
        config=config,
        certification_store=certification_store,
    )
