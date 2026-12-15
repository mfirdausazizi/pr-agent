"""Independent predictions on one frozen review plan, without provider or publication side effects."""

import json
from copy import copy
from dataclasses import dataclass, field

import yaml

from pr_agent.algo.chunk_runner import run_chunk_batch
from pr_agent.algo.markdown_span import _markdown_code_span
from pr_agent.algo.pr_processing import OUTPUT_BUFFER_TOKENS_HARD_THRESHOLD, OUTPUT_BUFFER_TOKENS_SOFT_THRESHOLD
from pr_agent.algo.review_merge import all_key_issues, merge_review_chunks
from pr_agent.algo.run_details import get_run_details, record_model_used
from pr_agent.algo.token_budget import AttemptTokenBudget, FallbackEligibleError, prepare_model_token_limits
from pr_agent.config_loader import get_settings
from pr_agent.log import get_logger


def resolve_ensemble_config(section: str) -> "ReviewEnsemble | None":
    settings = get_settings()
    value = settings.get(f"{section}.ensemble_models", settings.get("config.ensemble_models", []))
    if isinstance(value, str):
        value = value.split(",") if value.strip() else []
    if not isinstance(value, (list, tuple)):
        raise ValueError("ensemble_models must be a list or comma-separated model names")
    if not value:
        return None
    if len(value) != 2 or not all(isinstance(name, str) and name.strip() for name in value):
        raise ValueError("ensemble_models requires two distinct models")
    first, second = (name.strip() for name in value)
    if first == second:
        raise ValueError("ensemble_models requires two distinct models")
    for key in (f"{section}.ensemble_consolidator_model", "config.ensemble_consolidator_model"):
        consolidator = settings.get(key, "")
        if not isinstance(consolidator, str):
            raise ValueError("ensemble_consolidator_model must be a model name")
        if consolidator.strip():
            return ReviewEnsemble((first, second), consolidator.strip())
    return ReviewEnsemble((first, second), first)


def _member_finding(issue: dict, candidates: list[dict]) -> dict:
    if issue in candidates:
        return issue

    def identity(finding):
        # YAML literal prose (|) keeps one final newline that |- and plain scalars omit.
        result = finding.copy()
        for key in ("issue_header", "issue_content"):
            result[key] = result[key].removesuffix("\n")
        return result

    selected = identity(issue)
    for candidate in candidates:
        if identity(candidate) == selected:
            return candidate
    raise FallbackEligibleError("Consolidation changed finding identity")


