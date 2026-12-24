"""Specialist review lenses: defect checklists attached when a scope needs them.

A general correctness pass misses whole defect classes it has no checklist for: async
state in React, how a UI is actually operated, how text reads in other locales, what an
untrusted or sandboxed actor can reach, which users a permission check lets through and
by which doors, what a code transform does to the code it rewrites, which inputs make a
regular expression backtrack or misfire, what unchanged code does with the rows a new
request parameter brings back, whether a test proves what its name claims, which changed
behaviors no test would notice breaking, whether new code duplicates, over-builds, or can
drift from what it depends on, and the repository's own written rules.
Each lens is a checklist in ``skills/lenses/<name>.yaml``. Selection is a pure function
of the scoped files' paths and changed lines, so the lenses a review used are
reproducible from its inputs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import PurePosixPath

from speccircuit_core.graph import parse_unified_diff

from .conventions import glob_matches
from .profiles import BUILTIN_LENSES, CustomLens, ReviewProfile

_SCRIPT_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".ts", ".tsx"})
_PROCESS_SUFFIXES = _SCRIPT_SUFFIXES | frozenset({".cjs", ".py", ".sh", ".bash"})
_UI_SUFFIXES = frozenset({".jsx", ".tsx"})
_STYLE_SUFFIXES = frozenset({".css", ".less", ".scss"})
_ASYNC_SIGNAL = re.compile(
    r"\buse(?:State|Effect|LayoutEffect|Memo|Callback|Reducer|Query|SWR)\b"
    r"|\bPromise\b|\basync\b|\bawait\b|\.then\(|\bfetch\(|\bsetTimeout\(|\bsetInterval\("
    r"|\baddEventListener\(|\bAbortController\b|\bsubscribe\("
    r"|\bQueryObserver\b|\buseQueryClient\b|\b(?:queryClient|qc)\.\w+\("
)
_UI_SIGNAL = re.compile(
    r"\bon(?:Pointer|Mouse|Key|Click|Focus|Blur)\w*|addEventListener\(\s*['\"]"
    r"(?:pointer|mouse|key|click|focus)|\brole=|\baria-|\btabIndex\b|\bfocus\(|"
    r"<(?:button|input|select|textarea)\b|\bpreventDefault\(|\buse(?:Radio|ListBox|Menu|"
    r"Button|Overlay|Focus|Interact)\w*\b"
)
# Code that decides what an element is called: its title or alt text.
_LABEL_SIGNAL = re.compile(r"\btitle\s*[=:]|\balt\s*=|\bget\w*(?:Title|Label)\s*\(")
# Code that translates or formats text for a locale.
_I18N_SIGNAL = re.compile(
    r"\bintl(?:\.\w+)?\s*\(|\bIntl\.\w+|\.toLocale(?:Date|Time)?String\(|\blocaleCompare\("
    r"|\bformatMessage\(|<FormattedMessage\b|\buseTranslation\(|\bi18n\.t\("
    r"|\bt\(\s*['\"`][\w.-]+['\"`]|\b(?:n?gettext|pgettext)\(|\b_\(\s*['\"]"
)
# A capitalized literal handed to an option a user reads, translated or not.
_UI_TEXT_LITERAL = re.compile(
    r"\b(?:label\w*|\w+Label|title|header(?:Name)?|displayName|placeholder|tooltip\w*"
    r"|message|description|aria-label|alt)['\"]?\s*[:=]\s*\{?\s*['\"`][A-Z][^'\"`]*['\"`]"
)
# Catalog files: a locale directory, a locale-suffixed module, or a translation format.
_I18N_PATH = re.compile(
    r"(?:^|/)(?:locales?|i18n|l10n|lang|translations?)/"
    r"|\.(?:en|de|fr|ja|ru|es|it|pt|ko|nl|pl|zh)(?:[-_][A-Za-z0-9]+)?\.(?:[cm]?[jt]s|json)$"
    r"|\.(?:po|pot|ftl|xliff|xlf|arb)$"
)
# Code that builds or applies a regular expression: a constructor, a Python re call, a
# string method given a literal, or a literal after an operator (never a division).
_REGEX_SIGNAL = re.compile(
    r"\bRegExp\(|\bre\.(?:compile|match|search|fullmatch|sub|subn|findall|finditer|split)\("
    r"|\.(?:match|matchAll|replace|replaceAll|search|split|test|exec)\(\s*/(?![/*])"
    r"|(?:^|[=(:,!&|?;{}\[]|\breturn)\s*/(?![/*\s])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/"
    r"[dgimsuyv]*\s*(?:[;,)\].]|$)",
    re.MULTILINE,
)
# Programs that rewrite other source: parse it, edit it, and write it back.
_TRANSFORM_SIGNAL = re.compile(
    r"\bcreateSourceFile\(|\bts\.factory\b|\bjscodeshift\b|\brecast\b|@babel/(?:parser|traverse)"
    r"|\bapplyEdits\(|\bprettier\.format\(|\blibcst\b|\bast\.unparse\("
    r"|\bwriteFileSync\([^)]*\.replace\("
)
_TRANSFORM_PATH = re.compile(r"(?i)codemod|migrat|rewrite|rename|transform")
# Test files and the helpers beside them, which a test's stubs often live in.
_TEST_PATH = re.compile(
    r"(?:^|/)(?:__tests__|tests?)/|\.(?:test|spec)\.[cm]?[jt]sx?$"
    r"|(?:^|/)test_[^/]*\.py$|_test\.py$|(?:^|/)conftest\.py$"
)
_BOUNDARY_SIGNAL = re.compile(
    r"\bchild_process\b|\b(?:spawn|spawnSync|exec|execSync|execFile|execFileSync|fork)\("
    r"|\bsubprocess\.|\bos\.system\(|\bshell\s*[=:]\s*(?:true|True)\b|\beval\("
    r"|\bnew Function\(|\b(?:allowed|disallowed|denied)_?[Tt]ools\b"
    r"|\b(?:Bash|Edit|Write|Read|WebFetch)\([^)]*\)|--setting-sources\b"
    r"|--dangerously|\bpermission(?:s|Mode|_mode)?\b|\bsandbox\w*|\buntrusted\b"
)
_BOUNDARY_PATH = re.compile(r"(?i)permission|sandbox|polic(?:y|ies)|allowlist|capabilit")
# Product code that decides what a signed-in user may see or do: a privilege selector, a
# role comparison, a permission object or decorator. A bare `permissions` key or a JSX
# `role=` attribute is not one; agent and sandbox profiles (`permissionMode`,
# `bypassPermissions`, `tool_permissions`) belong to trust_boundary.
_ACCESS_SIGNAL = re.compile(
    r"\b(?:can|may)(?:Read|View|See|Write|Create|Add|Update|Edit|Delete|Remove|Manage|Access)"
    r"(?![a-z])"
    r"|\bhas\w*(?:Access|Permission|Privilege|Role)s?\b"
    r"|\bis(?:Admin|Owner|Superuser|Authori[sz]ed|Allowed)\b"
    r"|\w(?<!bypass)(?<![Ss]kip)(?:Permission(?!Mode)|Privilege)"
    r"|\b(?!(?:bypass|skip|tool|sandbox)_)\w+_(?:permission|privilege)s?\b"
    r"|\b(?:rbac|RBAC|Rbac)\w*|\w(?:Rbac|RBAC)"
    r"|\b(?:user|session|account|member|principal)\.roles?\b"
    r"|\broles?\.(?:includes|some|every|has)\(|\b(?:User)?Roles?\.[A-Z][A-Z_]+\b"
    r"|\brole\s*[!=]==?\s*['\"]"
    r"|\b(?:has_perm\w*|has_role|is_superuser|is_staff|permission_required|login_required"
    r"|permission_classes|require_(?:role|permission|scope)s?|check_permissions?)\b"
    r"|\b(?:un)?authori[sz]ed?\b|\bUnauthori[sz]ed\w*|\bauthori[sz]es\b|\b[Ff]orbidden\w*"
)
# An added line that decides something: a conditional, a boolean or nullish choice, a
# case, an error path, a negated flag handed to a prop. Declarations, imports, plain
# calls, and lines that are only a comment decide nothing.
_BEHAVIOR_SIGNAL = re.compile(
    r"^(?![ \t]*(?://|/?\*|#|import\b))(?:[ \t]*\?\s|[^\n]*?(?:"
    r"\b(?:if|elif|else|switch|case|catch|except|unless|while)\b"
    r"|&&|\|\||\?\?|\s\?\s[^\n]*\s:\s|=\{!))",
    re.MULTILINE,
)
# A top-level definition with a body on the following lines: a new helper or component,
# where reuse and necessity are worth asking about. One-line helpers are left out.
_DEFINITION_SIGNAL = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+[\w$]+\s*[(<]"
    r"|^(?:export\s+)?(?:const|let)\s+[\w$]+\s*(?::[^=]+)?=\s*(?:async\s+)?"
    r"(?:\([^)]*\)|[\w$]+)\s*(?::\s*[^=]+?)?=>\s*\{?\s*$"
    r"|^(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+[\w$]+"
    r"|^(?:async\s+)?def\s+\w+\s*\(|^class\s+\w+\s*[(:]",
    re.MULTILINE,
)
# Script code that writes to the DOM or a style directly, often only so another layer can
# see a fact it could express on its own.
_DOM_WRITE_SIGNAL = re.compile(
    r"\.(?:setAttribute|removeAttribute|toggleAttribute)\(|\.classList\.(?:add|remove|toggle)\("
    r"|\.style\.(?:[A-Za-z]+\s*=(?!=)|setProperty\()|\.closest\(|\bdocument\.(?:body|documentElement)\b"
)
# A hunk that builds a request, read with its context lines: the key a change adds often
# sits inside an unchanged `.query({` or `params={`, which can lie outside the hunk while
# the chain's argument-less `.get()` stays in view (`map.get(key)` always takes one).
_REQUEST_SIGNAL = re.compile(
    r"\.query\(|\bparams\b|\bsearchParams\b|\bURLSearchParams\b|\bquery_params\b"
    r"|\bfetch\(|\baxios\b|\bwretch\b|\bhttpx\.|\brequests\.(?:get|post|put|patch)\("
    r"|\.url\(|\.(?:post|put|patch)\(|\.(?:get|delete|head)\(\s*\)"
)
# An added line that is one key of an object literal, keyword argument, or dict entry.
_KEY_LINE = re.compile(r"^\+\s*['\"]?[A-Za-z_$][\w$-]*['\"]?\s*(?::|=(?![=>]))\s*\S")


@dataclass(frozen=True, slots=True)
class Lens:
    name: str
    text: str


def _lens_text(name: str) -> str:
    return (
        files("speccircuit_pr_review").joinpath("skills", "lenses", f"{name}.yaml").read_text(
            encoding="utf-8"
        )
    )


def is_test_path(path: str) -> bool:
    """Whether a path is a test file or a helper that sits under a test directory."""

    return _TEST_PATH.search(path) is not None


def _changed_text(diff_text: str, paths: Sequence[str], marker: str) -> dict[str, str]:
    wanted = set(paths)
    changed: dict[str, str] = {}
    for path, file_diff in parse_unified_diff(diff_text).items():
        if path not in wanted:
            continue
        changed[path] = "\n".join(
            line[1:]
            for hunk in file_diff.hunks
            for line in hunk.text.splitlines()[1:]
            if line.startswith(marker) and not line.startswith(marker * 3)
        )
    return changed


def _added_text(diff_text: str, paths: Sequence[str]) -> dict[str, str]:
    return _changed_text(diff_text, paths, "+")


def _custom_applies(
    lens: CustomLens, added: Mapping[str, str], removed: Mapping[str, str]
) -> bool:
    paths = [
        path for path in added if not lens.paths or any(glob_matches(g, path) for g in lens.paths)
    ]
    if not paths:
        return False
    if not lens.added and not lens.removed:
        return True
    return any(
        re.search(pattern, added[path], re.MULTILINE) for pattern in lens.added for path in paths
    ) or any(
        re.search(pattern, removed.get(path, ""), re.MULTILINE)
        for pattern in lens.removed
        for path in paths
    )


def _adds_request_key(diff_text: str, paths: Sequence[str]) -> bool:
    wanted = {path for path in paths if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES}
    return any(
        _REQUEST_SIGNAL.search(hunk.text)
        and any(_KEY_LINE.match(line) for line in hunk.text.splitlines()[1:])
        for path, file_diff in parse_unified_diff(diff_text).items()
        if path in wanted
        for hunk in file_diff.hunks
    )


def select_lenses(
    diff_text: str,
    scope: Sequence[str],
    conventions: Mapping[str, str],
    related_tests: Sequence[str] = (),
    profile: ReviewProfile | None = None,
) -> tuple[Lens, ...]:
    """Lenses for one review scope, in a fixed order.

    ``react_async_state`` when a scoped script adds hooks, promises, timers,
    listeners, or query-client and query-observer calls; ``ui_interaction_a11y`` when a
    scoped component or stylesheet adds event handlers, roles, focus handling,
    interactive elements, or code that computes a title or alt text (any style change
    counts); ``i18n`` when a scoped file is a translation catalog, or a scoped non-test
    script adds a translation or locale-formatting call or hands a capitalized literal to
    a label, title, placeholder, tooltip, or message option;
    ``trust_boundary`` when a scoped process file spawns, evaluates, or decides
    permissions; ``access_gating`` when a scoped non-test process file adds a check on what
    a user may see or do (a privilege selector, a role comparison, a permission object or
    decorator); ``transformation_semantics`` when a scoped script is named like a
    codemod or migration or adds code that parses, edits, and writes back source;
    ``regex`` when a scoped non-test process file adds a regex literal, a RegExp
    constructor, a Python ``re`` call, or a string method applied to a literal;
    ``data_contract`` when a scoped process file adds a key-shaped line to a hunk that
    builds a request (a query, params, fetch, or client call, read with the hunk's
    context lines);
    ``design_fit`` when a scoped non-test process file adds a top-level function, class, or
    block-bodied arrow (a new helper or component), or a scoped script writes to the DOM or
    an element's style directly;
    ``test_quality`` when a scoped script, or one of ``related_tests`` (the changed tests
    a unit reads as context), is a test file or sits under a test directory;
    ``untested_behavior`` when a scoped non-test process file adds a line that decides
    something (a conditional, a boolean or nullish choice, a case, an error path, a
    negated flag handed to a prop) or a check that selects ``access_gating``;
    ``conventions`` whenever the reviewed revision has applicable rule files.
    ``related_tests`` select nothing else: a test's own awaits and handlers say nothing
    about the code under review.

    A ``profile`` widens what counts as a test, a catalog, or a translation call with the
    repository's own vocabulary, forces a built-in lens ``on`` or ``off``, and adds its
    custom lenses, after the built-ins and before ``conventions``.
    """

    profile = profile or ReviewProfile()
    vocabulary = profile.vocabulary
    translation = vocabulary.translation_signal()

    def is_test(path: str) -> bool:
        return is_test_path(path) or vocabulary.is_test(path)

    added = _added_text(diff_text, scope)
    added_tests = _added_text(diff_text, related_tests)
    source = [
        text
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES and not is_test(path)
    ]
    gates_access = any(_ACCESS_SIGNAL.search(text) for text in source)
    names: list[str] = []
    scripts = [
        text
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _SCRIPT_SUFFIXES
    ]
    if any(_ASYNC_SIGNAL.search(text) for text in scripts):
        names.append("react_async_state")
    ui = [
        text
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _UI_SUFFIXES | _SCRIPT_SUFFIXES
    ]
    styles = any(PurePosixPath(path).suffix.lower() in _STYLE_SUFFIXES for path in added)
    if styles or any(
        _UI_SIGNAL.search(text) or _LABEL_SIGNAL.search(text) for text in ui
    ):
        names.append("ui_interaction_a11y")
    if any(_I18N_PATH.search(path) or vocabulary.is_catalog(path) for path in added) or any(
        _I18N_SIGNAL.search(text)
        or _UI_TEXT_LITERAL.search(text)
        or (translation is not None and translation.search(text))
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _SCRIPT_SUFFIXES and not is_test(path)
    ):
        names.append("i18n")
    if any(
        _BOUNDARY_PATH.search(PurePosixPath(path).name) or _BOUNDARY_SIGNAL.search(text)
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES
    ):
        names.append("trust_boundary")
    if gates_access:
        names.append("access_gating")
    if any(
        _TRANSFORM_PATH.search(PurePosixPath(path).name) or _TRANSFORM_SIGNAL.search(text)
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES
    ):
        names.append("transformation_semantics")
    if any(
        _REGEX_SIGNAL.search(text)
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES and not is_test(path)
    ):
        names.append("regex")
    if _adds_request_key(diff_text, scope):
        names.append("data_contract")
    if any(
        _DEFINITION_SIGNAL.search(text)
        or (
            PurePosixPath(path).suffix.lower() in _SCRIPT_SUFFIXES
            and _DOM_WRITE_SIGNAL.search(text)
        )
        for path, text in added.items()
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES and not is_test(path)
    ):
        names.append("design_fit")
    if any(
        is_test(path)
        for path in (*added, *added_tests)
        if PurePosixPath(path).suffix.lower() in _PROCESS_SUFFIXES
    ):
        names.append("test_quality")
    if gates_access or any(_BEHAVIOR_SIGNAL.search(text) for text in source):
        names.append("untested_behavior")
    if conventions:
        names.append("conventions")
    chosen = {
        name
        for name in BUILTIN_LENSES
        if profile.lens_mode(name) == "on"
        or (profile.lens_mode(name) == "auto" and name in names)
    }
    removed = _changed_text(diff_text, scope, "-")
    custom = [
        Lens(name=lens.name, text=lens.text)
        for lens in profile.custom_lenses
        if _custom_applies(lens, added, removed)
    ]
    built_in = [
        Lens(name=name, text=_lens_text(name))
        for name in BUILTIN_LENSES
        if name in chosen and name != "conventions"
    ]
    trailing = [Lens(name="conventions", text=_lens_text("conventions"))] if (
        "conventions" in chosen
    ) else []
    return (*built_in, *custom, *trailing)


def lens_prompt(lenses: Sequence[Lens]) -> str:
    """The system-prompt section that hands the reviewer its lens checklists."""

    if not lenses:
        return ""
    sections = "\n\n".join(lens.text.strip() for lens in lenses)
    names = ", ".join(lens.name for lens in lenses)
    return (
        f"Specialist lenses for this scope ({names}). Work through every checklist item "
        "against the scoped files with the tools before finalizing, reading the code the "
        "item depends on even when it lives outside the diff. Each item that finds a "
        "defect is a finding; name in the summary each lens you applied and which items "
        "came back clean.\n\n"
        f"{sections}\n\n"
    )


__all__ = ["Lens", "is_test_path", "lens_prompt", "select_lenses"]
