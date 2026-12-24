"""``speccircuit-eval``: export review runs as evaluation cases, replay them, label, and score.

    speccircuit-eval export --run <run-id> --name <case> --out <dir>
    speccircuit-eval replay <case.json> [--profile <name>]
    speccircuit-eval label <case.json> <finding-id> accepted|rejected|duplicate [--matches E1,E2]
                           [--fix correct|wrong]
    speccircuit-eval score <case.json>... [--json]

A replay reviews the case's exact revisions with the response cache off and writes
nothing to the pull request or the project. Case files hold finding summaries, anchors,
and labels, never source; keep them where review output is allowed to live.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import speccircuit_pr_review
from speccircuit_core.events import EventType, Recorder
from speccircuit_pr_review.flow import run_inputs
from speccircuit_pr_review.review_evaluation import (
    ExpectedDefects,
    case_run,
    expected_path,
    label_finding,
    load_case,
    load_expected,
    new_case,
    save_json,
    score_cases,
)

from .about import add_version_argument
from .bootstrap import AppContainer, build_container
from .config import Settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="speccircuit-eval", description=__doc__.splitlines()[0])
    add_version_argument(parser)
    commands = parser.add_subparsers(dest="command", required=True)

    export = commands.add_parser("export", help="Write a case from a recorded run.")
    export.add_argument("--run", required=True)
    export.add_argument("--name", required=True)
    export.add_argument("--out", required=True, type=Path)

    replay = commands.add_parser("replay", help="Review a case's revisions again.")
    replay.add_argument("case", type=Path)
    replay.add_argument("--profile", help="Review profile to replay with (default: the case's).")

    label = commands.add_parser("label", help="Record a person's verdict on one finding.")
    label.add_argument("case", type=Path)
    label.add_argument("finding")
    label.add_argument("label", choices=("accepted", "rejected", "duplicate", "unreviewed"))
    label.add_argument("--matches", default="", help="Comma-separated expected-defect ids.")
    label.add_argument(
        "--fix",
        choices=("correct", "wrong", "unreviewed"),
        help="Verdict on an accepted finding's suggested change, applied as written.",
    )
    label.add_argument("--note")

    score = commands.add_parser("score", help="Score one or more cases.")
    score.add_argument("cases", nargs="+", type=Path)
    score.add_argument("--json", action="store_true", help="Print the full JSON report.")
    return parser


def export_case(container: AppContainer, run_id: str, name: str, out: Path) -> Path:
    events = list(container.event_store.read(run_id))
    if not events:
        raise ValueError(f"unknown run: {run_id}")
    path = out / f"{name}.json"
    if path.exists():
        raise ValueError(f"{path} exists; replay into it instead of exporting over it")
    save_json(path, new_case(name, run_id, events))
    expected = expected_path(path)
    if not expected.exists():
        save_json(expected, ExpectedDefects())
    return path


def replay_case(container: AppContainer, path: Path, profile: str | None = None) -> str:
    case = load_case(path)
    run_id = str(uuid4())
    selected_profile = profile or case.review_profile
    pinned = {"source": case.source_revision, "target": case.target_revision}
    inputs = run_inputs(case.pr_url, False, selected_profile, pinned)
    Recorder(container.event_store, run_id, "speccircuit-eval").record(
        EventType.RUN_ADMITTED,
        {"flow_name": speccircuit_pr_review.PR_REVIEW_FLOW_NAME, "inputs": inputs},
    )
    with container.managed_orchestrator(run_id) as orchestrator:
        orchestrator.start_admitted(
            case.pr_url,
            run_id=run_id,
            use_result_cache=False,
            review_profile=selected_profile,
            pinned_revisions=pinned,
        )
    container.catch_up()
    case.runs.append(case_run(run_id, container.event_store.read(run_id), source="replay"))
    save_json(path, case)
    return run_id


def _table(report: dict[str, Any]) -> str:
    def shown(value: object) -> str:
        return "n/a" if value is None else str(value)

    lines = [
        f"{report['cases']} case(s), {report['cases_with_complete_ground_truth']} with "
        "complete ground truth"
    ]
    for cohort, metrics in report["cohorts"].items():
        lines.append(
            f"{cohort}: runs {metrics['runs']}, findings {metrics['findings']}, "
            f"precision {shown(metrics['accepted_precision'])} "
            f"(label coverage {shown(metrics['label_coverage'])}), "
            f"correct fixes {shown(metrics['correct_fix_rate'])} "
            f"(fix coverage {shown(metrics['fix_coverage'])}), "
            f"recall {shown(metrics['known_defect_recall'])}, "
            f"duplicates {shown(metrics['duplicate_rate'])}, "
            f"complete {shown(metrics['complete_report_rate'])}, "
            f"cost per accepted {shown(metrics['cost_per_accepted'])}"
        )
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "label":
            case = load_case(arguments.case)
            matches = [item.strip() for item in arguments.matches.split(",") if item.strip()]
            label_finding(
                case,
                arguments.finding,
                arguments.label,
                matches=matches,
                note=arguments.note,
                fix=arguments.fix,
            )
            save_json(arguments.case, case)
            return 0
        if arguments.command == "score":
            report = score_cases(
                [(load_case(path), load_expected(path)) for path in arguments.cases]
            )
            print(json.dumps(report, indent=2) if arguments.json else _table(report))
            return 0
        container = build_container(settings_factory())
        try:
            if arguments.command == "export":
                print(export_case(container, arguments.run, arguments.name, arguments.out))
            else:
                print(replay_case(container, arguments.case, arguments.profile))
        finally:
            container.close()
        return 0
    except (KeyError, ValueError, OSError) as error:
        print(f"speccircuit-eval: {error}", file=sys.stderr)
        return 2


__all__ = ["export_case", "main", "replay_case"]
