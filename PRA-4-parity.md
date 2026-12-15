# GitHub App webhook and incremental review parity

This is an **offline migration example** for v0.51.0 (`e34269a5`), not a deployment inventory.
All model names are placeholders. No credentials, repository overrides, service identifiers or private
review examples are needed. The profile below is a proposal, not a change to packaged defaults.

## What changed

- Scope incremental GitHub reviews to files still in the pull request. A commit can include paths that
  disappeared in a later commit or during a rebase. Match current names and rename sources, keep
  commit-relative information for direct matches, and skip diff generation when the subset is empty.
  The provider still lists the PR files for the reviewer's initial existence check, so an eligible empty
  incremental run can report “Incremental Review Skipped” when output is enabled. On cache miss this
  requires a complete file listing and revision check. Incomplete listings, including ones exceeding
  GitHub's file-list limit, fail rather than masquerading as an empty review.
- Use the reviewed head when available. A commit pushed while review is running can predate the comment
  that reports the result. GitHub review comments carry a hidden `reviewed_head_sha` trailer compatible
  with older reviews, before any final finding state. Only a matching commit in the current list anchors
  the range. Missing, oversized or stale markers fall back to the existing committer-time comparison
  (author time if absent). This does not impose ordering across workers.

No extra retry, command scheduler, settings loader, prediction pipeline or source-context engine was added.

## Settings migration

These are existing behaviors exercised on this branch, not new defaults. Defaults come from
[configuration.toml](pr_agent/settings/configuration.toml) and the
[automatic command profiles](pr_agent/servers/utils.py). Keys in each table are relative to its section
unless qualified. Ignored means the old behavior has no consumer, even if a loader accepts the key.

### GitHub App

| Key | v0.51 default | Decision |
|---|---|---|
| `handle_pr_actions` | opened, reopened, ready_for_review | Retain for non-drafts. |
| `pr_commands` | Standard profile if absent | Explicitly describe without a final update, then review once. An empty list disables the profile. |
| `pr_description.final_update_message` | true | Override only on automatic describe, not manual describe. |
| `handle_push_trigger` | false | Enable synchronize events. |
| `push_commands` | describe, review | Replace with incremental review only. |
| `push_trigger_wait_for_initial_review` | absent | Drop inert legacy key. No initial wait or scheduled review. |
| `push_trigger_pending_tasks_backlog` | true | Keep one waiting delegate per PR per worker. |
| `push_trigger_pending_tasks_ttl` | 300 seconds | Retain idle retention, not a delay timer. |
| `push_trigger_ignore_bot_commits` | true | Retain. |
| `push_trigger_ignore_merge_commits` | true | Retain base-only merge detection. |
| `review_commands` | empty | No submitted-review automation. Manual issue comments are separate. |
| `webhook_delivery_deduplication` | false | Leave off. Optional worker-local delivery caching is distinct from command deduplication. |
| `github.api_retries` | 0 | Keep upstream's bounded initial lookup retry, not two retry layers. |
| `github.publish_as_check_run` | false | Keep comment anchors. Check required names separately before enabling checks. |

Imports moved from `pr_agent.tools` to `pr_agent.commands`. See the [registry](pr_agent/agent/command_registry.py).
`/review` and `/review_pr` run `PRReviewer`; `/describe` and `/describe_pr` run `PRDescription`.
`/improve` and `/improve_code` now run `PRReviewer`, not a separate suggestions class.
Automatic lists merge distinct arguments into the first review entry. Remove redundant aliases and their
obsolete flags. Manual aliases carry a notice. `/auto_review` and `/answer` no longer dispatch;
`/help_docs` is disabled. Optional GitHub check names are **PR Agent - Describe** and
**PR Agent - Review**, including aliases. There is no separate **PR Agent - Improve** check.

### Reviewer

