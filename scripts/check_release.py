"""Validate the repository state before a production PyPI release."""

from __future__ import annotations

import argparse
from email.parser import Parser
from pathlib import Path
from zipfile import ZipFile

from packaging.version import InvalidVersion, Version

PASSED_MARKER = "<!-- FABRIC_REAL_RUN_STATUS=passed -->"
PLAN_TODO = "TODO(plan48-48.4)"


def check_release(
    version: str,
    ref: str,
    readme_content: str,
    pyproject_content: str,
) -> str | None:
    """Return a refusal reason, or ``None`` when the production release is allowed."""
    refusals = []

    try:
        Version(version)
    except InvalidVersion:
        refusals.append(f"built version {version!r} is invalid")
    else:
        expected_ref = f"refs/tags/v{version}"
        if not ref.startswith("refs/tags/"):
            refusals.append(f"ref {ref!r} is not a tag (expected {expected_ref!r})")
        elif ref != expected_ref:
            refusals.append(
                f"tag {ref.removeprefix('refs/tags/')!r} does not match built version "
                f"{version} (expected {expected_ref!r})"
            )

    if PASSED_MARKER not in readme_content:
        refusals.append(f"README.md does not contain {PASSED_MARKER}")

    if PLAN_TODO in pyproject_content:
        refusals.append(f"pyproject.toml still contains {PLAN_TODO}")

    return "; ".join(refusals) or None


def _built_wheel_version(dist_dir: Path) -> str:
    wheels = list(dist_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"expected exactly one wheel in {dist_dir}, found {len(wheels)}")

    with ZipFile(wheels[0]) as archive:
        metadata_paths = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_paths) != 1:
            raise ValueError(
                f"expected exactly one METADATA file in {wheels[0]}, found {len(metadata_paths)}"
            )
        metadata = Parser().parsestr(archive.read(metadata_paths[0]).decode())

    version = metadata.get("Version")
    if version is None:
        raise ValueError(f"Version is missing from {metadata_paths[0]} in {wheels[0]}")
    return version


def main() -> None:
    """Run the production release check against a built wheel and repository files."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--ref", required=True)
    args = parser.parse_args()

    version = _built_wheel_version(args.dist_dir)
    refusal = check_release(
        version,
        args.ref,
        Path("README.md").read_text(),
        Path("pyproject.toml").read_text(),
    )
    if refusal is not None:
        raise SystemExit(f"refusing skifer-fabric {version}: {refusal}")


if __name__ == "__main__":
    main()
