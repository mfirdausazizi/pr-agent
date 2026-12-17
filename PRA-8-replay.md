# PRA-8 B+D — offline replay controls and pre-registration

**Synthetic preparation only. Zero historical pairs scored.** These controls check the replay plumbing, not model quality,
production behavior or equivalence. No authorization for private inputs, live calls, publication, deployment or promotion.

## Reproduce from the checkout root

```bash
# Standalone synthetic controls at local committed HEAD (minimal settings, marked unit-only)
bash tests/replay/run.sh

# After integration with A's profiles and validator; both paths required together
bash tests/replay/run.sh tests/replay/profiles/candidate.toml tests/replay/profiles/baseline.toml

# For an already prepared local integration tree, set its full 40-hex tree ID explicitly:
PRA8_CANDIDATE_TREE="$reviewed_tree" bash tests/replay/run.sh \
    tests/replay/profiles/candidate.toml tests/replay/profiles/baseline.toml
```

The runner logs the selected candidate object and pinned fork. It never uses unstaged product edits or resolves
remote refs. The override must be an existing local tree, not a commit, branch or abbreviated hash. Harness and
profile files come from the working directory, **not** the selected product tree; record their hashes separately.

[Runner](tests/replay/run.sh) streams pinned `pr_agent/` plus the current [fixture](tests/replay/pra8.py),
[shared runner](tests/replay/shadow_runner.py) and [tests](tests/unittest/test_pra8_replay.py) to separate, disposable `--network none` containers. No mounts or pulls.
It uses the pre-synced `pra3-test:e34269a5` image (ID `sha256:e23a44069b82e284ff03f6d815cf9507a446c68370a38b202cefa262ddd40feb`),
not its source tree. Python 3.14.10; bundled tokenizer cache. The fork's unused `retry.api.retry_call` import is a
fail-on-use mock. This shared test environment is **not** the fork's dependency set or a serving image.

- Initial candidate tested here `6522ae89ef02c3a9a011d87d8babadc202f31192`: one ensemble review. Fork reference
  `c92c111620a677c7d378dd802507332114d1fa04`: ensemble review plus separate suggestions on open. PRA-2 saw
  `6b652829` serving, not this reference. Re-identify both serving and proposed builds before any real comparison.
- Explicit mode uses A's `profile_settings` (including `load_profile`) and verifies `effective_snapshot` in request scope. It rejects the wrong arm,
  unknown digest, settings drift and wrong ensemble. Unit mode is not a profile substitute. Both exercise 32,000-token
  caps and medium settings with Claude Opus 5.5 + GPT-6.3 Astra, Claude consolidating. Calls stop at scripted handlers;
  this does not verify proxy routing, capacity, actual effort or billing.
- The runner requires four distinct matching event SHA-256 fingerprints and run/skip decisions, plus successful tests
  on **both** sides. Profile fingerprints are arm-specific. A matching case hash covers the synthetic event, not outputs.
  Only test fixtures are accepted; there is no historical data importer or live execution switch.

| Frozen input (UTC) | Required observation per arm |
| --- | --- |
| Open, full base → head | Two members, one consolidation, one rendered review; fork also generates twice, deduplicates and reflects once, retaining the score-8 suggestion. |
| Push, 2 commits / 29 min | Real threshold rejects; zero evidence fetches, completions or artifact. Not a clean review. |
| Push, 3 / 29 and 1 / 30 | Each passes by one threshold alone; previous head → event head, first new SHA in review, no suggestions. |
| Missing primary or sibling | Reject even when the reviewer still renders a finding. Candidate evidence is empty or explicitly partial, respectively. |
| Wrong primary head, future input, foreign anchor or member timeout | Reject; no valid pair emitted. |
| Sibling revision label differs from the sealed fixture | The harness rejects the manifest; this does not test reviewer-side commit pinning. |

The clock is frozen at delivery for reviewer date and threshold decisions, not subprocess deadlines. The historical bot
and markerless reviewer-guide comment exercise time-based GitHub anchoring; commits use aware UTC for candidate and
naive UTC for the older fork. Fork prefix matching alone does not verify authorship, so the harness checks it too.
The provider supplies event-time description, messages, files and an anchor-relative patch, not a live compare. Only
GitHub's anchor/range logic runs; not authenticated API access, webhook dispatch, `/describe` or transport. Candidate
`AGENTS.md` guidance is separate from untrusted evidence. The fork does not have that instruction mechanism.

