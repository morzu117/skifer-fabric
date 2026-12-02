"""Update the README table from the core matrix for the Fabric target."""

from pathlib import Path

from skifer.core.capability_matrix import MATRIX

START = "<!-- capability-matrix:start -->"
END = "<!-- capability-matrix:end -->"


def table() -> str:
    rows = ["| Clé | Statut | Motif |", "| --- | --- | --- |"]
    for key, status in sorted(MATRIX["fabric"].items()):
        rows.append(f"| `{key}` | {status.kind.title()} | {status.reason} |")
    return "\n".join(rows)


def main() -> None:
    path = Path(__file__).resolve().parents[1] / "README.md"
    before, rest = path.read_text(encoding="utf-8").split(START)
    _, after = rest.split(END)
    path.write_text(
        before + START + "\n" + table() + "\n" + END + after,
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
