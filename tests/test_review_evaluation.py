"""Review runs become labelled cases that can be replayed and scored."""

from __future__ import annotations

import json

import pytest

from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.eval_cli import export_case, main, replay_case
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_pr_review.review_evaluation import (
    CaseFinding,
    CaseRun,
    EvaluationCase,
    ExpectedDefect,
    ExpectedDefects,
    case_run,
    label_finding,
    load_case,
    save_json,
    score_cases,
)
from support.db import migrated_url


def _run(findings, *, models=("m",), complete=True, cost=1.0, run_id="r") -> CaseRun:
    return CaseRun(
        run_id=run_id,
        source="export",
        models=list(models),
        status="run_completed",
        complete=complete,
        cost=cost,
        findings=[
            CaseFinding(
                id=f"{run_id}-{index}",
                category=category,
                severity="high",
                summary="s",
                label=label,
                matches=list(matches),
            )
            for index, (category, label, matches) in enumerate(findings)
        ],
    )


def _case(*runs: CaseRun) -> EvaluationCase:
    return EvaluationCase(
        name="c", pr_url="https://x/pr/1", source_revision="a", target_revision="b", runs=list(runs)
    )


def test_scores_precision_recall_duplicates_and_cost_per_cohort() -> None:
    expected = ExpectedDefects(
        ground_truth_complete=True,
        expected_defects=[
            ExpectedDefect(id="E1", description="d"),
            ExpectedDefect(id="E2", description="d"),
        ],
    )
    case = _case(
        _run(
            [
                ("correctness", "accepted", ["E1"]),
                ("correctness", "rejected", []),
                ("i18n", "duplicate", []),
                ("i18n", "unreviewed", []),
            ],
            cost=3.0,
        )
    )

    report = score_cases([(case, expected)])
    metrics = report["cohorts"]["m · built-in@-"]

    assert metrics["accepted_precision"] == 0.5
    assert metrics["label_coverage"] == 0.75
    assert metrics["duplicate_rate"] == 0.25
    assert metrics["known_defect_recall"] == 0.5
    assert metrics["complete_report_rate"] == 1.0
    assert metrics["cost_per_accepted"] == 3.0
    assert metrics["by_category"]["correctness"]["accepted_precision"] == 0.5
    assert metrics["by_category"]["i18n"]["accepted_precision"] is None


def test_unknown_denominators_are_none_and_incomplete_truth_is_not_recall() -> None:
    unlabelled = _case(_run([("correctness", "unreviewed", [])], complete=False))
    partial_truth = ExpectedDefects(
        ground_truth_complete=False, expected_defects=[ExpectedDefect(id="E1", description="d")]
    )

    metrics = score_cases([(unlabelled, partial_truth)])["cohorts"]["m · built-in@-"]

    assert metrics["accepted_precision"] is None
    assert metrics["known_defect_recall"] is None
    assert metrics["cost_per_accepted"] is None
    assert metrics["complete_report_rate"] == 0.0


def test_runs_are_scored_in_their_own_cohorts() -> None:
    case = _case(
        _run([("correctness", "accepted", [])], models=("opus",), run_id="a"),
        _run([("correctness", "rejected", [])], models=("sonnet",), run_id="b"),
    )

    cohorts = score_cases([(case, None)])["cohorts"]

    assert {name.split(" ")[0]: data["accepted_precision"] for name, data in cohorts.items()} == {
        "opus": 1.0,
        "sonnet": 0.0,
    }


def test_labels_only_match_expected_defects_when_accepted() -> None:
    case = _case(_run([("correctness", "unreviewed", [])]))

    label_finding(case, "r-0", "rejected", matches=["E1"])
    assert case.runs[0].findings[0].matches == []
    with pytest.raises(KeyError):
        label_finding(case, "missing", "accepted")


def test_export_label_replay_and_score_a_demo_review(tmp_path, capsys) -> None:
    settings = Settings(
        database_url=migrated_url(tmp_path / "api.sqlite"),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=True,
        allowed_pr_hosts=("demo.local",),
        max_source_files=10,
        max_turns=4,
        tool_call_budget=4,
    )
    container = build_container(settings)
    try:
        with container.managed_orchestrator("original") as orchestrator:
            assert orchestrator.start(DEMO_PR_URL, run_id="original").status == "completed"
        path = export_case(container, "original", "demo", tmp_path / "cases")
        case = load_case(path)
        assert case.source_revision == "a" * 40 and len(case.runs) == 1
        finding = case.runs[0].findings[0]
        assert finding.label == "unreviewed" and finding.anchor == "src/service.ts"
        assert json.loads((tmp_path / "cases" / "demo.expected.json").read_text()) == {
            "schema_version": 1,
            "ground_truth_complete": False,
            "expected_defects": [],
        }
        with pytest.raises(ValueError):
            export_case(container, "original", "demo", tmp_path / "cases")

        replay_id = replay_case(container, path)
        replayed = load_case(path)
        assert [run.source for run in replayed.runs] == ["export", "replay"]
        steps = {step["name"]: step for step in container.projections.list_steps(replay_id)}
        assert steps["Publication"]["status"] == "skipped"
        assert container.projections.get_run(replay_id)["inputs"]["evaluation"] is True
    finally:
        container.close()

    assert main(["label", str(path), finding.id, "accepted"]) == 0
    assert main(["score", str(path)]) == 0
    printed = capsys.readouterr().out
    assert "precision 1.0" in printed