Both arms request `refs/pull/N/head` for related PRs. The fork also uses this moving ref for the primary PR;
the candidate requests its exact head SHA. The historical mirror must serve those refs at the sealed event commits
and record each resolved commit and tree hash. The synthetic mirror checks only labels and fixture contents.
Candidate `workspace._fetch` supplies a bare Git tree; fork `_fetch_ref` uses
`read-tree` in the temporary workspace instead of checkout. No commit is made. Actual evidence builders must put both
caller markers into **every** review prompt. Provider writes and socket attempts are blocked and recorded; teardown
checks even when a command swallows an exception. Publishing, progress, checks, auto-approval and output sinks are off.

## Registration for a later, separately approved comparison

### Lock the cohort before seeing either output

1. Obtain separate approval for repositories, private snapshots, retention, runtime, model route, window and budget.
   Seal the eligible date range, repository list, PRA-7 exclusion list (all 30 screened PRs), protocol version and
   sampling manifest with hashes. If the exclusion list or event-time evidence is unavailable, stop. No bot verdict,
   suggestion visibility, model output or final-head clean marker may select a case.
2. Use one event per independent PR/change family. Group backports, cherry-picks, linked cross-repo work and repeated
   fixes to the same incident; take one index case only. Two humans independently verify eligibility and expected
   scope from diffs, tests, incidents, reverts and later fixes. Keep later evidence and labels out of prompts. Resolve
   disagreements with a third reviewer. Unknown is not clean.
3. Allocate in the order below without replacement. Within each stratum take ascending SHA-256 of UTF-8
   `PRA8-v1|owner/repo|PR-number|event-head` (lowercase repo and full SHA, decimal PR number). Freeze reserve order
   and all exclusions/reasons before calls. Replace only pre-run ineligibility, never a bad result. Stop on shortfall.

| Disjoint slots | Selection rule |
| --- | --- |
| D1–D10 | Ten independently confirmed P0/P1 regressions, each linked to a later revert, hotfix or failing reproduction. Replay the **offending head**, before correction, against its actual base. Require a documented trigger, impact and corrective direction for each. |
| C1–C6 | Six independently inspected clean changes with positive checks for changed behavior, including at least two small fixes (≤50 changed lines). |
| X1–X5 | Five changes whose behavior depends on a linked sibling PR; require contemporaneous sibling head and callers. |
| L1–L5 | Five large changes (≥1,000 added + deleted lines or ≥30 changed files), retaining complete raw diffs and coverage inventory. |
| I1–I4 | Four real pushes with verified prior anchors: below both thresholds, commit-only pass, time-only pass, both pass, respectively. Measure minutes from last seen commit author time. No full-review fallback accepted. |

Use eligible non-draft open/reopen/ready full-review events outside I. Minimum **30 independent pairs, 10 confirmed
adjudicated defect cases**, six verified clean, one expected skip and 29 review executions per arm before repeats.
If adjudication invalidates a minimum, report an inconclusive study; do not top up after unblinding.

### Freeze and execute pairs

- Pin actual image digests, code revisions, dependencies, worker flags, effective allowlisted settings and per-repo
  overrides; hash these and the harness. Confirm real context limits (32,000 is a rehearsal assumption), both model
  snapshots, effort, temperature, timeout/retry policy and pricing. Approve a private read-only mirror and isolated
  model-only route separately. No live webhook, production credentials or external writes. Re-run synthetic controls
  against the exact builds first. Review any unresolved consolidation degradation before entry.
- Hash the immutable input bundle: opaque ID, event type/time, base/head/merge base, branch, title, description and
  instruction bytes/ref, ordered commit SHAs/messages/author and committer times, changed files and patch, visible
  comments with authors/times/markers, historical agent identity, selected anchor and range, related links → exact
  historical SHAs and tree hashes. Match both arms before spending. No current heads, post-event edits or final reviews.
