"""Specialist lens checklists reach the reviewer only where the scope needs them."""

from __future__ import annotations

from speccircuit_core.events import EventType
from speccircuit_core.models import ChangedFile, PRDiff
from speccircuit_pr_review.lenses import lens_prompt, select_lenses
from test_pr_review import make_orchestrator


def _diff(path: str, *added: str) -> str:
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,0 +1,{len(added)} @@\n{body}"
    )


def _names(diff: str, scope: list[str], conventions: dict[str, str] | None = None) -> list[str]:
    return [lens.name for lens in select_lenses(diff, scope, conventions or {})]


def test_async_state_lens_follows_hooks_promises_and_listeners() -> None:
    hooks = _diff("web/List.tsx", "const [range, setRange] = useState();")
    promise = _diff("web/api.ts", "return fetch(url).then(parse);")
    plain = _diff("web/format.ts", "export const pad = (value: string) => value.trim();")

    assert _names(hooks, ["web/List.tsx"]) == ["react_async_state"]
    assert _names(promise, ["web/api.ts"]) == ["react_async_state"]
    assert _names(plain, ["web/format.ts"]) == []


def test_ui_lens_follows_handlers_roles_and_any_style_change() -> None:
    handler = _diff("web/Pill.tsx", "<button onPointerDown={remove} aria-label={label} />")
    style = _diff("web/Radio.css", ".radio_focusVisible {}")

    assert _names(handler, ["web/Pill.tsx"]) == ["ui_interaction_a11y"]
    assert _names(style, ["web/Radio.css"]) == ["ui_interaction_a11y"]


def test_trust_boundary_lens_follows_spawns_permission_rules_and_policy_paths() -> None:
    spawn = _diff("scripts/run.ts", "const child = spawn('claude', args, {cwd});")
    rules = _diff("scripts/profile.ts", "  `Bash(${SCRIPT}/figmaCapture *)`,")
    policy_path = _diff("scripts/figmaPageGenPermissions.ts", "const SLUG = 'x';")
    python = _diff("tools/run.py", "subprocess.run(cmd, shell=True)")
    prose = _diff("docs/permissions.md", "Bash(curl *) is denied.")
    plain = _diff("scripts/format.ts", "export const pad = (value: string) => value.trim();")

    assert _names(spawn, ["scripts/run.ts"]) == ["trust_boundary"]
    assert _names(rules, ["scripts/profile.ts"]) == ["trust_boundary"]
    assert _names(policy_path, ["scripts/figmaPageGenPermissions.ts"]) == ["trust_boundary"]
    assert _names(python, ["tools/run.py"]) == ["trust_boundary"]
    assert _names(prose, ["docs/permissions.md"]) == []
    assert _names(plain, ["scripts/format.ts"]) == []


def test_ui_lens_follows_code_that_computes_titles_and_i18n_follows_translated_labels() -> None:
    title = _diff("web/Icon.tsx", "elementProps.title = getTitle(name);")
    lookup = _diff("web/IconUtils.ts", "    case 'xmark':", "      return intl('Icon.Close');")
    plain = _diff("web/IconUtils.ts", "export const size = 16;")

    assert _names(title, ["web/Icon.tsx"]) == ["ui_interaction_a11y"]
    # The new case is also a branch a test should reach.
    assert _names(lookup, ["web/IconUtils.ts"]) == ["i18n", "untested_behavior"]
    assert _names(plain, ["web/IconUtils.ts"]) == []


