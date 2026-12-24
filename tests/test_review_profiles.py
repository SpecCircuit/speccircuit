"""Review profiles: operator-owned settings matched to repositories, plus a repo's own file."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from speccircuit_core.events import EventType
from speccircuit_core.models import ChangedFile, PRDiff
from speccircuit_core.runtime.schemas import ReviewResult
from speccircuit_pr_review import PrReviewConfig
from speccircuit_pr_review.flow import REVIEW_PROFILE_RESOLVED
from speccircuit_pr_review.lenses import select_lenses
from speccircuit_pr_review.profiles import (
    REPO_PROFILE_PATH,
    Reporting,
    ReviewProfile,
    ReviewProfileError,
    load_profiles,
    repository_key,
    resolve_profile,
)
from test_pr_review import make_orchestrator

_KEY = "stash.example.com/SHOP/storefront"


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).parent.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")


def _resolve(directory: Path, key: str = _KEY, **kwargs) -> tuple[ReviewProfile, list[str]]:
    return resolve_profile(load_profiles(directory), key, **kwargs)


def _diff(path: str, *lines: str) -> str:
    body = "".join(f"{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,{len(lines)} +1,{len(lines)} @@\n{body}"
    )


def test_repository_key_joins_host_and_repository() -> None:
    url = "https://stash.example.com/projects/SHOP/repos/storefront/pull-requests/101"
    assert repository_key(url, "SHOP/storefront") == _KEY
    assert repository_key("not a url", "acme/widget") == "acme/widget"


def test_the_most_specific_match_wins_then_default_then_builtin(tmp_path) -> None:
    _write(tmp_path, "team.toml", 'match = ["stash.example.com/SHOP/*"]\ndepth = "fast"\n')
    _write(tmp_path, "storefront.toml", 'match = ["stash.example.com/SHOP/storefront"]\n')
    _write(tmp_path, "default.toml", 'depth = "balanced"\n')

    assert _resolve(tmp_path)[0].name == "storefront"
    assert _resolve(tmp_path, "stash.example.com/SHOP/catalog")[0].name == "team"
    assert _resolve(tmp_path, "github.com/me/toy")[0].name == "default"
    assert _resolve(tmp_path / "absent")[0].name == "builtin"
    assert _resolve(tmp_path, requested="team")[0].name == "team"
    with pytest.raises(ReviewProfileError, match="does not exist"):
        _resolve(tmp_path, requested="nope")


def test_equally_specific_matches_are_an_error(tmp_path) -> None:
    _write(tmp_path, "a.toml", 'match = ["stash.example.com/SHOP/storefront"]\n')
    _write(tmp_path, "b.toml", 'match = ["stash.example.com/SHOP/storefront"]\n')

    with pytest.raises(ReviewProfileError, match="equally"):
        _resolve(tmp_path)


def test_extends_merges_tables_and_accumulates_custom_lenses(tmp_path) -> None:
    _write(tmp_path, "lenses/guard.yaml", "name: removed_guard\n")
    _write(
        tmp_path,
        "base.toml",
        'depth = "balanced"\n[vocabulary]\ntests = ["**/*.nodetest.*"]\n'
        '[[lenses.custom]]\nname = "removed_guard"\nfile = "lenses/guard.yaml"\n'
        'removed = ["TEMPORARY"]\n',
    )
    _write(
        tmp_path,
        "storefront.toml",
        'extends = "base"\nmatch = ["stash.example.com/SHOP/storefront"]\n'
        '[review]\nchallenge_reserve_min = 12\n[vocabulary]\ncatalogs = ["apps/*/*.de.ts"]\n'
        '[[lenses.custom]]\nname = "global_listener"\ntext = "Check document listeners."\n',
    )

    profile, _notes = _resolve(tmp_path)

    assert profile.sources == ("storefront.toml", "base.toml")
    assert profile.depth == "balanced"
    assert profile.vocabulary.tests == ("**/*.nodetest.*",)
    assert profile.vocabulary.catalogs == ("apps/*/*.de.ts",)
    assert [lens.name for lens in profile.custom_lenses] == ["removed_guard", "global_listener"]
    assert profile.custom_lenses[0].text == "name: removed_guard\n"
    config = profile.config_for(PrReviewConfig())
    assert config.refutation_rounds == 1
    assert config.challenge_reserve_fraction == 0.3
    assert config.challenge_reserve_min == 12
    assert config.repeated_result_limit == 3


def test_extends_cycles_and_typos_are_reported_with_the_file(tmp_path) -> None:
    _write(tmp_path, "a.toml", 'extends = "b"\nmatch = ["x/y/z"]\n')
    _write(tmp_path, "b.toml", 'extends = "a"\n')
    with pytest.raises(ReviewProfileError, match="extends cycle"):
        _resolve(tmp_path, "x/y/z")

    for text, message in (
        ('dpeth = "fast"\n', "unknown keys"),
        ('depth = "deep"\n', "depth must be one of"),
        ("[lenses]\nreact = \"on\"\n", "not a built-in lens"),
        ("[lenses]\ni18n = \"maybe\"\n", "must be one of"),
        ("[review]\nmodel = \"x\"\n", "accepts only"),
        ("[[lenses.custom]]\nname = \"x\"\n", "exactly one of file or text"),
        ('[[lenses.custom]]\nname = "x"\ntext = "t"\nadded = ["("]\n', "pattern"),
        ("[reporting]\nmin_severity = \"urgent\"\n", "min_severity"),
        ("[vocabulary]\ntranslation_calls = [\"intl(\"]\n", "dotted name"),
    ):
        broken = tmp_path / f"broken-{len(message)}"
        _write(broken, "p.toml", text)
        with pytest.raises(ReviewProfileError, match=message):
            load_profiles(broken)


def test_a_depth_that_breaks_the_server_config_fails_resolution(tmp_path) -> None:
    _write(tmp_path, "p.toml", 'match = ["x/y/z"]\n[review]\nrepeated_result_limit = 1\n')

    with pytest.raises(ReviewProfileError, match="repeated_result_limit"):
        _resolve(tmp_path, "x/y/z", base=PrReviewConfig())


def test_custom_lens_files_cannot_leave_the_profiles_directory(tmp_path) -> None:
    profiles = tmp_path / "profiles"
    _write(tmp_path, "secret.yaml", "x")
    _write(profiles, "p.toml", '[[lenses.custom]]\nname = "x"\nfile = "../secret.yaml"\n')

    with pytest.raises(ReviewProfileError, match="outside"):
        _resolve(profiles, requested="p")


def _repo_reader(text: str | None, extra: dict[str, str] | None = None):
    files = {REPO_PROFILE_PATH: text, **(extra or {})}
    return lambda path: files.get(path)


_REPO_FILE = (
    'depth = "fast"\nmatch = ["anything"]\n[vocabulary]\ntests = ["**/*.check.ts"]\n'
    '[lenses]\ni18n = "on"\nregex = "off"\n[reporting]\nmin_severity = "high"\n'
    '[[lenses.custom]]\nname = "repo_lens"\nfile = "lenses/repo.yaml"\n'
)


def test_repo_file_modes_decide_what_the_repository_may_change(tmp_path) -> None:
    read = _repo_reader(_REPO_FILE, {".speccircuit/lenses/repo.yaml": "Repo checklist."})
    for mode in ("ignore", "merge", "prefer"):
        _write(
            tmp_path,
            f"{mode}.toml",
            f'repo_file = "{mode}"\ndepth = "thorough"\n[vocabulary]\ntests = ["**/*.it.ts"]\n',
        )

    ignored, _ = _resolve(tmp_path, requested="ignore", read_repository_file=read)
    assert ignored.vocabulary.tests == ("**/*.it.ts",)
    assert not ignored.custom_lenses

    merged, notes = _resolve(tmp_path, requested="merge", read_repository_file=read)
    assert merged.depth == "thorough"
    assert merged.vocabulary.tests == ("**/*.it.ts", "**/*.check.ts")
    assert merged.lens_mode("i18n") == "on"
    assert merged.lens_mode("regex") == "auto"
    assert merged.reporting.min_severity == "info"
    assert [lens.text for lens in merged.custom_lenses] == ["Repo checklist."]
    assert any("depth" in note for note in notes)
    assert any("match" in note for note in notes)
    assert any("lenses.regex" in note for note in notes)
    assert merged.sources[-1] == ".speccircuit/review.toml (merge)"

    preferred, _ = _resolve(tmp_path, requested="prefer", read_repository_file=read)
    assert preferred.depth == "fast"
    assert preferred.lens_mode("regex") == "off"
    assert preferred.reporting.min_severity == "high"

    builtin, _ = _resolve(tmp_path / "none", read_repository_file=read)
    assert builtin.name == "builtin"
    assert builtin.depth == "fast"


def test_a_broken_repo_file_is_ignored_with_a_note(tmp_path) -> None:
    profile, notes = _resolve(
        tmp_path, read_repository_file=_repo_reader("depth = [unterminated")
    )

    assert profile.depth is None
    assert notes and notes[0].startswith(".speccircuit/review.toml ignored")

    _profile, escaped = _resolve(
        tmp_path,
        read_repository_file=_repo_reader('[[lenses.custom]]\nname = "x"\nfile = "../../x"\n'),
    )
    assert "must stay inside .speccircuit/" in escaped[0]


def test_reporting_drops_low_findings_suppressed_categories_and_caps() -> None:
    def finding(severity: str, category: str = "correctness", confidence: float = 0.9):
        return {
            "category": category,
            "severity": severity,
            "file": "a.py",
            "explanation": "x",
            "confidence": confidence,
        }

    result = ReviewResult.model_validate(
        {
            "findings": [
                finding("info"),
                finding("high", "conventions"),
                finding("medium"),
                finding("critical"),
                finding("medium", confidence=0.2),
                finding("low"),
            ],
            "summary": "s",
            "confidence": 0.5,
        }
    )
    reporting = Reporting(
        min_severity="low",
        min_confidence=0.5,
        suppress_categories=("conventions",),
        max_findings=2,
    )

    kept = reporting.apply(result)

    assert [item.severity for item in kept.findings] == ["medium", "critical"]
    assert Reporting().apply(result) is result


def test_profile_vocabulary_toggles_and_custom_lenses_drive_selection() -> None:
    profile = ReviewProfile.from_json(
        {
            "name": "storefront",
            "vocabulary": {
                "translation_calls": ["tr", "i18n.*"],
                "catalogs": ["apps/*/*.de.ts"],
                "tests": ["**/*.nodetest.*"],
            },
            "lenses": {"ui_interaction_a11y": "off", "trust_boundary": "on"},
            "custom_lenses": [
                {"name": "removed_guard", "text": "Removed guards.", "removed": ["TEMPORARY"]},
                {
                    "name": "global_listener",
                    "text": "Global listeners.",
                    "paths": ["components/**"],
                    "added": [r"document\.addEventListener"],
                },
            ],
        }
    )

    def names(diff: str, scope: str) -> list[str]:
        return [lens.name for lens in select_lenses(diff, [scope], {}, profile=profile)]

    assert "i18n" in names(_diff("web/a.ts", "+const x = tr('key');"), "web/a.ts")
    assert "i18n" in names(_diff("web/a.ts", "+const x = i18n.label('k');"), "web/a.ts")
    assert "i18n" in names(_diff("apps/Core/Core.de.ts", "+  Key: 'Wert',"), "apps/Core/Core.de.ts")
    assert "test_quality" in names(_diff("web/a.nodetest.ts", "+x"), "web/a.nodetest.ts")
    assert "ui_interaction_a11y" not in names(_diff("web/a.css", "+.a {}"), "web/a.css")
    assert "trust_boundary" in names(_diff("web/a.ts", "+const x = 1;"), "web/a.ts")
    removed = _diff("web/api.ts", "-// TEMPORARY — forced product", "-const P = ['uc'];", " x")
    assert "removed_guard" in names(removed, "web/api.ts")
    assert "removed_guard" not in names(_diff("web/api.ts", "+// TEMPORARY"), "web/api.ts")
    listener = _diff("components/Tip.ts", "+document.addEventListener('keydown', h);")
    assert names(listener, "components/Tip.ts")[-1] == "global_listener"
    assert "global_listener" not in names(
        _diff("apps/x/Tip.ts", "+document.addEventListener('keydown', h);"), "apps/x/Tip.ts"
    )
    with_rules = [
        lens.name
        for lens in select_lenses(
            removed, ["web/api.ts"], {"rule.md": "r"}, profile=profile
        )
    ]
    assert with_rules[-2:] == ["removed_guard", "conventions"]


def test_a_profile_turns_the_access_gating_and_untested_behavior_lenses_off() -> None:
    gate = _diff("web/guard.ts", "+if (!canDelete) return null;")

    def names(profile: ReviewProfile) -> list[str]:
        return [lens.name for lens in select_lenses(gate, ["web/guard.ts"], {}, profile=profile)]

    quiet = ReviewProfile.from_json(
        {"name": "quiet", "lenses": {"access_gating": "off", "untested_behavior": "off"}}
    )

    assert names(ReviewProfile()) == ["access_gating", "untested_behavior"]
    assert names(quiet) == []


def test_a_run_resolves_records_and_applies_its_profile(tmp_path) -> None:
    profiles = tmp_path / "profiles"
    _write(profiles, "lenses/guard.yaml", "name: removed_guard\nfocus: Removed guards.\n")
    _write(
        profiles,
        "widget.toml",
        'match = ["example.test/acme/widget"]\ndepth = "fast"\nrepo_file = "merge"\n'
        "[review]\ntool_call_budget = 3\nrefutation_rounds = 0\n"
        '[vocabulary]\nskip = ["web/**"]\nshared_components = ["src/**"]\n'
        '[reporting]\nmin_severity = "critical"\n'
        '[[lenses.custom]]\nname = "removed_guard"\nfile = "lenses/guard.yaml"\n'
        'paths = ["src/**"]\n',
    )
    orchestrator, vcs, llm, _knowledge, events, *_rest = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    orchestrator.config = replace(orchestrator.config, review_profiles_dir=profiles)

    result = orchestrator.start(vcs.metadata.url, run_id="profiled")

    assert result.status == "completed"
    recorded = list(events.read("profiled"))
    resolved = [event for event in recorded if str(event.type) == REVIEW_PROFILE_RESOLVED]
    assert resolved[-1].payload["summary"]["name"] == "widget"
    assert ".speccircuit/review.toml" not in vcs.file_requests
    review_request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    assert "name: removed_guard" in review_request.system
    assert review_request.tool_call_budget == 3
    assert "Shared code." in review_request.messages[0].content[0].text
    assert "Shared packages." not in review_request.messages[0].content[0].text
    output = next(
        event.payload["output"]
        for event in recorded
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert output["review_profile"]["name"] == "widget"
    assert output["review_profile"]["depth"] == "fast"
    assert output["finding_count"] == 0


def test_a_new_helper_is_sent_to_the_shared_packages_first(tmp_path) -> None:
    profiles = tmp_path / "profiles"
    _write(
        profiles,
        "widget.toml",
        'match = ["example.test/acme/widget"]\n'
        '[vocabulary]\nshared_components = ["lib/**", "utils/**"]\n',
    )
    orchestrator, vcs, llm, *_rest = make_orchestrator(tmp_path / "review.sqlite")
    orchestrator.config = replace(orchestrator.config, review_profiles_dir=profiles)
    vcs.files["src/helper.py"] += "def read_tokens(prefix):\n    return {}\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text
        + "diff --git a/src/helper.py b/src/helper.py\n--- a/src/helper.py\n"
        "+++ b/src/helper.py\n@@ -1,0 +1,2 @@\n+def read_tokens(prefix):\n"
        "+    return {}\n",
        files=(*vcs.diff.files, ChangedFile(path="src/helper.py", status="modified")),
    )

    assert orchestrator.start(vcs.metadata.url, run_id="helper").status == "completed"
    review_request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    assert "name: design_fit" in review_request.system
    prompt = review_request.messages[0].content[0].text
    assert "keeps code many callers reuse under lib/**, utils/**." in prompt


def test_a_repository_file_is_read_at_the_base_only_when_listed(tmp_path) -> None:
    orchestrator, vcs, _llm, _knowledge, events, *_rest = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    vcs.base_files[REPO_PROFILE_PATH] = '[reporting]\nmin_severity = "critical"\n'
    vcs.files[REPO_PROFILE_PATH] = '[reporting]\nmin_severity = "info"\n'
    vcs.repository_paths = (*vcs.repository_paths, REPO_PROFILE_PATH)

    orchestrator.start(vcs.metadata.url, run_id="repo-file")

    index = vcs.file_requests.index(REPO_PROFILE_PATH)
    assert vcs.file_revisions[index] == vcs.metadata.target_revision
    profile = next(
        event.payload["profile"]
        for event in events.read("repo-file")
        if str(event.type) == REVIEW_PROFILE_RESOLVED
    )
    assert profile["reporting"]["min_severity"] == "critical"
