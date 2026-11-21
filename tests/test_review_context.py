"""Context a review unit gets beyond its own files: other units and behavior leads."""

from __future__ import annotations

from speccircuit_core.graph import GraphIndexer
from speccircuit_pr_review.partition import ReviewUnit
from speccircuit_pr_review.review_context import (
    behavior_prompt,
    cross_unit_links,
    cross_unit_prompt,
)
from test_pr_review import make_orchestrator

_SOURCES = {
    "scripts/iconMigrate.ts": (
        "import {overrides} from '../components/Icon/map';\n"
        "export const run = () => overrides;\n"
    ),
    "components/Icon/map.ts": "export const overrides = {\n  close: {name: 'xmark'},\n};\n",
    "components/Icon/IconUtils.ts": (
        "export const getTitle = (name: string) => {\n"
        "  switch (name) {\n"
        "    case 'close':\n"
        "      return 'Close';\n"
        "  }\n"
        "  return name;\n"
        "};\n"
    ),
    "apps/Core/Modal.tsx": 'export const Modal = () => <Icon name="close" />;\n',
}


def _unit(label: str, *files: str) -> ReviewUnit:
    return ReviewUnit(label=label, files=files, related=(), changed_lines=10)


def test_links_join_files_in_different_units_by_import_and_shared_value() -> None:
    graph = GraphIndexer().index(_SOURCES)
    units = (
        _unit("scripts", "scripts/iconMigrate.ts"),
        _unit("components/Icon", "components/Icon/map.ts", "components/Icon/IconUtils.ts"),
    )

    links = cross_unit_links(graph, units)

    scripts = {(link.path, link.other, link.relation) for link in links["scripts"]}
    assert scripts == {("scripts/iconMigrate.ts", "components/Icon/map.ts", "import")}
    icon = {(link.path, link.other, link.relation) for link in links["components/Icon"]}
    assert ("components/Icon/map.ts", "scripts/iconMigrate.ts", "import") in icon
    # map.ts and IconUtils.ts share 'close', but they are one unit: no link between them.
    assert not any(link.relation == "shared value" for link in links["components/Icon"])


def test_a_shared_value_links_a_writer_and_a_reader_in_different_units() -> None:
    graph = GraphIndexer().index(_SOURCES)
    units = (
        _unit("apps/Core", "apps/Core/Modal.tsx"),
        _unit("components/Icon", "components/Icon/IconUtils.ts"),
    )

    links = cross_unit_links(graph, units)

    assert [(link.other, link.relation, link.detail) for link in links["apps/Core"]] == [
        ("components/Icon/IconUtils.ts", "shared value", "close")
    ]
    prompt = cross_unit_prompt(units[0], units, links["apps/Core"])
    assert "- components/Icon: components/Icon/IconUtils.ts" in prompt
    assert (
        "- apps/Core/Modal.tsx <-> components/Icon/IconUtils.ts (components/Icon): "
        "shared value 'close'"
    ) in prompt
    assert "yours to report" in prompt


def test_a_single_unit_gets_no_cross_unit_section() -> None:
    only = _unit("all changes", "apps/Core/Modal.tsx")

    assert cross_unit_prompt(only, (only,), ()) == ""


def test_behavior_prompt_is_empty_without_a_comparison() -> None:
    assert behavior_prompt(None) == ""


def test_review_prompt_carries_behavior_leads(tmp_path) -> None:
    orchestrator, vcs, llm, _knowledge, _events, _graph, artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )

    orchestrator.start(vcs.metadata.url, run_id="leads")

    comparison = artifacts.load_behavior_comparison("leads")
    assert comparison is not None and comparison.behaviors
    review = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    text = review.messages[0].content[0].text
    assert "Behavior analysis of this change (step 4)" in text
    assert comparison.behaviors[0].title.split()[0] in text
    assert text.index("Behavior analysis") < text.index("Warmed context:")