| Key | v0.51 default | Decision |
|---|---|---|
| `minimal_commits_for_incremental_review` | 0 | Set 3. |
| `minimal_minutes_for_incremental_review` | 0 | Set 30. Age is measured from the last seen commit's author timestamp. |
| `require_all_thresholds_for_incremental_review` | false | Retain OR. Manual plain review bypasses both thresholds. |
| `num_max_findings` | 6 | Set 2 as a prompt target, not a hard output cap. |
| `extra_instructions` | empty | Require concrete P0/P1 evidence below. |
| `publish_output_no_suggestions` | true | Retain a visible clean result policy; transport stays off here. |
| `require_security_review` | true | Retain the security section. |
| `require_tests_review` | true | Disable auxiliary section. |
| `require_estimate_effort_to_review` | true | Disable effort section and generated effort label. |
| `require_can_be_split_review` | false | Retain false. |
| `require_score_review` | false | Retain false. |
| `require_ticket_analysis_review` | true | Disable ticket extraction. |
| `persistent_comment` | true | Keep a regular summary; incremental comments are distinct. |
| `inline_key_issues` | true | Disable to keep findings in the summary. |
| `persistent_finding_state` | true | Disable previous findings in this comparison; independent of incremental anchoring. |
| `show_previous_findings_summary` | true | Disable lifecycle summary. |
| `enable_risk_checks` | true | Disable deterministic path notices to isolate the reviewer signal. Security review remains on. |
| `enable_review_coverage_footer` | true | Keep warnings for omitted or clipped files, even when clean. |
| `enable_large_pr_chunking` | false | Retain; avoid changing call counts and finding limits. |
| `per_commit_review` | false | Retain; not threshold-based incremental mode. |
| `require_merge_recommendation` | false | Keep off. |
| `publish_merge_recommendation_status` | false | Keep off. |

### Host, model and legacy settings

| Key | v0.51 default | Decision |
|---|---|---|
| `config.git_provider` | github | Retain. |
| `config.publish_output`, `config.publish_output_progress` | true, true | Disable for replay. Also stub external I/O and reactions. |
| `config.enable_auto_approval` | false | Pin false on host. |
| `config.model`, `config.fallback_models` | gpt-6.1-sol, [gpt-6-luna] | Retain provider-qualified names. Fallback is sequential, not an ensemble. |
| `config.reasoning_effort` | medium | Set explicitly. |
| `config.additional_reasoning_effort_models` | empty | Register unknown aliases only if the endpoint supports the parameter. |
| `openai.api_base` | host supplied | Configure the endpoint separately, not in a repository. |
| `config.max_model_tokens` | 256000 | Do not inherit this automatically. 32000 is a legacy default and test cap, not a measured limit. |
| `config.custom_model_max_tokens` | -1 | A positive verified input limit is needed if alias metadata is missing. The example is synthetic. |
| `ensemble_models`, `ensemble_consolidator_model` in config, reviewer or suggestions | absent | Fork-only, no independent predictions or consolidation here. |
| `pr_code_suggestions.focus_only_on_problems` | absent | Ignored. Use review instructions, not an equivalent filter. |
| `pr_code_suggestions.suggestions_score_threshold` | absent | Ignored. Finding confidence is not the old suggestion score. |
| `pr_code_suggestions.max_history_len` | absent | Ignored. Not persistent finding state. |
| `pr_code_suggestions.publish_output_no_suggestions` | absent | Ignored. No separate silent suggestion run. |
| `pr_code_suggestions.persistent_comment` | absent | Ignored. Reviewer persistence is separate. |
| `pr_code_suggestions.commitable_code_suggestions` | renamed, false | Use `committable_code_suggestions`; old spelling deprecated. |
| `pr_code_suggestions.extra_instructions` | empty | Retain empty. Distinct instructions are appended to the review. |
| `repo_context.enabled`, `include_related_prs`, `max_related_prs`, `cross_repos` | absent | Fork-only. Instruction files do not replace source evidence or related heads. |
| `repo_context.fallback_to_diff_only`, `max_context_snippets`, `max_file_bytes`, `excluded_globs` | absent | Fork-only. No translation to instruction-file controls. |

[Token budgeting](pr_agent/algo/token_budget.py) caps an already resolved limit. A cap alone does not
resolve an unknown model. Before using a real route, verify both effective settings, provider capacity
and the resulting input budget per model. Allow for prompt and output reserves. Checking request
arguments offline does not establish endpoint acceptance or model quality.

## Offline example

Typed service overrides, **not** a repository settings file. Use uppercase `SECTION__KEY` environment
names with JSON lists, lowercase booleans, decimal integers and literal text. The service environment
is replayed after repository settings. Command arguments are a separate layer.

