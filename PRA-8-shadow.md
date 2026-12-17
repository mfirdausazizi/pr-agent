# PRA-8 — prospective shadow rehearsal

Phase 1 runs disconnected. It exercises the capture → review → comparison path with **synthetic inputs and scripted model replies**. It is not a webhook service, a quality result or permission to connect an app. Historical PR tips can differ from their opening events. Keep historical reproductions in a separate benchmark; never substitute them for actual deliveries.

## Run locally

From the checkout root, with Python ≥3.12, Git, Docker, both Git objects below and the local test image described in [PRA-8-replay.md](PRA-8-replay.md):

```bash
PYTHONPATH=. python3 -B -m tests.replay.shadow
```

No arguments, credential files, pulls or host mounts. The command prints a new private temporary directory and an aggregate JSON scorecard. It never reads input PRs from the command line or the network. It uses the current checkout's harness and [pinned profiles](PRA-8-profiles.md), but archives `pr_agent/` from two specific commits, not your working tree:

- Baseline `6b6528292eddc704b57a72c92bc4d9a06ea75b28`, the last observed serving revision, **not** the `c92c1116` branch reference in the earlier replay controls. Recheck the serving image before live evaluation.
- Candidate `5f12fa228ae36f2d443350310063f99b9db48ca5`, the migration snapshot. Both use the same test dependencies, not production images. The fork's unused provider retry import is stubbed and must not run.

Seven deliveries exercise one fictional change. They are not seven independent PRs. Expect six completed pairs, one matched skip, no unsuccessful pairs and `promote: false`. Each container also runs [arm-specific controls](tests/unittest/test_shadow_runner.py), including the fork-only suggestion check. The 27 baseline and 18 candidate calls counted for the seven events are **mock invocations**, excluding those controls. Time covers local reviewer execution only; cost, tokens and unjudged quality are unknown, not zero.

| Delivery | Expected per arm |
| --- | --- |
| Open, reopen, ready | One review using two members and consolidation. The fork also generates and reflects on separate suggestions. |
| Push: 2 commits, 29 min | Skip; no evidence or completion work. |
| Push: 3/29, 1/30, 3/30 | Incremental review only. Count or elapsed time suffices, including equality. |

## Evidence boundaries

1. [Capture](tests/replay/shadow_capture.py) accepts a decoded PR envelope and separately supplied event-time inputs. It checks non-draft action, repository and PR, clock, commits, previous review and allowed fixture contents. An identical delivery ID and content is a no-op; conflicting reuse fails. Deduplication lasts for one collector instance. Canonical bytes and their SHA-256 are held in memory. The hash checks pairing, not webhook authenticity.
2. [Coordinator](tests/replay/shadow.py) sends the same sealed bytes to two disposable network-disabled containers. [Each arm](tests/replay/shadow_arm.py) unpacks and verifies its input and runs the [real reviewer with scripted completions](tests/replay/shadow_runner.py). Provider writes are forbidden even on error. Only the seven exact fixtures are runnable. This tests selected reviewer and incremental logic, not transport, event dispatch, `/describe`, proxy behavior or real Git fetches. Synthetic revision labels are not proof of event-time commit provenance.
3. The coordinator checks input, action, expected run/skip, revision and profile for the entire batch before recording pairs. An arm error or missing result stops the run, not a clean review. The private `expected.json` lists all snapshot digests before storage begins. A partial save cannot be scored as a smaller batch. Discard incomplete directories from scoring; investigate the failure before repeating. Never pool repetitions as independent PRs.
4. [Private reporting](tests/replay/shadow_scorecard.py) keeps the paired records and mapping in the run directory. Only `blind/` contains the shuffled opaque rows for the exercise. The separate code fix would identify a fork suggestion, so the blinded `fix` is always empty; each scripted claim includes its correction. Do not use this masking for real adjudication without preserving the corrective direction. Do not share the parent directory. The single-writer store uses local owner permissions, not encryption or a production retention system. Temporary results remain local until cleaned up by the operator.

## Scoring a rehearsal

`scorecard(directory)` reports counts without guessing ground truth. To exercise quality scoring, pass `adjudications=` with an entry for every completed opaque case ID (filename stem under `blind/`). Each entry has `roots` mapping stable root IDs to `P0`, `P1` or `false_positive`, and `rows` mapping every opaque finding ID to a root ID or `None` for noise. Include confirmed roots missed by both reviewers, even though they have no rows. Keep adjudications outside the run directory. See [synthetic examples](tests/unittest/test_shadow_scorecard.py).

The scorecard consumes resolved judgments, not raw votes. Real adjudication needs two independent humans and a third for disagreements. Compare final visible fork review plus suggestions against unified review, not member predictions. One confirmed P0/P1 fork-only hit blocks promotion; candidate-only hits cannot offset it. Investigate shared misses separately. No rehearsal can grant promotion.

## Before live work

Separate authorization is required for a read-only app, isolated runtime and private collection with a retention policy. Leave the serving webhook unchanged. Verify actual delivery identity, event-time base/head and related trees, data completeness and no writes for five capture-only PRs. Do not enable provider calls without a separately approved route, pricing, hard budget and latency limits.

Pre-register prospective sampling and repeats before seeing outputs. Pause after five paired cases for adjudication; expand only after acceptance to 30 independent prospective pairs, including clean, large, sibling and incremental cases. The separate benchmark still needs ten independently confirmed critical roots. Preserve the [operational and decision gates](PRA-8-replay.md#score-and-decide), including worker soak, coverage and false positives. Promotion and rollback remain human decisions.