def test_i18n_lens_follows_hardcoded_labels_locale_formatting_and_catalogs() -> None:
    # From a reviewed PR: an AG Grid tool panel label left in English in every locale
    grid = _diff("web/EventsList.tsx", "      labelDefault: 'Columns',")
    duration = _diff(
        "web/TimestampInfo.tsx",
        "    duration: intl.duration(toDuration(elapsedMs), {style: 'long'}),",
    )
    formatter = _diff("web/ago.ts", "const fmt = new Intl.RelativeTimeFormat(locale);")
    placeholder = _diff("web/Search.tsx", '<input placeholder="Search events" />')
    catalog = _diff("apps/Events/Events.de.ts", "  RelativeAgo: 'vor {duration}',")
    locale_dir = _diff("web/locales/fr/common.json", '  "close": "Fermer"')
    identifier = _diff("web/grid.ts", "      toolPanel: 'agColumnsToolPanel',")
    test_literal = _diff("web/EventsList.test.tsx", "render(<Panel title: 'Columns' />);")
    prose = _diff("docs/i18n-guide.md", "Use intl() for labels.")

    assert _names(grid, ["web/EventsList.tsx"]) == ["i18n"]
    assert "i18n" in _names(duration, ["web/TimestampInfo.tsx"])
    assert _names(formatter, ["web/ago.ts"]) == ["i18n"]
    assert "i18n" in _names(placeholder, ["web/Search.tsx"])
    assert _names(catalog, ["apps/Events/Events.de.ts"]) == ["i18n"]
    assert _names(locale_dir, ["web/locales/fr/common.json"]) == ["i18n"]
    assert _names(identifier, ["web/grid.ts"]) == []
    assert "i18n" not in _names(test_literal, ["web/EventsList.test.tsx"])
    assert _names(prose, ["docs/i18n-guide.md"]) == []


def test_i18n_checklist_covers_composed_fragments_and_every_locale() -> None:
    text = lens_prompt(
        select_lenses(_diff("web/Grid.tsx", "labelDefault: 'Columns',"), ["web/Grid.tsx"], {})
    )

    assert "(i18n)" in text
    assert "Hardcoded user-facing text" in text
    assert "labelDefault" in text
    assert "Composed fragments" in text
    assert "Intl.RelativeTimeFormat" in text
    assert "Labels derived from data" in text
    assert "opening every locale" in text


def test_transformation_lens_follows_codemod_names_and_source_rewriting_code() -> None:
    by_name = _diff("scripts/iconMigrate.ts", "const only = new Set(args);")
    by_code = _diff(
        "scripts/sync.ts", "const sourceFile = ts.createSourceFile(file, text, latest);"
    )
    python = _diff("tools/upgrade.py", "tree = libcst.parse_module(source)")
    prose = _diff("docs/migration.md", "Run the codemod.")
    plain = _diff("scripts/format.ts", "export const pad = (value: string) => value.trim();")

    assert _names(by_name, ["scripts/iconMigrate.ts"]) == ["transformation_semantics"]
    assert _names(by_code, ["scripts/sync.ts"]) == ["transformation_semantics"]
    assert _names(python, ["tools/upgrade.py"]) == ["transformation_semantics"]
    assert _names(prose, ["docs/migration.md"]) == []
    assert _names(plain, ["scripts/format.ts"]) == []


def test_regex_lens_follows_added_regexes_but_not_divisions_comments_or_tests() -> None:
    cases = {
        "web/jsonHighlight.ts": r"const TOKEN = /'(?:\\.|[^'])*'/g;",
        "web/split.ts": "const parts = value.split(/[,;]\\s*/);",
        "web/build.ts": "const pattern = new RegExp(`^${prefix}`);",
        "svc/parse.py": "TOKEN = re.compile(r'\\w+')",
    }
    for path, line in cases.items():
        assert "regex" in _names(_diff(path, line), [path]), path

    assert _names(_diff("web/math.ts", "const half = total / 2 / count;"), ["web/math.ts"]) == []
    assert _names(_diff("web/a.ts", "// see /docs/regex/ for details"), ["web/a.ts"]) == []
    assert "regex" not in _names(
        _diff("web/a.test.ts", "expect(x).toMatch(/done/);"), ["web/a.test.ts"]
    )


def test_regex_checklist_judges_every_input_and_resolves_the_screen() -> None:
    text = lens_prompt(
        select_lenses(_diff("web/a.ts", "const re = /a+b/;"), ["web/a.ts"], {})
    )

    assert "(regex)" in text
    assert "Catastrophic backtracking" in text
    assert "not only what today's caller passes" in text
    assert "lastIndex" in text
    assert "static regex screen" in text


def _hunk(path: str, *lines: str) -> str:
    """A hunk whose lines carry their own ` `/`+` prefix, so context surrounds the change."""

    body = "".join(f"{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,{len(lines)} +1,{len(lines)} @@\n{body}"
    )


