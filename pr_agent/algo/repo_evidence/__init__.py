"""Optional source evidence, separate from repository instruction loading."""

import asyncio
import re
from itertools import islice, zip_longest

from pr_agent.algo.pr_processing import OUTPUT_BUFFER_TOKENS_SOFT_THRESHOLD, _get_all_models
from pr_agent.algo.repo_evidence.audit import Audit, seeds
from pr_agent.algo.repo_evidence.workspace import approved_repos, related_heads, scan_head
from pr_agent.algo.setting_utils import _as_bool_setting, normalize_setting_list
from pr_agent.algo.token_budget import AttemptTokenBudget, prepare_model_token_limits
from pr_agent.config_loader import get_settings
from pr_agent.log import get_logger


def _collect(provider, files, description):
    settings = get_settings()
    identity = provider.get_pr_identity()
    repo = identity["repo"].lower()
    allowed = approved_repos(normalize_setting_list(settings.repo_evidence.repositories, split_commas=True))
    if (identity["provider"] != "github" or repo not in allowed or provider.base_url != "https://api.github.com"
            or provider.repo_obj.full_name.lower() != repo):
        return ""
    sha = identity["head_sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        return ""
    excluded = normalize_setting_list(settings.repo_evidence.excluded_globs)
    if len(excluded) > 100 or any(not isinstance(g, str) or len(g) > 256 for g in excluded):
        return ""
    max_bytes = min(200_000, int(str(settings.repo_evidence.max_file_bytes)))
    if max_bytes <= 0:
        return ""
    partial = set()
    names, modules = seeds(files, excluded, max_bytes, partial)
    if not modules:
        return ""
    primary = Audit(names, modules, partial, primary=True)
    scan_head(provider, repo, sha, excluded, max_bytes, primary)
    audits = {"primary": primary}
    if _as_bool_setting(settings.repo_evidence.include_related_prs):
        limit = int(str(settings.repo_evidence.max_related_prs))
        current = (repo, int(identity["number"]))
        for sibling, number in related_heads(description, allowed, current, limit, partial):
            try:
                # This also checks resolved ownership, transfers and the command actor's read access.
                if provider.get_sibling_repo(sibling) is None:
                    partial.add("related access unavailable")
                    continue
                audit = Audit(names, modules, partial, primary=False)
                scan_head(provider, sibling, f"refs/pull/{number}/head", excluded, max_bytes, audit)
                audits[f"{sibling}#{number}"] = audit
            except Exception:
                partial.add("related head unavailable")

    status = "partial scan: " + ", ".join(sorted(partial)) if partial else "completed scan"
    lines = [status + " (eligible tracked files only; lexical matches, sampled excerpts)"]
    for label, audit in audits.items():
        lines.extend(audit.render(label))
    # Interleave repositories so a busy primary doesn't displace every related caller.
    groups = zip_longest(*(audit.snippets(label, kind) for kind in ("caller", "test", "importer", "reference")
                           for label, audit in audits.items()))
    lines.extend(islice((line for group in groups for line in group if line), 20))
    return "\n".join(lines)


def fit_evidence(text, pr, variables, ai_handler, models):
    """Freeze one input that fits the configured attempts before diff preparation."""
    prompt = get_settings().pr_review_prompt
    for model in models:
        budget = AttemptTokenBudget.for_prompt_attempt(
            model, pr, dict(variables, repo_evidence=""), prompt.system, prompt.user, ai_handler=ai_handler,
            output_token_reserve=getattr(ai_handler, "get_output_token_reserve", None),
        )
        available = budget.available_tokens(OUTPUT_BUFFER_TOKENS_SOFT_THRESHOLD, preserve_minimum=True)
        allowance = min(2000, int(0.15 * budget.context_window), available - 4000)
        if allowance <= 0:
            return ""
        text = budget.fit_prompt_variable(
            variables, "repo_evidence", text, ai_handler=ai_handler,
            default_output_tokens=OUTPUT_BUFFER_TOKENS_SOFT_THRESHOLD, preserve_minimum=True,
            additional_input_reserve=available - allowance, truncation_marker="\n[partial evidence: prompt limit]",
        ).optional_text
    return text


async def build_repo_evidence(provider, files, variables, ai_handler, *, ensemble=None):
    settings = get_settings()
    if not (_as_bool_setting(settings.get("repo_evidence.enabled"))
            and _as_bool_setting(settings.get("litellm.turn_off_message_logging"))):
        return ""
    try:
        text = await asyncio.to_thread(_collect, provider, files, variables["description"] or "")
        if text:
            attempts = (*ensemble.models, ensemble.consolidator) if ensemble else _get_all_models()
            models = tuple(dict.fromkeys(attempts))
            for model in models:
                await prepare_model_token_limits(ai_handler, model)
            return await asyncio.to_thread(fit_evidence, text, provider.pr, variables, ai_handler, models)
    except Exception:
        # Provider exceptions and subprocess output may include credentials or source.
        get_logger().warning("Repository evidence unavailable; continuing with the original review inputs")
    return ""