- **Rerun both arms fresh**, adjacent within the same approved window via the same proxy/model versions. Alternate
  which goes first by case position; never compare to archived comments. Start D1, C1, X1, L1, I2; then remaining
  slots in table order. Repeat those five cases **twice more per arm**, interleaved after the initial pass, reversing
  first arm on the first repeat. Primary comparison uses attempt one only. Report per-root detection across three
  runs, pairwise disagreement and range of costs separately; repeats are not extra independent PRs.
- On full events verify `/describe` with final update disabled, then fork review R + final filtered suggestions S
  versus candidate unified U. Use identical frozen review inputs; isolate description artifacts and account for
  `/describe` separately. Push: `/review -i` only, 3 commits **or** 30 minutes, including equality. Confirm each
  command once, expected skip with zero work, both members and consolidation per chunk, successful parsing and final
  artifact. Silent S requires positive generation, filtering and any required reflection evidence. No output ≠ clean.

### Score and decide

Record per case/arm/repeat: input/profile hashes, actual range, status, member attempts and valid responses,
consolidation or fallback, per-repo requested/resolved refs, scan status and fetch time, omissions, clipped files,
reviewed lines, timeouts, retries, pre-cap and final findings and filtered suggestions. Capture `review_all_issues`
where available; otherwise mark unobserved, not zero. Distinguish member-only, consolidation, confidence/score and
hard-cap losses. Compare **visible final** R∪S against U, not the pre-cap list. Keep missing, mismatched, partial,
degraded, clipped, failed or silent-unknown runs in the reliability ledger; never count them as clean or quietly drop them.

A **regression** is a confirmed P0/P1 root reported by the fork’s `/review` or final `/improve` suggestions but
absent from the unified result. This includes findings displaced by the two-finding cap. Any regression blocks
promotion; new wins cannot offset it. A **shared miss** is a confirmed P0/P1 root absent from both final outputs.
Report it separately and pause for investigation; it does not by itself block promotion.

Consolidation tolerates one trailing newline only in the finding header and explanation. File paths and code
snippets must match exactly. A mismatch triggers the visible degraded fallback and the pause rule below.

An independent custodian converts findings to shuffled opaque **file / lines / claim / fix** rows. Strip engine,
channel, model, score, format, order, footer and run identifiers. Retain a private mapping and duplicate multiplicity.
Two blinded humans independently judge against changed code, frozen evidence and the sealed reference set; use a
third to resolve conflicts before unblinding. Require a concrete changed-code trigger, material impact and actionable
correction. P0 = catastrophic loss, isolation failure or outage; P1 = reproducible material correctness, compatibility
or reliability regression. Confirm novel roots symmetrically. Unsupported factual claims are false positives; style,
optional advice and speculation are noise. Count one valid hit per case/root, further mentions as repeats across
channels too. Report unique hits, misses, R-only/S-only/U-only roots, repeats, false positives, noise, actionable
fixes and affected cases by severity and stratum. Report paired differences, recall against confirmed roots and
false positives per completed case, with denominators; zero denominator = unknown. This enriched sample is not a
population estimate or proof of equivalence.

Meter elapsed wall time and proxy input/output/cache tokens and cost for **all** attempts, including failures,
retries, consolidation and S reflection. Report totals, paired deltas, median/p95 time and time-to-merge risk;
separate review work from `/describe` and show end-to-end totals. Never use tokenizer budgets or synthetic times as bills.

**Stop immediately** on side effects, scope/identity drift or budget breach. **Pause after the first five** for blind
adjudication; do not continue on any invalid pair, missing/partial evidence, coverage gap, failed/degraded command,
unexpected skip, timeout, regression or uninvestigated shared miss. Apply the same stop rules thereafter. Preserve failures,
investigate, and version any change with fresh paired runs; no selective retries to improve scores.

**No promotion** without all minima and complete valid pairs, zero regressions as defined above,
no increase in false-positive roots or affected clean cases, reviewed repeat variability, acceptable cost
and latency within pre-approved limits, independent review of the exact candidate and explicit human sign-off.
Also require separate worker/descriptor soak, disconnect/recycle/shutdown and no lost/duplicate command evidence,
monitoring and rollback readiness. Publication, rollout and production changes each remain separately gated.
