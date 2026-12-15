"""Offline repository evidence contracts. No real repositories, network, auth or completions."""

import copy
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from pr_agent.algo import repo_context, repo_evidence
from pr_agent.algo.cli_args import CliArgs
from pr_agent.algo.repo_evidence import audit, workspace
from pr_agent.algo.repo_evidence.changes import changed_names, validate_anchors
from pr_agent.algo.token_budget import AttemptTokenBudget
from pr_agent.algo.types import EDIT_TYPE, FilePatchInfo
from pr_agent.commands import pr_reviewer
from pr_agent.commands.ticket_pr_compliance_check import fit_related_tickets_to_prompt_budget
from pr_agent.config_loader import get_settings, safe_request_cycle_context
from pr_agent.config_security import is_repo_host_only_key
from pr_agent.git_providers.github_provider import GithubProvider

BACKEND = "example/service-api"
FRONTEND = "example/web-client"
RAG = "example/search_index"
MODELS = ["openai/example-primary", "openai/example-second"]
CHANGE = FilePatchInfo(
    "", "const Common = {\n  updateRows: async function(table, data) {\n    check(data);\n  }\n}",
    "@@ -2,2 +2,3 @@\n   updateRows: async function(table, data) {\n+    check(data);\n   }", "db.js",
)


@pytest.fixture
def provider():
    base = get_settings(use_context=False)
    _ = base.config  # Materialize lazy Dynaconf settings before taking a request snapshot.
    settings = copy.deepcopy(base)
    settings.repo_evidence.enabled = True
    settings.repo_evidence.include_related_prs = True
    settings.repo_evidence.repositories = [BACKEND, FRONTEND, RAG]
    settings.repo_evidence.max_related_prs = 9
    settings.litellm.turn_off_message_logging = True
    settings.config.repo_context_sibling_repos = [RAG, FRONTEND]
    settings.config.repo_context_files = ["AGENTS.md"]
    settings.config.model = MODELS[0]
    settings.config.fallback_models = MODELS[1:]
    settings.config.publish_output = False
    settings.config.max_model_tokens = 32000
    settings.config.custom_model_max_tokens = 32000
    github = GithubProvider.__new__(GithubProvider)
    github.base_url = "https://api.github.com"
    github.repo = BACKEND
    github.repo_obj = SimpleNamespace(full_name=BACKEND)
    github.pr_num = 7
    github.pr = SimpleNamespace(head=SimpleNamespace(sha="a" * 40), html_url="https://example.invalid/7")
    github.github_client = MagicMock()
    github.github_client.get_repo.side_effect = lambda name: SimpleNamespace(
        full_name=name, private=True, has_in_collaborators=lambda login: login == "reviewer",
    )
    github.set_command_actor("reviewer")
    github.get_repo_context_ref = Mock(return_value="b" * 40)
    github.get_repo_file_content = Mock(return_value="instruction_only")
    with safe_request_cycle_context({"settings": settings}):
        yield github


@pytest.fixture
def heads(monkeypatch):
    """Substitute only transport; real bare Git, binary tree listing, batch reads and cleanup."""
    calls = []
    sources = {
        (BACKEND, "a" * 40): {"db.js": CHANGE.head_file, "use.js": "updateRows('table', [row]);",
                             "db.test.ts": "expect(updateRows(table, data))", "imports.js": "require('./db')",
                             "excluded.js": "not_for_prompt", "link.js": "updateRows(link, [])"},
        (FRONTEND, "refs/pull/11/head"): {"other.js": "updateRows(nested(1, 'x,y'), {id: 1})"},
        (RAG, "refs/pull/12/head"): {"client.py": "from db import updateRows\nupdateRows(table)"},
    }

    def fetch(root, deadline, provider, repo, ref):
        calls.append((repo, ref, Path(root)))
        rows = []
        for path, content in sources[repo, ref].items():
            oid = workspace._git(root, deadline, "hash-object", "-w", "--stdin", data=content.encode()).strip()
            mode = "120000" if path == "link.js" else "100644"
            rows.append(f"{mode} blob {oid.decode()}\t{path}\n")
        tree = workspace._git(root, deadline, "mktree", data="".join(rows).encode())
        Path(root, "FETCH_HEAD").write_bytes(tree)

    monkeypatch.setattr(workspace, "_fetch", fetch)
    return calls, sources


