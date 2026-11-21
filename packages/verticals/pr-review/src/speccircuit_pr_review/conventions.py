"""Repository review conventions read from the target side's rule and guidance files.

A repository states its coding rules in ``.claude/rules/**/*.md``. A rule may scope
itself with a ``paths:`` frontmatter list of gitignore-style globs; a rule without one
applies to every change. Agent guidance files (``CLAUDE.md``, ``.claude/CLAUDE.md``,
``AGENTS.md``) apply to the directory they sit in, so one at the root or in a directory
above a changed path is kept. Only what applies to a changed path reaches the reviewer,
so an unrelated rule never spends prompt budget or invites an off-topic finding.

The files are read at the base revision, which is on the target branch: a pull request
cannot add, relax, or delete the rules its own review holds it to. A rule the pull
request introduces applies from the next pull request on.

Selection is a pure function of the file list, the file text, and the changed paths --
no model judgement -- so the conventions a review saw are reproducible.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from speccircuit_core.graph import normalize_source_path
from speccircuit_core.models import OperationContext, PRDiff, PRMetadata
from speccircuit_core.ports import VcsProvider

RULES_DIRECTORY = ".claude/rules"
# Per directory, in the order a directory's guidance is listed.
GUIDANCE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_PATHS_KEY = re.compile(r"^paths[ \t]*:[ \t]*(.*)$")
_LIST_ITEM = re.compile(r"^[ \t]+-[ \t]*(.*)$")
_BRACES = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True, slots=True)
class ConventionRule:
    """One rule file: its scope globs (``None`` means unscoped) and markdown body."""

    path: str
    globs: tuple[str, ...] | None
    body: str


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def parse_convention_rule(path: str, text: str) -> ConventionRule:
    """Split a rule file into its ``paths:`` globs and the body after the frontmatter."""

    match = _FRONTMATTER.match(text)
    if match is None:
        return ConventionRule(path=path, globs=None, body=text.strip())
    globs: list[str] = []
    scoped = False
    in_paths = False
    for line in match.group(1).splitlines():
        key = _PATHS_KEY.match(line)
        if key is not None:
            inline = key.group(1).strip()
            scoped = True
            if inline.startswith("[") and inline.endswith("]"):
                globs.extend(_unquote(item) for item in inline[1:-1].split(","))
                in_paths = False
            elif inline:
                globs.append(_unquote(inline))
                in_paths = False
            else:
                in_paths = True
            continue
        item = _LIST_ITEM.match(line) if in_paths else None
        if item is not None:
            globs.append(_unquote(item.group(1)))
        elif line.strip():
            in_paths = False
    return ConventionRule(
        path=path,
        globs=tuple(glob for glob in globs if glob) if scoped else None,
        body=text[match.end() :].strip(),
    )


def _expand_braces(pattern: str) -> list[str]:
    match = _BRACES.search(pattern)
    if match is None:
        return [pattern]
    head, tail = pattern[: match.start()], pattern[match.end() :]
    return [
        expanded
        for option in match.group(1).split(",")
        for expanded in _expand_braces(f"{head}{option}{tail}")
    ]


def _glob_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    pattern = pattern.strip("/")
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    # gitignore semantics: a pattern with no inner slash matches at any depth.
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"{prefix}{''.join(parts)}(?:/.*)?")


def glob_matches(pattern: str, path: str) -> bool:
    """Match a repository path against one gitignore-style glob, braces included."""

    return any(_glob_regex(option).fullmatch(path) for option in _expand_braces(pattern))


def rule_applies(rule: ConventionRule, changed_paths: Iterable[str]) -> bool:
    if rule.globs is None:
        return True
    return any(glob_matches(glob, path) for path in changed_paths for glob in rule.globs)


def convention_rule_paths(repository_paths: Iterable[str]) -> tuple[str, ...]:
    """Return the repository's rule files, sorted for a stable prompt."""

    prefix = f"{RULES_DIRECTORY}/"
    return tuple(
        sorted(
            path
            for path in {normalize_source_path(raw) for raw in repository_paths}
            if path.startswith(prefix) and PurePosixPath(path).suffix.lower() == ".md"
        )
    )


def guidance_paths(
    repository_paths: Iterable[str], changed_paths: Iterable[str]
) -> tuple[str, ...]:
    """Guidance files in the root or a directory above a changed path, root first."""

    present = {normalize_source_path(raw) for raw in repository_paths}
    directories: set[str] = {""}
    for path in changed_paths:
        parts = PurePosixPath(path).parts[:-1]
        directories.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    ordered = sorted(directories, key=lambda name: (name.count("/") + bool(name), name))
    return tuple(
        candidate
        for directory in ordered
        for name in GUIDANCE_FILES
        if (candidate := f"{directory}/{name}" if directory else name) in present
    )


def changed_head_paths(diff: PRDiff) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                normalize_source_path(changed.path)
                for changed in diff.files
                if changed.status != "deleted"
            }
        )
    )


def _collect(
    diff: PRDiff,
    repository_paths: Iterable[str],
    read_file: Callable[[str], str],
    max_chars: int,
) -> dict[str, str]:
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    changed = changed_head_paths(diff)
    if not changed:
        return {}
    paths = tuple(repository_paths)
    selected: dict[str, str] = {}
    seen: set[str] = set()
    used = 0
    for path in (*guidance_paths(paths, changed), *convention_rule_paths(paths)):
        try:
            text = read_file(path)
        except Exception:
            continue
        rule = parse_convention_rule(path, text)
        # AGENTS.md is often a copy of, or a link to, CLAUDE.md: keep one.
        if not rule.body or rule.body in seen or not rule_applies(rule, changed):
            continue
        if used + len(rule.body) > max_chars:
            continue
        selected[path] = rule.body
        seen.add(rule.body)
        used += len(rule.body)
    return selected


def collect_conventions(
    metadata: PRMetadata,
    diff: PRDiff,
    repository_paths: Iterable[str],
    vcs: VcsProvider,
    context: OperationContext,
    *,
    revision: str,
    max_chars: int,
) -> dict[str, str]:
    """Read ``revision``'s rule and guidance files and keep those that apply."""

    return _collect(
        diff,
        repository_paths,
        lambda path: vcs.get_file(metadata, path, context, revision=revision).content,
        max_chars,
    )


def format_conventions(conventions: Mapping[str, str]) -> tuple[str, ...]:
    """Render each applicable rule as a block labelled with its source path."""

    return tuple(f"From `{path}`:\n\n{body.strip()}" for path, body in sorted(conventions.items()))
