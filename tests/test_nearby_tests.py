"""The reviewer is told where the tests of its scoped files are, changed or not."""

from __future__ import annotations

from speccircuit_core.events import EventType
from speccircuit_core.models import ChangedFile, PRDiff
from speccircuit_pr_review.nearby_tests import paired_tests, paired_tests_prompt
from test_pr_review import make_orchestrator


def _diff(path: str, *added: str) -> str:
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,0 +1,{len(added)} @@\n{body}"
    )


def test_a_script_pairs_with_the_tests_named_after_it_beside_it() -> None:
    repository = [
        "web/List.tsx",
        "web/List.test.tsx",
        "web/List.selection.test.tsx",
        "web/__tests__/List.spec.ts",
        "web/ListItem.test.tsx",
        "web/List.stories.tsx",
        "other/List.test.tsx",
        "web/Slideout.tsx",
    ]

    pairs = paired_tests(["web/List.tsx", "web/Slideout.tsx"], repository)

    assert pairs == {
        "web/List.tsx": (
            "web/List.selection.test.tsx",
            "web/List.test.tsx",
            "web/__tests__/List.spec.ts",
        ),
        "web/Slideout.tsx": (),
    }


def test_a_python_module_pairs_with_its_tests_anywhere_nearest_first() -> None:
    repository = [
        "svc/flow.py",
        "tests/test_flow.py",
        "svc/tests/test_flow.py",
        "svc/flow_test.py",
        "tests/test_flowchart.py",
    ]

    assert paired_tests(["svc/flow.py"], repository) == {
        "svc/flow.py": ("svc/flow_test.py", "svc/tests/test_flow.py", "tests/test_flow.py")
    }


def test_styles_and_other_files_are_left_out_and_long_lists_are_bounded() -> None:
    many = [f"web/Grid.{topic}.test.tsx" for topic in ("a", "b", "c", "d", "e")]

    assert paired_tests(["web/Grid.css", "docs/guide.md"], many) == {}
    assert len(paired_tests(["web/Grid.tsx"], many)["web/Grid.tsx"]) == 4


def test_the_prompt_marks_changed_tests_and_names_sources_with_none() -> None:
    pairs = {
        "web/List.tsx": ("web/List.selection.test.tsx", "web/List.test.tsx"),
        "web/Slideout.tsx": (),
    }

    text = paired_tests_prompt(pairs, ["web/List.tsx", "web/List.test.tsx"])

    assert text.startswith("Tests beside your scope, paired with each source file by name.")
    assert "This says where to look, not what is covered" in text
    assert "- web/List.tsx: web/List.selection.test.tsx, web/List.test.tsx (changed)" in text
    assert "- web/Slideout.tsx: no test file named after it" in text
    assert paired_tests_prompt({}, []) == ""


def test_the_prompt_stops_listing_after_forty_sources() -> None:
    pairs = {f"web/File{index:02}.ts": () for index in range(43)}

    lines = paired_tests_prompt(pairs, []).splitlines()

    assert len(lines) == 1 + 40 + 1
    assert lines[-1] == "- (3 more source files not listed)"


def _review_prompt(llm) -> str:
    request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    return request.messages[0].content[0].text


def test_review_step_lists_the_tests_beside_a_scope_that_adds_a_decision(tmp_path) -> None:
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    gate = "if (!canDelete) return null;"
    case = "expect(screen.queryByRole('button')).toBeNull();"
    vcs.files["web/view.tsx"] += f"{gate}\n"
    vcs.files["web/view.test.tsx"] = f"{case}\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text + _diff("web/view.tsx", gate) + _diff("web/view.test.tsx", case),
        files=(
            *vcs.diff.files,
            ChangedFile(path="web/view.tsx", status="modified"),
            ChangedFile(path="web/view.test.tsx", status="added"),
        ),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="tests-beside")

    assert result.status == "completed"
    prompt = _review_prompt(llm)
    assert "Tests beside your scope, paired with each source file by name." in prompt
    assert "- web/view.tsx: web/view.test.tsx (changed)" in prompt
    assert "- src/service.py: no test file named after it" in prompt
    output = next(
        event.payload["output"]
        for event in events.read("tests-beside")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert "untested_behavior" in output["lenses"]


def test_review_step_lists_no_tests_for_a_scope_that_decides_nothing(tmp_path) -> None:
    orchestrator, vcs, llm, *_rest = make_orchestrator(tmp_path / "review.sqlite")

    result = orchestrator.start(vcs.metadata.url, run_id="no-decision")

    assert result.status == "completed"
    assert "Tests beside your scope" not in _review_prompt(llm)