def test_data_contract_lens_follows_a_key_added_to_a_request() -> None:
    # A reviewed PR's hunk: `.query({` is out of the hunk, `.get()` closes the chain
    as_reviewed = _hunk(
        "web/summaryApi.ts",
        "           sort_order: sortOrder,",
        "           offset: from,",
        "           limit: to - from,",
        "+          include_pending: true,",
        "         })",
        "         .get()",
        "         .json();",
    )
    lookup = _hunk("web/cache.ts", "   const hit = cache.get(key);", "+  ttl: 60,")
    query = _hunk(
        "web/summaryApi.ts",
        "       const data = await api",
        "         .url('/all-reports/')",
        "         .query({",
        "           limit: to - from,",
        "+          include_pending: true,",
        "         })",
    )
    python = _hunk(
        "svc/client.py",
        "     response = requests.get(",
        "         url,",
        "+        params={'include_pending': True},",
        "     )",
    )
    no_request = _hunk("web/config.ts", " export const options = {", "+  dense: true,", " };")
    no_key = _hunk("web/api.ts", "   return fetch(url)", "+    .then(parse);")
    prose = _hunk("docs/api.md", " Call `.query({`:", "+include_pending: true")

    assert _names(as_reviewed, ["web/summaryApi.ts"]) == ["data_contract"]
    assert _names(lookup, ["web/cache.ts"]) == []
    assert _names(query, ["web/summaryApi.ts"]) == ["data_contract"]
    assert _names(python, ["svc/client.py"]) == ["data_contract"]
    assert _names(no_request, ["web/config.ts"]) == []
    assert "data_contract" not in _names(no_key, ["web/api.ts"])
    assert _names(prose, ["docs/api.md"]) == []


def test_data_contract_checklist_reads_unchanged_and_flag_gated_readers() -> None:
    text = lens_prompt(
        select_lenses(
            _hunk("web/api.ts", "   api.query({", "+    include_pending: true,", "   })"),
            ["web/api.ts"],
            {},
        )
    )

    assert "(data_contract)" in text
    assert "Readers further down the same function" in text
    assert "Flag-gated and mode-gated branches" in text
    assert ".slice(1)" in text


def test_design_fit_lens_follows_new_helpers_and_direct_dom_writes() -> None:
    # Shaped after a reviewed PR in which every helper and the wrapper-marking effect was
    # judged correct while a shared helper, a CSS :has() selector, and a name-vs-value
    # mismatch went unmentioned.
    helper = _diff(
        "web/cssColors.ts",
        "export function readRootProperties(prefix: string): Map<string, string> {",
    )
    arrow = _diff(
        "web/cssColors.ts", "export const rgbChannels = (computed: string): number[][] =>"
    )
    private = _diff("web/Palette.tsx", "function readGradients(prefix: string): Gradient[] {")
    component = _diff(
        "web/ColorDoc.tsx",
        "export function ColorDoc({title, theme = 'light'}: ColorDocProps): ReactElement {",
    )
    dom_write = _diff("web/ColorDoc.tsx", "    wrapper?.setAttribute('data-color-doc', theme);")
    python = _diff("svc/colors.py", "def read_tokens(prefix: str) -> dict[str, str]:")

    assert _names(helper, ["web/cssColors.ts"]) == ["design_fit"]
    assert _names(arrow, ["web/cssColors.ts"]) == ["design_fit"]
    assert _names(private, ["web/Palette.tsx"]) == ["design_fit"]
    assert "design_fit" in _names(component, ["web/ColorDoc.tsx"])
    assert "design_fit" in _names(dom_write, ["web/ColorDoc.tsx"])
    assert _names(python, ["svc/colors.py"]) == ["design_fit"]


def test_design_fit_lens_skips_one_liners_nested_code_tests_and_styles() -> None:
    one_liner = _diff(
        "web/cssColors.ts", "export const toList = (items: string[]): string => items.join();"
    )
    nested = _diff("web/cssColors.ts", "  function inner(value: string) {")
    test = _diff("web/cssColors.test.ts", "function makeSheet(rules: string[]) {")
    style = _diff("web/ColorDoc.css", ".doc { color: red; }")
    prose = _diff("docs/helpers.md", "function readRootProperties(prefix) {")

    assert "design_fit" not in _names(one_liner, ["web/cssColors.ts"])
    assert "design_fit" not in _names(nested, ["web/cssColors.ts"])
    assert "design_fit" not in _names(test, ["web/cssColors.test.ts"])
    assert "design_fit" not in _names(style, ["web/ColorDoc.css"])
    assert "design_fit" not in _names(prose, ["docs/helpers.md"])