def _fix_run(findings) -> CaseRun:
    return CaseRun(
        run_id="r",
        source="export",
        models=["m"],
        status="run_completed",
        findings=[
            CaseFinding(
                id=f"r-{index}",
                category="correctness",
                severity="high",
                summary="s",
                label=label,
                suggests_change=suggests_change,
                fix=fix,
            )
            for index, (label, suggests_change, fix) in enumerate(findings)
        ],
    )


def test_scores_correct_fixes_over_accepted_findings_that_proposed_a_change() -> None:
    case = _case(
        _fix_run(
            [
                ("accepted", True, "correct"),
                ("accepted", True, "wrong"),
                ("accepted", True, "unreviewed"),
                # Judged in a case exported before the export recorded suggestions.
                ("accepted", None, "wrong"),
                ("accepted", False, "unreviewed"),
                ("accepted", None, "unreviewed"),
                ("rejected", True, "unreviewed"),
            ]
        )
    )

    metrics = score_cases([(case, None)])["cohorts"]["m · built-in@-"]

    assert metrics["fixes"] == {"unreviewed": 1, "correct": 1, "wrong": 2}
    assert metrics["correct_fix_rate"] == 0.3333
    assert metrics["fix_coverage"] == 0.75
    assert metrics["accepted_precision"] == 0.8571
    assert metrics["by_category"]["correctness"]["correct_fix_rate"] == 0.3333
    assert metrics["by_category"]["correctness"]["fixes"] == metrics["fixes"]


def test_no_judged_fix_leaves_the_correct_fix_rate_unknown() -> None:
    proposed = _case(_fix_run([("accepted", True, "unreviewed")]))
    nothing = _case(_fix_run([("accepted", False, "unreviewed")]))

    waiting = score_cases([(proposed, None)])["cohorts"]["m · built-in@-"]
    empty = score_cases([(nothing, None)])["cohorts"]["m · built-in@-"]

    assert (waiting["correct_fix_rate"], waiting["fix_coverage"]) == (None, 0.0)
    assert (empty["correct_fix_rate"], empty["fix_coverage"]) == (None, None)


def test_a_fix_verdict_is_kept_only_for_an_accepted_finding_that_proposed_a_change() -> None:
    case = _case(
        _fix_run([("unreviewed", True, "unreviewed"), ("unreviewed", False, "unreviewed")])
    )
    proposed, silent = case.runs[0].findings

    label_finding(case, "r-0", "accepted", fix="wrong")
    assert proposed.fix == "wrong"
    label_finding(case, "r-0", "rejected", fix="wrong")
    assert proposed.fix == "unreviewed"
    label_finding(case, "r-0", "accepted", fix="correct")
    label_finding(case, "r-0", "accepted")
    assert proposed.fix == "unreviewed"

    with pytest.raises(ValueError, match="proposed no change"):
        label_finding(case, "r-1", "accepted", fix="correct")
    assert silent.label == "unreviewed"


def test_an_exported_finding_records_whether_it_proposed_a_change(tmp_path) -> None:
    events = SQLiteEventStore(migrated_url(tmp_path / "events.sqlite"))
    finding = {"category": "correctness", "severity": "high", "summary": "s", "anchor": "a.py:1"}
    Recorder(events, "run-1", "test").record(
        EventType.REVIEW_RESULT,
        {"findings": [{**finding, "suggested_change": "Replace `a` with `b`."}, finding]},
    )

    exported = case_run("run-1", events.read("run-1"), source="export")

    assert [item.suggests_change for item in exported.findings] == [True, False]
    assert [item.fix for item in exported.findings] == ["unreviewed", "unreviewed"]


def test_a_case_written_before_fix_verdicts_still_loads(tmp_path) -> None:
    path = tmp_path / "old.json"
    case = _case(_fix_run([("accepted", True, "correct")])).model_dump(mode="json")
    del case["runs"][0]["findings"][0]["suggests_change"]
    del case["runs"][0]["findings"][0]["fix"]
    path.write_text(json.dumps(case), encoding="utf-8")

    finding = load_case(path).runs[0].findings[0]

    assert (finding.suggests_change, finding.fix) == (None, "unreviewed")


def test_label_and_score_take_a_fix_verdict_from_the_command_line(tmp_path, capsys) -> None:
    path = tmp_path / "case.json"
    save_json(
        path,
        _case(_fix_run([("unreviewed", True, "unreviewed"), ("unreviewed", False, "unreviewed")])),
    )

    assert main(["label", str(path), "r-0", "accepted", "--fix", "wrong"]) == 0
    assert load_case(path).runs[0].findings[0].fix == "wrong"
    assert main(["score", str(path)]) == 0
    assert "correct fixes 0.0 (fix coverage 1.0)" in capsys.readouterr().out

    assert main(["label", str(path), "r-1", "accepted", "--fix", "correct"]) == 2
    assert "proposed no change to judge" in capsys.readouterr().err
    assert load_case(path).runs[0].findings[1].label == "unreviewed"