```toml
[config]
git_provider = "github"
publish_output = false
publish_output_progress = false
enable_auto_approval = false
model = "openai/example-primary"
fallback_models = ["openai/example-fallback"]
reasoning_effort = "medium"
additional_reasoning_effort_models = ["openai/example-primary", "openai/example-fallback"]
max_model_tokens = 32000
custom_model_max_tokens = 32000

[github]
api_retries = 0
publish_as_check_run = false

[github_app]
handle_pr_actions = ["opened", "reopened", "ready_for_review"]
pr_commands = ["/describe --pr_description.final_update_message=false", "/review"]
handle_push_trigger = true
push_commands = ["/review -i"]
push_trigger_pending_tasks_backlog = true
push_trigger_pending_tasks_ttl = 300
push_trigger_ignore_bot_commits = true
push_trigger_ignore_merge_commits = true

[pr_reviewer]
require_all_thresholds_for_incremental_review = false
minimal_commits_for_incremental_review = 3
minimal_minutes_for_incremental_review = 30
num_max_findings = 2
publish_output_no_suggestions = true
require_security_review = true
require_tests_review = false
require_estimate_effort_to_review = false
require_can_be_split_review = false
require_score_review = false
require_ticket_analysis_review = false
persistent_comment = true
inline_key_issues = false
persistent_finding_state = false
show_previous_findings_summary = false
enable_risk_checks = false
enable_review_coverage_footer = true
enable_large_pr_chunking = false
per_commit_review = false
require_merge_recommendation = false
publish_merge_recommendation_status = false
extra_instructions = """
Report at most two high-confidence merge blockers introduced by this PR.
P0: security or tenant isolation bypass, data loss or corruption, outage, or irreversible migration failure.
P1: deterministic correctness, compatibility or reliability regression on a realistic supported path.
For each finding identify the changed code, concrete trigger, material impact and corrective direction.
For performance require a changed operation with a concrete production-scale trigger and material impact.
Omit style, naming, readability, generic maintainability, speculative optimization, optional hardening,
test-shape preferences and cosmetic refactors. If no P0/P1 is evidenced, return no findings.
"""

[pr_code_suggestions]
committable_code_suggestions = false
extra_instructions = ""
```

## Verification boundaries

- [Event replay](tests/unittest/test_github_webhook_parity.py) starts at the decoded handler. It exercises
  settings, provider lookup, argument parsing and command selection, not HTTP signatures or live commands.
  Open, reopen and ready select describe then one review. A manual comment selects full review.
  Synchronize selects only `-i`. Both automatic lists deliberately include an improve alias.
  A simulated repository override cannot replace the reviewer values pinned in the environment.
- [Initial lookup](tests/unittest/test_github_pr_lookup_retry.py): a wrapped disconnect then 502 then
  success costs three attempts with waits of 1 and 2 seconds. Four 502s exhaust after 1/2/4 seconds;
  403 gets no retry. Failed automatic dispatch reports failure before commands, not a failed HTTP
  acknowledgment or a published review. Manual lookup does not use that automatic skip handler.
  No retries of commands or writes are added.
- [Thresholds](tests/unittest/test_github_incremental_default.py): 2 commits at 29 minutes skip;
  3 at 29 and 1 at 30 pass. [Push slots](tests/unittest/test_push_trigger_slot.py) bound concurrent
  work locally, not across workers. Skipped events are not timers. A final push can require manual review.
- [Range and file tests](tests/unittest/test_github_provider_incremental.py) cover rapid pushes, renames,
  exclusions, pagination and rebases. Without a usable baseline or complete commit list, review can
  fall back to full scope.
- [Settings tests](tests/unittest/test_apply_repo_settings_security.py) check unlink and descriptor
  closure on success and validation failure.
- In a separate offline check, a synthetic prediction with `key_issues_to_review: []` and
  `security_concerns: "No"` rendered “No major issues detected” and “No security concerns identified”.
  This checks [review formatting](pr_agent/commands/pr_reviewer.py), not model compliance.

Run from a credential-free checkout with locked dependencies. For a container replay, use the current
working files including new tests, verify imports resolve there, and disable networking.

```bash
PYTHONPATH=. uv run pytest -q tests/unittest
```