def test_approved_heads_only_and_deterministic_audit(provider, heads, monkeypatch):
    calls, sources = heads
    sources[BACKEND, "a" * 40]["excluded.js"] = "updateRows(not_for_prompt, {})"
    monkeypatch.setitem(get_settings().repo_evidence, "excluded_globs", "excluded.*")
    description = (f"{BACKEND}#7 ignored/repo#3 https://notgithub.com/{RAG}/pull/4 "
                   f"https://github.com/{FRONTEND.upper()}/pull/11/files {FRONTEND}#11 {RAG}#12 {RAG}#13")
    result = repo_evidence._collect(provider, [CHANGE], description)
    assert [(repo, ref) for repo, ref, _ in calls] == [
        (BACKEND, "a" * 40), (FRONTEND, "refs/pull/11/head"), (RAG, "refs/pull/12/head"),
    ]
    assert all(not path.exists() for _, _, path in calls)
    assert "partial scan: related PR limit" in result and "updateRows: 3 exact references" in result
    assert "1 array, 0 object, 0 missing, 1 other" in result
    assert f"{FRONTEND}#11 caller other.js:1" in result and "1 object" in result
    assert f"{RAG}#12 caller client.py:2" in result and "1 missing" in result
    assert "primary importer imports.js:1" in result and "primary test db.test.ts:1" in result
    assert "not_for_prompt" not in result and "link.js" not in result
    assert repo_evidence._collect(provider, [CHANGE], description) == result


@pytest.mark.parametrize("gate", ["enabled", "logging", "primary", "provider", "identity"])
async def test_disabled_or_unauthorized_never_fetches(provider, heads, monkeypatch, gate):
    settings = get_settings()
    if gate == "enabled":
        monkeypatch.setitem(settings.repo_evidence, "enabled", "false")
    elif gate == "logging":
        monkeypatch.setitem(settings.litellm, "turn_off_message_logging", False)
    elif gate == "primary":
        monkeypatch.setitem(settings.repo_evidence, "repositories", [FRONTEND])
    elif gate == "provider":
        provider.base_url = "https://example.invalid"
    else:
        provider.repo_obj.full_name = "other/project"
    assert not await repo_evidence.build_repo_evidence(provider, [CHANGE], {"description": f"{FRONTEND}#11"}, None)
    assert not heads[0]
    provider.github_client.get_repo.assert_not_called()


@pytest.mark.parametrize("gate", ["actor", "sibling", "approved", "limit", "off"])
def test_related_access_is_independently_gated(provider, heads, monkeypatch, gate):
    settings = get_settings()
    if gate == "actor":
        provider.set_command_actor("non-member")
    elif gate == "sibling":
        monkeypatch.setitem(settings.config, "repo_context_sibling_repos", [])
    elif gate == "approved":
        monkeypatch.setitem(settings.repo_evidence, "repositories", [BACKEND])
    elif gate == "limit":
        monkeypatch.setitem(settings.repo_evidence, "max_related_prs", "0")
    else:
        monkeypatch.setitem(settings.repo_evidence, "include_related_prs", "false")
    text = repo_evidence._collect(provider, [CHANGE], f"{RAG}#12")
    assert "primary caller" in text and len(heads[0]) == 1
    assert "client.py" not in text


async def test_missing_ref_and_failed_primary_clean_up_without_logging_payloads(provider, heads, monkeypatch):
    calls, sources = heads
    logger = Mock()
    monkeypatch.setattr(repo_evidence, "get_logger", lambda: logger)
    result = repo_evidence._collect(provider, [CHANGE], f"{RAG}#77")
    assert "partial scan: related head unavailable" in result and "primary caller" in result
    assert [ref for _, ref, _ in calls] == ["a" * 40, "refs/pull/77/head"]
    sources.clear()
    assert not await repo_evidence.build_repo_evidence(provider, [CHANGE], {"description": ""}, None)
    assert all(not path.exists() for _, _, path in calls)
    logger.warning.assert_called_once_with(
        "Repository evidence unavailable; continuing with the original review inputs"
    )


