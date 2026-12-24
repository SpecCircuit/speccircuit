# Review profiles

A review profile tunes how pull requests are reviewed for a team or a repository without
changing the orchestrator: how deep the review goes, what the repository calls things,
which lenses run, which findings are reported. Profiles are TOML files in a directory the
operator owns, set with `SPECCIRCUIT_REVIEW_PROFILES_DIR` (for example
`~/.config/speccircuit/review-profiles`). Keeping that directory in its own git repository gives
you history, and lets a team share profiles without adding anything to the repositories
they review.

Copy `default.toml`, `team.toml`, and `lenses/` into your profiles directory and edit
them. A repository's own `.speccircuit/review.toml` uses the same format (see below).

## Which profile a run uses

A run resolves its profile once, in step 2, and records it on a `review_profile_resolved`
event with a content hash; the run page shows `Profile <name> @ <sha>`, and the Code
review step output carries it, so results can be compared by profile.

1. A profile picked when submitting the run (the **Review profile** select, or
   `"review_profile": "<name>"` in `POST /api/runs`).
2. Otherwise the profile whose `match` names the repository most specifically. The run's
   repository key is `host/project/repo`, such as `stash.example.com/SHOP/storefront` or
   `github.com/me/toy`; patterns are gitignore-style globs (`*` stays within one segment,
   `**` crosses them, `{a,b}` alternates). An exact name beats a wildcard, and two
   equally specific matches are an error.
3. Otherwise `default.toml`, if present.
4. Otherwise the built-in profile: the server's settings, plus the repository's own file.

`GET /api/review-profiles` lists the profiles and reports a directory that fails to load.
Every file is validated when the directory is loaded, so one that fails to parse fails
every run's step 2 until it is fixed, with the file and key named.

## The repository's own file

A repository may carry `.speccircuit/review.toml` in the same format. It is read at the
review's base revision, which is on the target branch, never the pull request's head, so a
change cannot weaken its own review. It is only read when the repository listing shows it.
The selected profile's `repo_file` decides what it may do:

| `repo_file` | Effect |
|---|---|
| `ignore` | Never read. For repositories whose owners have not adopted the orchestrator. |
| `merge` (default for a profile) | Adds vocabulary, switches lenses `on`, adds custom lenses; cannot change depth, budgets, reporting, or screens, or turn a lens off. Ignored keys are listed as notes on the resolved event. |
| `prefer` | The repository's file wins wherever it sets something. The built-in profile behaves this way. |

`name`, `match`, `extends`, and `repo_file` are operator-only and always ignored in a
repository file. Its custom lens files must sit under `.speccircuit/`. A repository file that
does not parse is ignored with a note rather than failing the run.

## Settings

```toml
description = "shown in the profile picker"
match = ["stash.example.com/TEAM/*"]
extends = "default"            # inherit another profile; tables merge, lists replace
repo_file = "merge"            # ignore | merge | prefer
depth = "balanced"             # fast | balanced | thorough

[review]                       # explicit overrides of the depth preset
challenge_reserve_min = 12

[vocabulary]
translation_calls = ["t", "i18n.*"]   # dotted names; a trailing .* matches any method
catalogs = ["locales/**/*.json"]      # translation catalogs (attach the i18n lens)
tests = ["**/*.it.ts"]                # extra test files (attach test_quality)
skip = ["**/generated/**"]            # left out of the review entirely
shared_components = ["packages/ui/**"] # judged against every caller's input; searched first for reuse

[lenses]                       # auto (default) | on | off, per built-in lens
i18n = "auto"
data_contract = "on"

[[lenses.custom]]
name = "removed_guard"         # lower_snake_case, not a built-in name
file = "lenses/removed-guard.yaml"   # relative to the profiles directory; or text = "..."
paths = ["src/**"]             # attaches only when a scoped file matches (all when empty)
removed = ['(?i)\btemporary\b'] # ...and a deleted line matches (Python regex)
added = []                     # ...or an added line matches; with neither, paths alone

[reporting]
min_severity = "low"           # info | low | medium | high | critical
min_confidence = 0.0
suppress_categories = []       # e.g. ["conventions"]
max_findings = 40              # keeps the most severe
withhold_unanchored = true     # withhold findings not on a line the diff shows
withhold_unsupported = true    # withhold findings whose every citation failed

[screens]
regex = true                   # the static regex backtracking screen
left_behind = true             # leads for removed values unchanged code still holds
```

Built-in lenses: `react_async_state`, `ui_interaction_a11y`, `i18n`, `trust_boundary`,
`access_gating`, `transformation_semantics`, `regex`, `data_contract`, `design_fit`,
`test_quality`, `untested_behavior`, `conventions`.
Custom lenses run after the built-ins and before `conventions`; they accumulate down an
`extends` chain, and a child redefines one by reusing its name.

### Depth presets

| Setting | `fast` | `balanced` | `thorough` |
|---|---|---|---|
| `tool_call_budget` (per unit ceiling) | 40 | 100 | 150 |
| `max_turns` | 48 | 64 | 100 |
| `refutation_rounds` | 0 | 1 | 2 |
| `challenge_reserve_fraction` / `_min` | 0 / 0 | 0.3 / 10 | 0.4 / 15 |
| `repeated_result_limit` | 2 | 3 | 3 |
| `strong_unit_min_changed_lines` | server | server | 400 |

With no `depth` and no `[review]`, the server's environment settings apply unchanged.
`[review]` also accepts `max_unit_changed_lines`, `max_review_units`, and
`require_file_verdicts`. A combination the server's configuration rejects fails the run
at resolution.

## Cost

Resolution is a directory read during step 2, plus one file read when the
repository lists `.speccircuit/review.toml` and the mode allows it. Vocabulary, lens toggles,
reporting, and screens are deterministic and change only what the reviewer is asked to
do; skipping paths and switching lenses off make reviews shorter. Review time changes
through `depth` and `[review]`.