def test_design_fit_checklist_asks_reuse_necessity_and_drift() -> None:
    text = lens_prompt(
        select_lenses(
            _diff("web/cssColors.ts", "export function read(prefix: string) {"),
            ["web/cssColors.ts"],
            {},
        )
    )

    assert "(design_fit)" in text
    assert "Existing helper" in text
    assert "Machinery a native feature replaces" in text
    assert "One fact, two sources" in text
    assert ":has()" in text
    assert "detects gradients by value" in text
    assert "grep_repo" in text


def test_async_state_lens_follows_query_client_and_observer_calls() -> None:
    observer = _diff("web/pollers.ts", "const observer = new QueryObserver(client, options);")
    invalidate = _diff("web/report.ts", "qc.invalidateQueries({queryKey: ['report', id]});")
    registry_only = _diff("web/registry.ts", "const pollers = new Map<string, Poller>();")

    assert _names(observer, ["web/pollers.ts"]) == ["react_async_state"]
    assert _names(invalidate, ["web/report.ts"]) == ["react_async_state"]
    assert _names(registry_only, ["web/registry.ts"]) == []


def test_async_state_checklist_walks_unmount_background_completion_and_remount() -> None:
    text = lens_prompt(
        select_lenses(_diff("web/List.tsx", "useEffect(() => poll(id));"), ["web/List.tsx"], {})
    )

    assert "State that outlives the component" in text
    assert "it unmounts while the work is in flight" in text
    assert '"start once" or dedupe guard' in text


def test_test_quality_lens_follows_test_files_and_test_directories() -> None:
    cases = {
        "web/useTask.test.tsx": "expect(result.current.isInvalidated).toBe(true);",
        "web/Report.spec.ts": "it('loads', () => {});",
        "web/__tests__/report.ts": "server.use(reportStub);",
        "tests/test_flow.py": "assert result.status == 'completed'",
        "pkg/flow_test.py": "assert x",
        "tests/conftest.py": "def fixture(): ...",
    }
    for path, line in cases.items():
        assert "test_quality" in _names(_diff(path, line), [path]), path

    assert _names(_diff("web/testing.ts", "export const x = 1;"), ["web/testing.ts"]) == []
    assert _names(_diff("docs/tests/guide.md", "Run the tests."), ["docs/tests/guide.md"]) == []
    assert _names(_diff("web/latest.ts", "export const x = 1;"), ["web/latest.ts"]) == []


def test_test_quality_lens_follows_tests_a_unit_reads_as_related_context() -> None:
    source, test, story = "web/api.ts", "web/api.test.ts", "web/List.stories.tsx"
    diff = (
        _diff(source, "export const limit = 10;")
        + _diff(test, "await act(async () => { await load(); });")
        + _diff(story, "export const Pending = {args: {onClick: noop}};")
    )

    assert [lens.name for lens in select_lenses(diff, [source], {}, [test])] == ["test_quality"]
    assert [lens.name for lens in select_lenses(diff, [source], {}, [story])] == []
    assert [lens.name for lens in select_lenses(diff, [source], {})] == []


def test_test_quality_checklist_asks_for_outcome_assertions_and_real_fixtures() -> None:
    path = "web/useTask.test.tsx"
    lenses = select_lenses(_diff(path, "expect(invalidated).toBe(true);"), [path], {})
    text = lens_prompt(lenses)

    assert [lens.name for lens in lenses] == ["test_quality"]
    assert "Assertions prove the named outcome" in text
    assert "Fixtures model the claimed path" in text
    assert "Would it fail with the feature broken?" in text
    assert "The subject is observed, not only set up" in text
    assert "absence asserted across a window" in text


def test_transformation_checklist_sends_the_reviewer_to_unchanged_readers() -> None:
    text = lens_prompt(
        select_lenses(
            _diff("scripts/iconMigrate.ts", "edits.push(edit);"), ["scripts/iconMigrate.ts"], {}
        )
    )

    assert "grep_repo" in text
    assert "switch or case statements" in text
    assert "translated string" in text


