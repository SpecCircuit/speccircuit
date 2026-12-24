"""The tests that sit beside a review scope, found from file names alone.

A reviewer asked whether a changed behavior is tested has to know where its tests are.
The tests a pull request changes arrive with the diff. The test file next to a changed
source often did not change at all, and that unchanged file is the one that shows a
behavior went untested. Pairing here is by name only, so the listing says where to look
and nothing about what a test covers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath

_MAX_SOURCES = 40
_MAX_TESTS_PER_SOURCE = 4
_SCRIPT_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"})
# List.test.tsx, List.selection.test.tsx, api.spec.ts: the part before the first dot names
# the source the test belongs to.
_SCRIPT_TEST = re.compile(r"^[^.]+(?:\.[\w-]+)*\.(?:test|spec|cy|nodetest)\.[cm]?[jt]sx?$")
_TEST_DIRECTORIES = frozenset({"__tests__", "tests", "test"})


def _first_segment(name: str) -> str:
    return name.split(".", 1)[0]


def _shared_parts(first: str, second: str) -> int:
    shared = 0
    for left, right in zip(PurePosixPath(first).parts, PurePosixPath(second).parts, strict=False):
        if left != right:
            break
        shared += 1
    return shared


def paired_tests(
    scope: Sequence[str], repository_paths: Iterable[str]
) -> dict[str, tuple[str, ...]]:
    """For each scoped script or Python source, the test files named after it.

    A script pairs with tests in its own directory or in a ``__tests__``, ``tests``, or
    ``test`` directory next to it whose name starts with the source's name
    (``List.tsx`` with ``List.test.tsx`` and ``List.selection.test.tsx``). A Python module
    pairs with ``test_<module>.py`` and ``<module>_test.py`` anywhere in the repository,
    nearest directory first. A source with no such file maps to an empty tuple; other
    file types are left out.
    """

    script_tests: dict[tuple[str, str], list[str]] = {}
    python_tests: dict[str, list[str]] = {}
    for path in repository_paths:
        pure = PurePosixPath(path)
        name = pure.name
        if _SCRIPT_TEST.match(name):
            directory = pure.parent
            if directory.name in _TEST_DIRECTORIES:
                directory = directory.parent
            script_tests.setdefault((str(directory), _first_segment(name)), []).append(path)
        elif name.endswith(".py"):
            module = name[: -len(".py")]
            if module.startswith("test_"):
                python_tests.setdefault(module[len("test_") :], []).append(path)
            elif module.endswith("_test"):
                python_tests.setdefault(module[: -len("_test")], []).append(path)

    pairs: dict[str, tuple[str, ...]] = {}
    for source in scope:
        pure = PurePosixPath(source)
        suffix = pure.suffix.lower()
        if suffix == ".py":
            found = sorted(
                set(python_tests.get(pure.stem, ())),
                key=lambda test, source=source: (-_shared_parts(source, test), test),
            )
        elif suffix in _SCRIPT_SUFFIXES:
            found = sorted(
                set(script_tests.get((str(pure.parent), _first_segment(pure.name)), ()))
            )
        else:
            continue
        pairs[source] = tuple(found[:_MAX_TESTS_PER_SOURCE])
    return pairs


def paired_tests_prompt(pairs: Mapping[str, Sequence[str]], changed: Iterable[str]) -> str:
    """The prompt section that says where each scoped source's tests are, or ``""``."""

    if not pairs:
        return ""
    changed_paths = set(changed)
    lines = [
        "Tests beside your scope, paired with each source file by name. This says where to "
        "look, not what is covered: a listed test may never reach the changed line, and a "
        "source with none may be tested from another file. Tests marked changed are part "
        "of this pull request; open the others with get_file."
    ]
    listed = sorted(pairs)[:_MAX_SOURCES]
    for source in listed:
        tests = pairs[source]
        shown = (
            ", ".join(f"{test} (changed)" if test in changed_paths else test for test in tests)
            if tests
            else "no test file named after it"
        )
        lines.append(f"- {source}: {shown}")
    if len(pairs) > len(listed):
        lines.append(f"- ({len(pairs) - len(listed)} more source files not listed)")
    return "\n".join(lines)


__all__ = ["paired_tests", "paired_tests_prompt"]
