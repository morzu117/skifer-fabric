"""Production PyPI release guard tests."""

import pytest

from scripts.check_release import PASSED_MARKER, PLAN_TODO, check_release


@pytest.mark.parametrize("version", ["0.1.0.dev0", "0.1.0rc1", "0.2.0"])
def test_every_version_requires_the_real_run_marker(version):
    refusal = check_release(
        version,
        f"refs/tags/v{version}",
        "# Package\n",
        "[project]\n",
    )

    assert refusal is not None
    assert PASSED_MARKER in refusal
    assert check_release(
        version,
        f"refs/tags/v{version}",
        PASSED_MARKER,
        "[project]\n",
    ) is None


def test_branch_ref_is_refused():
    refusal = check_release("0.2.0", "refs/heads/main", PASSED_MARKER, "[project]\n")

    assert refusal is not None
    assert "is not a tag" in refusal


def test_tag_must_match_built_version():
    refusal = check_release("0.2.0", "refs/tags/v0.1.0", PASSED_MARKER, "[project]\n")

    assert refusal is not None
    assert "does not match built version 0.2.0" in refusal


def test_plan_todo_is_refused():
    refusal = check_release(
        "0.2.0",
        "refs/tags/v0.2.0",
        PASSED_MARKER,
        f"# {PLAN_TODO}\n[project]\n",
    )

    assert refusal is not None
    assert PLAN_TODO in refusal


@pytest.mark.parametrize(
    ("readme_content", "allowed"),
    [
        ("# Package\n", False),
        ("<!-- FABRIC_REAL_RUN_STATUS=pending -->\n", False),
        (PASSED_MARKER, True),
    ],
)
def test_real_run_marker_must_be_present_and_passed(readme_content, allowed):
    refusal = check_release("0.2.0", "refs/tags/v0.2.0", readme_content, "[project]\n")

    assert (refusal is None) is allowed
    if not allowed:
        assert PASSED_MARKER in refusal