def test_trust_boundary_checklist_composes_writable_paths_with_executors() -> None:
    text = lens_prompt(
        select_lenses(_diff("scripts/run.ts", "spawn(bin, args);"), ["scripts/run.ts"], {})
    )

    assert "(trust_boundary)" in text
    assert "Writable paths that reach execution" in text
    assert "Settings the sandbox keeps" in text
    assert "Sibling parity" in text


def test_access_gating_lens_follows_privilege_selectors_roles_and_decorators() -> None:
    cases = {
        "web/rbacUtils.ts": "export const canCreateTickets = check('tickets', 'create');",
        "web/Findings.tsx": "const hasDeleteAccess = useSelector(contextPermissions.canDelete);",
        "web/Toolbar.tsx": "if (user.roles.includes('auditor')) {",
        "web/Menu.tsx": "const visible = role === 'admin';",
        "web/guard.ts": "if (!isAuthorized) throw new ForbiddenError();",
        "web/client.ts": "if (response.status === 401) throw new UnauthorizedError();",
        "svc/views.py": "@permission_required('reports.delete')",
        "svc/policy.py": "if not request.user.has_perm('reports.view'):",
    }
    for path, line in cases.items():
        assert "access_gating" in _names(_diff(path, line), [path]), path


def test_access_gating_lens_leaves_sandbox_profiles_aria_roles_tests_and_prose() -> None:
    profile = _diff("scripts/profile.ts", "  permissions: {allow: [`Bash(${SCRIPT}/capture *)`]},")
    aria = _diff("web/Pill.tsx", '<span role="button" tabIndex={0} />')
    header = _diff("web/api.ts", "headers.Authorization = `Bearer ${token}`;")
    cancel = _diff("web/Dialog.tsx", "const cancelLabel = canceled ? 'Closed' : 'Cancel';")
    test = _diff("web/rbacUtils.test.ts", "expect(canCreateTickets(state)).toBe(true);")
    prose = _diff("docs/roles.md", "Call hasRole() before canDelete.")

    assert _names(profile, ["scripts/profile.ts"]) == ["trust_boundary"]
    for line in (
        "options.permissionMode = 'bypassPermissions';",
        "const agent = {dangerouslySkipPermissions: true};",
        "setPermissionMode(mode);",
        "tool_permissions = load_profile()",
    ):
        assert "access_gating" not in _names(_diff("scripts/agent.ts", line), ["scripts/agent.ts"])
    assert "access_gating" not in _names(aria, ["web/Pill.tsx"])
    assert "access_gating" not in _names(header, ["web/api.ts"])
    assert "access_gating" not in _names(cancel, ["web/Dialog.tsx"])
    assert "access_gating" not in _names(test, ["web/rbacUtils.test.ts"])
    assert _names(prose, ["docs/roles.md"]) == []


def test_access_gating_checklist_walks_users_doors_and_what_a_hidden_control_showed() -> None:
    path = "web/rbacUtils.ts"
    lenses = select_lenses(
        _diff(path, "export const canCreateTickets = check('tickets', 'create');"), [path], {}
    )
    text = lens_prompt(lenses)

    assert [lens.name for lens in lenses] == ["access_gating", "untested_behavior"]
    assert "(access_gating, untested_behavior)" in text
    assert "Who changes" in text
    assert "When the privilege is absent" in text
    assert "Every entry point" in text
    assert "a tab or route reached by URL" in text
    assert "gate that exists only in the user interface is a security finding" in text
    assert "Seeing against doing" in text
    assert "only place it is shown" in text
    assert "The state picks the privilege" in text
    assert "Tests per privilege" in text