@dataclass
class ReviewEnsemble:
    models: tuple[str, str]
    consolidator: str
    budgets: dict[str, AttemptTokenBudget] = field(default_factory=dict)
    # Index by scope, not completion order. Only validated answers count as participation.
    members: dict[int, list[str]] = field(default_factory=dict)
    consolidated: set[int] = field(default_factory=set)
    max_member_findings: int = 0
    dropped_findings: bool = False
    consolidation_budget: AttemptTokenBudget | None = None

    async def prepare(self, ai_handler, fit_prompt):
        candidates = []
        for model in self.models:
            try:
                await prepare_model_token_limits(ai_handler, model)
                variables, handler = fit_prompt(model)
                candidates.append((variables, handler))
            except Exception as error:
                get_logger().warning(f"Cannot budget ensemble member {model}: {type(error).__name__}")
        if not candidates:
            raise FallbackEligibleError("No ensemble member could fit the required review prompt")

        # Share the most restrictive ticket prefix and previous-findings policy. Recount this
        # exact prompt for each tokenizer before choosing the smallest remaining diff budget.
        variables, handler = min(candidates, key=lambda pair: len(pair[0].get("related_tickets", [])))
        if any(not candidate.get("previous_findings") for candidate, _ in candidates):
            variables = dict(variables, previous_findings="")

        def budget(model, inputs):
            return AttemptTokenBudget.for_prompt_attempt(
                model, handler.pr, inputs, handler.system, handler.user, ai_handler=ai_handler,
                output_token_reserve=getattr(ai_handler, "get_output_token_reserve", None),
            )

        def available(attempt):
            return attempt.available_tokens(OUTPUT_BUFFER_TOKENS_SOFT_THRESHOLD, preserve_minimum=True)

        self.budgets = {h.model: budget(h.model, variables) for _, h in candidates}
        smallest = min(self.budgets.values(), key=available)
        planner = copy(smallest.token_handler)
        if len(self.budgets) == 2:
            try:
                if self.consolidator not in self.budgets:
                    await prepare_model_token_limits(ai_handler, self.consolidator)
                self.consolidation_budget = budget(self.consolidator, dict(variables, ensemble_reviews="[]"))
                # Reserve two answers in the plan only. Actual JSON size is checked again before dispatch.
                answers = sum(b.resolve_output_reserve(OUTPUT_BUFFER_TOKENS_HARD_THRESHOLD, preserve_minimum=True)
                              for b in self.budgets.values())
                room = available(self.consolidation_budget) - answers
                if room > 0:
                    planner.prompt_tokens += max(0, available(smallest) - room)
            except Exception as error:
                get_logger().warning(f"Cannot budget ensemble consolidation: {type(error).__name__}")
        return smallest.model, variables, planner

    async def predict(self, index, diff, variables, ai_handler, parse):
        self.members[index] = []
        budget = next(iter(self.budgets.values()))
        inputs = dict(variables, diff=diff)
        system, user = budget.render_prompt_templates(inputs)

        async def complete(attempt, system, user):
            prompt = attempt.prepare_request(ai_handler, system, user)
            if prompt.input_tokens > attempt.input_token_limit(OUTPUT_BUFFER_TOKENS_HARD_THRESHOLD,
                                                              preserve_minimum=True):
                raise FallbackEligibleError("Complete ensemble request exceeds model input limit")
            raw, finish = await ai_handler.chat_completion(
                model=attempt.model, system=prompt.system_prompt, user=prompt.user_prompt,
                temperature=get_settings().config.temperature,
            )
            if finish == "length" or not raw or not raw.strip():
                raise FallbackEligibleError("Empty or truncated ensemble response")
            return raw, parse(raw)

        async def member(attempt):
            return await complete(attempt, system, user)

        results = await run_chunk_batch(self.budgets.values(), member)
        valid = []
        for model, result in zip(self.budgets, results, strict=True):
            if isinstance(result, Exception):
                get_logger().warning(f"Ensemble member {model} failed on chunk {index + 1}: {type(result).__name__}")
                continue
            self.members[index].append(model)
            valid.append(result)
        if not valid:
            raise FallbackEligibleError("No valid ensemble review for this chunk")
        for _, data in valid:
            self.max_member_findings = max(self.max_member_findings, len(data["review"]["key_issues_to_review"]))
        if len(valid) == 1:
            return valid[0][0]

        reviews = [data for _, data in valid]
        try:
            attempt = self.consolidation_budget
            if attempt is None:
                raise FallbackEligibleError("No consolidation budget")
            encoded = json.dumps(reviews, ensure_ascii=False)
            prompts = attempt.render_prompt_templates(dict(inputs, ensemble_reviews=encoded))
            if encoded not in prompts[1]:
                raise FallbackEligibleError("Review template omitted the consolidation inputs")
            raw, data = await complete(attempt, *prompts)
            candidates = [issue for review in reviews for issue in review["review"]["key_issues_to_review"]]
            issues = data["review"]["key_issues_to_review"]
            matched = [_member_finding(issue, candidates) for issue in issues]
            if matched != issues:
                data["review"]["key_issues_to_review"] = matched
                raw = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        except Exception as error:
            get_logger().warning(f"Ensemble consolidation failed on chunk {index + 1}: {type(error).__name__}")
            merged = merge_review_chunks(reviews, related_tickets=variables.get("related_tickets"))
            return yaml.safe_dump(merged, sort_keys=False, allow_unicode=True)
        if len(all_key_issues([data])) < len(all_key_issues(reviews)):
            self.dropped_findings = True
        self.consolidated.add(index)
        return raw

    @property
    def degraded(self) -> bool:
        return len(self.consolidated) != len(self.members)

    def allows_resolution(self, max_findings: int) -> bool:
        return not self.degraded and not self.dropped_findings and self.max_member_findings < max_findings

    def report(self) -> dict:
        return {
            "members": {model: sum(model in used for used in self.members.values()) for model in self.models},
            "consolidator": self.consolidator,
            "consolidated_chunks": len(self.consolidated),
            "total_chunks": len(self.members),
        }

    def record_participation(self) -> None:
        report = self.report()
        details = get_run_details()
        if details is not None:
            used = [model for model, count in report["members"].items() if count]
            if self.consolidated and self.consolidator not in used:
                used.append(self.consolidator)
            details.models_used = used
            for model in used:
                record_model_used(model, is_fallback=False)
        get_logger().info("Review ensemble participation", artifact=report)

    def summary(self) -> str:
        report = self.report()
        total = report["total_chunks"]
        label = "⚠️ **Incomplete ensemble**" if self.degraded else "**Ensemble**"
        counts = ", ".join(f"{_markdown_code_span(model)} {count}/{total}"
                           for model, count in report["members"].items())
        return (f"{label}: valid reviews {counts}; consolidated by {_markdown_code_span(self.consolidator)} "
                f"on {len(self.consolidated)}/{total} chunks.")
