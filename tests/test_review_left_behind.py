"""Leads for what a change removes or moves that unchanged code still holds."""

from __future__ import annotations

from speccircuit_core.events import EventType
from speccircuit_core.models import ChangedFile, PRDiff
from speccircuit_pr_review.left_behind import (
    find_left_behind,
    hints_for_scope,
    left_behind_prompt,
    left_behind_summary,
)
from speccircuit_pr_review.profiles import ReviewProfile
from test_pr_review import FixtureVcs
from test_repository_search import _ArchiveProvider, _orchestrator


def _diff(path: str, removed: list[str], added: list[str] = ()) -> str:
    body = [f"-{line}" for line in removed] + [f"+{line}" for line in added]
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,{len(removed)} +1,{len(added)} @@\n" + "\n".join(body) + "\n"
    )


def _kinds(hints) -> dict[str, str]:
    return {hint.kind: hint.value for hint in hints}


def test_removed_values_still_used_in_untouched_files_are_leads() -> None:
    diff = _diff(
        "web/Save.tsx",
        removed=[
            "export const LegacySave = () => <button data-tid=\"legacy-save\" />;",
            "  return intl('Save.legacyLabel');",
        ],
        added=["export const Save = () => <button data-tid=\"save\" />;"],
    )
    files = {
        "web/Save.tsx": "export const Save = () => null;\n",
        "web/Page.tsx": "import { LegacySave } from './Save';\n",
        "tests/save.spec.ts": "await page.click('[data-tid=\"legacy-save\"]');\n",
        "web/Save.en.ts": "'Save.legacyLabel': 'Save',\n",
    }

    hints = find_left_behind(diff, [ChangedFile(path="web/Save.tsx")], files)

    assert _kinds(hints) == {
        "removed_export": "LegacySave",
        "removed_data_tid": "legacy-save",
        "removed_translation_key": "Save.legacyLabel",
    }
    tid = next(hint for hint in hints if hint.kind == "removed_data_tid")
    assert [(item.path, item.line) for item in tid.locations] == [("tests/save.spec.ts", 1)]


def test_values_the_change_keeps_or_updates_everywhere_are_not_leads() -> None:
    diff = _diff(
        "web/Save.tsx",
        removed=["<button data-tid=\"save\" />"],
        added=["<button data-tid=\"save\" disabled />"],
    )
    files = {"tests/save.spec.ts": "click('[data-tid=\"save\"]')\n"}

    assert find_left_behind(diff, [ChangedFile(path="web/Save.tsx")], files) == ()


def test_css_variables_and_classes_removed_from_a_stylesheet() -> None:
    diff = _diff("styles/theme.css", removed=["  --brand-accent: #f00;", ".legacy-card {"])
    files = {
        "web/Card.tsx": "<div className=\"legacy-card\" />\n",
        "styles/other.css": "color: var(--brand-accent);\n",
    }

    hints = find_left_behind(diff, [ChangedFile(path="styles/theme.css")], files)

    assert _kinds(hints) == {
        "removed_css_variable": "--brand-accent",
        "removed_css_class": "legacy-card",
    }


def test_a_deleted_or_renamed_module_still_imported_is_a_lead() -> None:
    files = {
        "web/App.tsx": "import { Old } from './widgets/OldWidget';\n",
        "web/notes.md": "OldWidget is gone\n",
    }
    changed = [
        ChangedFile(
            path="web/widgets/NewWidget.tsx",
            status="renamed",
            old_path="web/widgets/OldWidget.tsx",
        ),
    ]

    hints = find_left_behind("", changed, files)

    assert [(hint.kind, hint.value, hint.locations[0].path) for hint in hints] == [
        ("moved_path_reference", "widgets/OldWidget", "web/App.tsx")
    ]


def test_a_fixed_line_still_copied_elsewhere_is_a_lead() -> None:
    copied = "if (value === undefined) return defaultsFor(kind);"
    fixed = "  if (value == null) return defaultsFor(kind);"
    diff = _diff("web/a.ts", removed=[f"  {copied}"], added=[fixed])
    files = {"web/b.ts": f"    {copied}\n", "web/a.ts": "x\n"}

    hints = find_left_behind(diff, [ChangedFile(path="web/a.ts")], files)

    assert [(hint.kind, hint.locations[0].path) for hint in hints] == [
        ("removed_line_copy", "web/b.ts")
    ]


def test_a_removed_line_starting_with_dashes_is_not_a_file_header() -> None:
    diff = (
        "--- a/db/q.sql\n+++ b/db/q.sql\n@@ -1,2 +1,1 @@\n"
        "--- legacy_total is computed here\n"
        " SELECT 1;\n"
    )

    # The removed SQL comment is not mistaken for the next file's header.
    assert find_left_behind(diff, [ChangedFile(path="db/q.sql")], {}) == ()


def test_prompt_scope_and_summary() -> None:
    diff = _diff("web/Save.tsx", removed=["<i data-tid=\"gone\" />"])
    hints = find_left_behind(
        diff, [ChangedFile(path="web/Save.tsx")], {"t.spec.ts": "'[data-tid=\"gone\"]'\n"}
    )

    section = left_behind_prompt(hints)

    assert "Left-behind leads." in section
    assert "a data-tid this change removes is still used (`gone`, from web/Save.tsx)" in section
    assert "t.spec.ts:1" in section
    assert hints_for_scope(hints, ["other.ts"]) == ()
    assert left_behind_summary(hints) == {"removed_data_tid": 1}
    assert left_behind_prompt(()) == ""


def test_profile_can_turn_the_screen_off_and_keeps_old_hashes() -> None:
    data = ReviewProfile().to_json()
    assert data["screens"] == {"regex": True}
    data["screens"]["left_behind"] = False
    assert ReviewProfile.from_json(data).left_behind_screen is False


def test_flow_hands_the_reviewer_leads_and_counts_them_as_shown(tmp_path) -> None:
    vcs = FixtureVcs()
    vcs.diff = PRDiff(
        text=(
            "diff --git a/src/service.py b/src/service.py\n"
            "--- a/src/service.py\n"
            "+++ b/src/service.py\n"
            "@@ -1,4 +1,4 @@\n"
            " from .helper import calculate\n"
            "-LABEL = intl('Service.legacyTotal')\n"
            "+LABEL = intl('Service.total')\n"
            " def run(value):\n"
            "     return calculate(value)\n"
        ),
        files=(ChangedFile(path="src/service.py", status="modified"),),
    )
    vcs.files["src/report.py"] = "TITLE = intl('Service.legacyTotal')\n"
    vcs.base_files["src/report.py"] = vcs.files["src/report.py"]
    vcs.repository_paths = tuple(vcs.files)
    orchestrator, llm, events, _artifacts = _orchestrator(
        tmp_path, _ArchiveProvider(vcs.files), vcs
    )

    assert orchestrator.start(vcs.metadata.url, run_id="leads").status == "completed"

    prompt = llm.requests[0].messages[0].content[0].text
    assert "src/report.py:1 `TITLE = intl('Service.legacyTotal')`" in prompt
    output = next(
        event.payload["output"]
        for event in events.read("leads")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert output["left_behind"] == {"status": "ran", "removed_translation_key": 1}
