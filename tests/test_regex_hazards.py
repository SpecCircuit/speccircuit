"""The static regex screen flags backtracking shapes in added regexes and nothing else."""

from __future__ import annotations

from speccircuit_core.events import EventType
from speccircuit_core.models import ChangedFile, PRDiff
from speccircuit_pr_review.regex_hazards import find_regex_hazards, regex_hazard_prompt
from test_pr_review import make_orchestrator

# From a reviewed PR: both escape alternatives start with a backslash, so an unterminated
# string of \u escapes backtracks exponentially.
_JSON_TOKEN = (
    r'''  /"(?:\\u[\da-fA-F]{4}|\\[\s\S]|[^\\"])*":?|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?'''
    r"""|\btrue\b|\bfalse\b|\bnull\b/g;"""
)
_JSON_TOKEN_FIXED = r'''const JSON_TOKEN = /"(?:\\[\s\S]|[^\\"])*":?|-?\d+(?:\.\d+)?/g;'''


def _diff(path: str, *added: str) -> str:
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -10,0 +10,{len(added)} @@\n{body}"
    )


def _kinds(path: str, *added: str) -> list[tuple[int, str]]:
    hazards = find_regex_hazards(_diff(path, *added), [path])
    return [(hazard.line, hazard.kind) for hazard in hazards]


def test_flags_overlapping_alternatives_under_a_quantifier_on_its_new_line() -> None:
    assert _kinds("web/jsonHighlight.ts", "const JSON_TOKEN =", _JSON_TOKEN) == [
        (11, "overlapping_alternatives")
    ]
    assert _kinds("web/jsonHighlight.ts", _JSON_TOKEN_FIXED) == []


def test_flags_single_character_and_identical_alternatives_the_parser_would_merge() -> None:
    assert _kinds("web/a.ts", r"const re = /^(\w|\d)+$/;") == [(10, "overlapping_alternatives")]
    assert _kinds("web/a.ts", r"const re = /(?:a|a)*b/;") == [(10, "overlapping_alternatives")]
    assert _kinds("web/a.ts", r"const re = new RegExp('^(\\w|\\d)+$');") == [
        (10, "overlapping_alternatives")
    ]


def test_flags_nested_and_adjacent_quantifiers() -> None:
    assert _kinds("web/a.ts", r"const re = /^(a+)+$/;") == [(10, "nested_quantifier")]
    assert _kinds("web/a.ts", r"if (/(\w+\s?)*$/.test(s)) {}") == [(10, "nested_quantifier")]
    assert _kinds("web/a.ts", r"const num = /^\d+\.?\d+$/;") == [(10, "adjacent_quantifiers")]
    assert _kinds("svc/parse.py", r"PAT = re.compile(r'^(\s+)*$')") == [(10, "nested_quantifier")]


def test_leaves_unambiguous_patterns_divisions_comments_and_tests_alone() -> None:
    clean = {
        "web/a.ts": [
            r"const ok = /^[^@\s]+@[^@\s]+\.[a-z]{2,}$/i;",
            r"const list = /^\w+(?:,\s*\w+)*$/;",
            r"const re = /(?:x|xy)*z/;",
            r"const slug = s.replace(/[^a-z0-9]+/g, '-');",
            r"const m = /(?<year>\d{4})-(?<m>\d\d)/.exec(s);",
            r"const bars = /[|(]+x/;",
            "const half = total / 2 / count;",
            "// matches /(a+)+/ in docs",
        ],
        "svc/parse.py": [r"PAT = re.compile(r'(\s*,\s*)*$')", "# re.compile(r'(a+)+')"],
    }
    for path, lines in clean.items():
        assert _kinds(path, *lines) == [], path
    assert _kinds("web/a.test.ts", r"const re = /^(a+)+$/;") == []
    assert _kinds("docs/regex.md", r"const re = /^(a+)+$/;") == []


def test_skips_patterns_python_cannot_parse() -> None:
    assert _kinds("web/a.ts", r"const re = /\p{L}+/u;") == []


def test_only_the_scoped_files_are_screened() -> None:
    diff = _diff("web/a.ts", r"const re = /^(a+)+$/;") + _diff("web/b.ts", "const x = 1;")

    assert find_regex_hazards(diff, ["web/b.ts"]) == ()


def test_prompt_lists_each_hazard_and_asks_for_an_input_or_a_reason() -> None:
    hazards = find_regex_hazards(
        _diff("web/jsonHighlight.ts", "const JSON_TOKEN =", _JSON_TOKEN), ["web/jsonHighlight.ts"]
    )
    text = regex_hazard_prompt(hazards)

    assert "web/jsonHighlight.ts:11 (overlapping_alternatives)" in text
    assert "can both start with '\\\\'" in text
    assert "unterminated string" in text
    assert "not only what today's caller passes" in text
    assert regex_hazard_prompt(()) == ""


def test_review_step_hands_the_screen_to_the_reviewer(tmp_path) -> None:
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    line = r"const re = /^(\w|\d)+$/;"
    vcs.files["web/match.ts"] = f"{line}\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text + _diff("web/match.ts", line),
        files=(*vcs.diff.files, ChangedFile(path="web/match.ts", status="added")),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="regex-screen")

    assert result.status == "completed"
    review_request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    prompt = review_request.messages[0].content[0].text
    assert "Static regex screen." in prompt
    assert "web/match.ts:10 (overlapping_alternatives)" in prompt
    assert "name: regex" in review_request.system
    output = next(
        event.payload["output"]
        for event in events.read("regex-screen")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert "regex" in output["lenses"]