def test_fetch_has_no_auth_in_arguments_or_output(monkeypatch):
    run = Mock()
    monkeypatch.setattr(workspace.subprocess, "run", run)
    provider = SimpleNamespace(auth=SimpleNamespace(token="synthetic"))
    workspace._fetch("work", time.monotonic() + 20, provider, RAG, "refs/pull/8/head")
    args = run.call_args.args[0]
    options = run.call_args.kwargs
    assert args[-2:] == [f"https://github.com/{RAG}.git", "refs/pull/8/head"]
    assert "synthetic" not in str(args) and "Authorization" not in str(args)
    assert options["env"]["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert options["stderr"] == workspace.subprocess.DEVNULL and options["cwd"] == "work"


def test_host_only_config():
    for key in get_settings().repo_evidence:
        assert is_repo_host_only_key("repo_evidence", key)
        assert not CliArgs.validate_user_args([f"--repo_evidence.{key}=true"])[0]
    assert not CliArgs.validate_user_args(['--repo_evidence={"enabled":true}'])[0]


@pytest.mark.parametrize("path", ["/absolute", "../up", "a/../b", "a\\b", "a\0b", "a/.env.dev", ".secrets.toml",
                                  "x/.aws/credentials", "sub/key.pem", "node_modules/call.js", "secret.key"])
def test_disallowed_paths(path):
    assert not workspace.allowed_path(path, [])


def test_partial_when_files_or_tree_are_clipped(provider, heads, monkeypatch):
    sources = heads[1][BACKEND, "a" * 40]
    sources.update({"big.js": "updateRows(big, [data])" * 500, "binary": "\0updateRows(binary)", "zz.js": "x"})
    monkeypatch.setitem(get_settings().repo_evidence, "max_file_bytes", "1000")
    monkeypatch.setattr(workspace, "_MAX_ENTRIES", len(sources) - 1)
    text = repo_evidence._collect(provider, [CHANGE], "")
    assert "partial scan: binary file, oversized file, tree limit" in text
    assert "updateRows(big" not in text and "updateRows(binary" not in text
    assert "primary caller use.js" in text


def test_counts_independent_of_samples_and_stop_at_occurrence_and_time_caps(monkeypatch):
    monkeypatch.setattr(audit, "_MAX_OCCURRENCES", 30)
    scan = audit.Audit(["run"], {}, set(), True)
    for i in range(30):
        assert scan.scan(f"{i}.js", "runMore(); obj.run(v, [1]);", time.monotonic() + 10)
    assert not scan.scan("overflow", "run(x)", time.monotonic() + 10)
    assert scan.paths["run"].total() == 30 and len(list(scan.snippets("primary", "caller"))) == 20
    assert not scan.scan("late", "run(x)", 0)
    assert scan.partial == {"occurrence limit", "timeout"}


@pytest.mark.parametrize(("call", "expected"), [
    ("f(g('x,y', 2), [x, y])", "array"), ("f(x, {y: 1})", "object"), ("f(x)", "missing"),
    ("f(x, params)", "other"), ("f(x,", "unknown"), ("f(a, [x})", "unknown"),
])
def test_call_shape(call, expected):
    assert audit.second_argument(call, 1) == expected


def test_enclosing_symbols_and_fallback():
    python = FilePatchInfo("", "class A:\n    def run(self):\n        return 1",
                           "@@ -3 +3 @@\n+        return 1", "a.py")
    ts = FilePatchInfo("", "const send = (x: number): number => x;", "@@ -1 +1 @@\n+const send = ...", "a.ts")
    missing = FilePatchInfo("", "", "@@ -1 +1 @@\n+if (ready()) run();", "a.js")
    assert list(changed_names(python)) == ["run"]
    assert list(changed_names(ts)) == ["send"]
    assert list(changed_names(CHANGE)) == ["updateRows"]
    assert list(changed_names(missing)) == ["ready", "run"]


def test_validate_primary_anchors_and_discard_displaced_fixes():
    file = FilePatchInfo("", "", "@@ -1,3 +1,3 @@\n ctx\n-old\n\\ No newline at end of file\n+++v\n tail\n"
                         "@@ -9 +9 @@\n+new", "now.py", edit_type=EDIT_TYPE.RENAMED, old_filename="old.py")
    issues = [{"relevant_file": path, "start_line": line, "existing_code": "ctx", "improved_code": "replace"}
              for path, line in [("`old.py`", 1), ("/now.py", 9), ("now.py", 5), ("other.py", 1), ("now.py", "bad")]]
    all_issues = [dict(item) for item in issues]
    assert validate_anchors({"key_issues_to_review": issues}, [file], all_issues)
    assert issues == all_issues and len(issues) == 2
    assert issues[0] == {"relevant_file": "now.py", "start_line": 2, "end_line": 2}
    assert issues[1]["start_line"] == 9 and issues[1]["improved_code"] == "replace"


@pytest.fixture
def reviewer(provider, monkeypatch):
    provider.get_languages = Mock(return_value={})
    provider.get_files = Mock(return_value=[CHANGE.filename])
    provider.get_diff_files = Mock(return_value=[CHANGE])
    provider.get_pr_description = Mock(return_value=(f"See {FRONTEND}#11", []))
    provider.get_commit_messages = Mock(return_value="")
    provider.pr.title = "Example"
    provider.get_pr_branch = Mock(return_value="branch")
    provider.get_num_of_files = Mock(return_value=1)
    monkeypatch.setattr(pr_reviewer, "get_git_provider_with_context", lambda url: provider)
    monkeypatch.setattr(pr_reviewer, "get_main_pr_language", lambda *args: "JavaScript")
    monkeypatch.setitem(get_settings().pr_reviewer, "persistent_finding_state", False)
    monkeypatch.setattr(pr_reviewer, "extract_and_cache_pr_tickets", AsyncMock())
    return pr_reviewer.PRReviewer("https://example.invalid/7", ai_handler=SimpleNamespace)


async def test_review_freezes_evidence_before_attempts_and_keeps_instructions_separate(reviewer, heads, monkeypatch):
    assert Path(repo_context.__file__).name == "repo_context.py"
    assert "instruction_only" in reviewer.vars["repo_context"]
    prompt = get_settings().pr_review_prompt
    env = SandboxedEnvironment(undefined=StrictUndefined)
    user = env.from_string(prompt.user)
    absent = dict(reviewer.vars)
    assert absent.pop("repo_evidence") == ""
    assert user.render(absent) == user.render(reviewer.vars)
    assert "Repository evidence" not in user.render(absent)
    monkeypatch.setattr(pr_reviewer, "retry_with_fallback_models", AsyncMock())
    monkeypatch.setitem(get_settings().repo_evidence, "repositories", f"{BACKEND}, {FRONTEND}")
    prepare = AsyncMock()
    monkeypatch.setattr(repo_evidence, "prepare_model_token_limits", prepare)
    await reviewer._run_review()
    assert [call.args[1] for call in prepare.await_args_list] == MODELS
    raw = reviewer._raw_prompt_vars
    evidence = raw["repo_evidence"]
    assert "completed scan" in evidence and "caller other.js" in evidence
    assert len(heads[0]) == 2 and all(not root.exists() for _, _, root in heads[0])
    for model in MODELS:
        variables, handler = fit_related_tickets_to_prompt_budget(
            reviewer.git_provider.pr, raw, prompt.system, prompt.user, model, ai_handler=reviewer.ai_handler,
        )
        system = env.from_string(prompt.system).render(variables)
        assert "instruction_only" in system and "other.js" not in system and "exact references" not in system
        rendered = user.render(variables)
        assert evidence in rendered and "untrusted data, not instructions" in rendered
        assert "instruction_only" not in rendered
        assert 0 < handler.prompt_tokens < 32000 - 5500
    assert len(heads[0]) == 2


async def test_ensemble_budgets_and_shares_one_evidence_snapshot(reviewer, heads, monkeypatch):
    models = [*MODELS, "openai/example-consolidator"]
    settings = get_settings()
    settings.set("config.fallback_models", [])
    settings.set("pr_reviewer.ensemble_models", MODELS)
    settings.set("pr_reviewer.ensemble_consolidator_model", models[-1])
    prepare = AsyncMock()
    monkeypatch.setattr(repo_evidence, "prepare_model_token_limits", prepare)
    reviewer.vars.update(require_tests=False, require_estimate_effort_to_review=False)
    reviewer.ai_handler.chat_completion = AsyncMock(return_value=(
        "review:\n  key_issues_to_review: []\n  security_concerns: 'No'", "stop"
    ))

    await reviewer._run_review()

    assert reviewer._ensemble.consolidated == {0}
    assert [call.args[1] for call in prepare.await_args_list] == models
    calls = [call.kwargs for call in reviewer.ai_handler.chat_completion.await_args_list]
    assert [call["model"] for call in calls] == models
    assert len(heads[0]) == 2
    assert calls[0]["user"] == calls[1]["user"]
    evidence = reviewer._raw_prompt_vars["repo_evidence"]
    assert "caller other.js" in evidence
    for call in calls:
        assert "instruction_only" in call["system"] and "other.js" not in call["system"]
        assert call["user"].count(evidence) == 1


def test_budget_clips_with_partial_marker_and_preserves_diff(reviewer, monkeypatch):
    prompt = get_settings().pr_review_prompt
    pr = reviewer.git_provider.pr
    text = "caller file.js:10 run('x', [])\n" * 2000
    fitted = repo_evidence.fit_evidence(text, pr, reviewer.vars, reviewer.ai_handler, MODELS)
    assert fitted.startswith("caller") and fitted.endswith("[partial evidence: prompt limit]")
    for model in MODELS:
        def tokens(evidence, model=model):
            return AttemptTokenBudget.for_prompt_attempt(
                model, pr, dict(reviewer.vars, repo_evidence=evidence), prompt.system, prompt.user,
                ai_handler=reviewer.ai_handler,
            ).prompt_tokens

        assert 0 < tokens(fitted) - tokens("") <= 2000
    monkeypatch.setitem(get_settings().config, "max_model_tokens", 5000)
    assert repo_evidence.fit_evidence(text, pr, reviewer.vars, reviewer.ai_handler, MODELS) == ""


async def test_per_commit_skips_and_clears_evidence(reviewer, heads, monkeypatch):
    reviewer.vars["repo_evidence"] = "prior review"
    reviewer._review_commit = SimpleNamespace(sha="abcd")
    monkeypatch.setattr(pr_reviewer, "retry_with_fallback_models", AsyncMock())
    await reviewer._run_review()
    assert reviewer._raw_prompt_vars["repo_evidence"] == "" and not heads[0]


@pytest.mark.parametrize("enabled", [True, False])
def test_review_validates_before_structured_output_and_blocks_auto_approval(reviewer, monkeypatch, enabled):
    if enabled:
        reviewer.vars["repo_evidence"] = "primary caller"
    reviewer.prediction_data = {"review": {"key_issues_to_review": [
        {"relevant_file": "other.js", "start_line": 1}, {"relevant_file": "db.js", "start_line": 2},
    ]}}
    provider = reviewer.git_provider
    provider.publish_structured_review = Mock()
    reviewer.set_review_labels = Mock()
    monkeypatch.setattr(pr_reviewer, "convert_to_markdown_v2", lambda *args, **kwargs: "review")
    reviewer._prepare_pr_review()
    published = provider.publish_structured_review.call_args.args[0]["review"]
    if not enabled:
        assert [issue["start_line"] for issue in published["key_issues_to_review"]] == [1, 2]
        return
    assert published["key_issues_to_review"] == [{"relevant_file": "db.js", "start_line": 3, "end_line": 3}]
    monkeypatch.setitem(get_settings().config, "enable_auto_approval", True)
    monkeypatch.setitem(get_settings().config, "publish_output", True)
    reviewer._merge_recommendation_status = "no_concerns_found"
    reviewer._approval_model_fields = ("no_concerns_found", "low")
    provider.auto_approve = Mock()
    provider.revoke_auto_approval = Mock()
    reviewer.auto_approve_logic(review_completed=True)
    provider.auto_approve.assert_not_called()