def test_untested_behavior_lens_follows_added_decisions_but_not_declarations() -> None:
    cases = {
        "web/List.tsx": "{canMark && <Bookmark />}",
        "web/page.ts": "const size = request.cursor ? pageSize : firstPageSize;",
        "web/load.ts": "} catch (error) {",
        "web/Button.tsx": "<Button disabled={!hasCreateAccess} />",
        "web/name.ts": "const label = name ?? fallback;",
        "web/size.ts": "  ? pageSize",
        "svc/flow.py": "    if not rows:",
        "scripts/run.sh": "elif [ -z \"$TARGET\" ]; then",
    }
    for path, line in cases.items():
        assert "untested_behavior" in _names(_diff(path, line), [path]), path

    declaration = _diff("web/format.ts", "export const pad = (value: string) => value.trim();")
    optional = _diff("web/types.ts", "  label?: string;", "  pattern = /(?:a|b)+/;")
    remark = _diff(
        "web/load.ts",
        "// Use it if the list is empty.",
        "/* Retries stop while offline,",
        " * or else after the third failure. */",
        "import {when} from './case';",
    )
    note = _diff("svc/flow.py", "    # Skipped if the row is gone.")
    call = _diff("web/api.ts", "return fetch(url).then(parse);")
    test = _diff("web/List.test.tsx", "if (rows.length) expect(rows[0]).toBeVisible();")
    style = _diff("web/List.css", ".row { color: red; }")
    prose = _diff("docs/guide.md", "Use it if the list is empty.")

    assert "untested_behavior" not in _names(declaration, ["web/format.ts"])
    assert "untested_behavior" not in _names(optional, ["web/types.ts"])
    assert "untested_behavior" not in _names(remark, ["web/load.ts"])
    assert "untested_behavior" not in _names(note, ["svc/flow.py"])
    assert "untested_behavior" not in _names(call, ["web/api.ts"])
    assert "untested_behavior" not in _names(test, ["web/List.test.tsx"])
    assert "untested_behavior" not in _names(style, ["web/List.css"])
    assert _names(prose, ["docs/guide.md"]) == []


def test_untested_behavior_checklist_turns_an_untested_behavior_into_a_finding() -> None:
    path = "web/page.ts"
    lenses = select_lenses(_diff(path, "if (!request.cursor) return first();"), [path], {})
    text = lens_prompt(lenses)

    assert [lens.name for lens in lenses] == ["untested_behavior"]
    assert "List the behaviors" in text
    assert "error, fallback, and denial paths" in text
    assert "file beside each changed source" in text
    assert "opened covers nothing" in text
    assert "Would that test fail?" in text
    assert "missing_tests finding, severity low" in text
    assert "sentence in the summary or a note on a clean verdict" in text


def test_lenses_only_read_the_scoped_files() -> None:
    diff = _diff("web/List.tsx", "useEffect(() => load(), []);") + _diff(
        "web/format.ts", "export const x = 1;"
    )

    assert _names(diff, ["web/format.ts"]) == []
    assert _names(diff, ["web/format.ts"], {".claude/rules/comments.md": "..."}) == [
        "conventions"
    ]


def test_lens_prompt_carries_each_checklist_and_names_them() -> None:
    lenses = select_lenses(
        _diff("web/List.tsx", "useState(); <input onKeyDown={x} />"),
        ["web/List.tsx"],
        {"rule.md": "rule"},
    )
    text = lens_prompt(lenses)

    assert "(react_async_state, ui_interaction_a11y, conventions)" in text
    assert "Rejection paths" in text
    assert "event.button === 0" in text
    assert "narrating history" in text
    assert lens_prompt(()) == ""


def test_review_step_hands_selected_lenses_to_the_reviewer(tmp_path) -> None:
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    vcs.files["web/view.tsx"] += "const [range, setRange] = useState();\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text
        + _diff("web/view.tsx", "const [range, setRange] = useState();"),
        files=(*vcs.diff.files, ChangedFile(path="web/view.tsx", status="modified")),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="lenses")

    assert result.status == "completed"
    review_request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    assert "Specialist lenses for this scope (react_async_state)" in review_request.system
    output = next(
        event.payload["output"]
        for event in events.read("lenses")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert output["lenses"] == ["react_async_state"]


def test_review_step_reviews_a_changed_test_beside_its_source_with_test_quality(
    tmp_path,
) -> None:
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )
    test_line = "expect(result.current.isInvalidated).toBe(true);"
    vcs.files["web/view.test.tsx"] = f"{test_line}\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text + _diff("web/view.test.tsx", test_line),
        files=(*vcs.diff.files, ChangedFile(path="web/view.test.tsx", status="added")),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="related-tests")

    assert result.status == "completed"
    review_request = next(
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    )
    assert "name: test_quality" in review_request.system
    output = next(
        event.payload["output"]
        for event in events.read("related-tests")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert "test_quality" in output["lenses"]
