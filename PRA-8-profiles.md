# PRA-8A — frozen offline review profiles

Synthetic host overrides, **not** repository settings, packaged defaults, deployment records or replay approval.
Run each arm in a fresh credential-free process. The test image supplies dependencies, not the source under test.

| Profile | Initial source revision | SHA-256 of exact TOML bytes | Effective keys |
|---|---|---|---:|
| [Candidate](tests/replay/profiles/candidate.toml) | `6522ae89ef02c3a9a011d87d8babadc202f31192` | `dc2b4505fca9891d4930596e04e2acf1aff856d3f55167287380cd5b6adac084` | 78 |
| [Baseline](tests/replay/profiles/baseline.toml) | `c92c111620a677c7d378dd802507332114d1fa04` | `6c9090f9fbf4231b8b93da9aef62a1e67887a52fc321bb1776fdfc12feeb275e` | 64 |

The candidate revision above predates the consolidation fix. For staged validation, use the exact reviewed
[tree override](PRA-8-replay.md) and record the object ID alongside these profile hashes.
The baseline is a **reference fork**, not an assertion about what is serving. Verify actual images, settings,
model capacity and matching inputs separately before any real comparison.

## Consumer contract

Pass one explicit `Path` above to [profile_settings](tests/replay/profiles/validate.py). It checks the file
fingerprint before adding it last to the arm's normal TOML loader, excluding hidden files. On this image,
setting dotted keys on a copy of the fork defaults **appended** fallback and push lists, even with
`merge=False`; do not use that shortcut. Repository settings loads are disabled for these frozen cases.
A settings-reload stress test that enables them is a separate variant, not a frozen case.

```python
from pathlib import Path

from pr_agent.config_loader import safe_request_cycle_context  # candidate
from tests.replay.profiles.validate import effective_snapshot, profile_settings

path = Path("tests/replay/profiles/candidate.toml")
with safe_request_cycle_context({"settings": profile_settings(path)}):
    snapshot = effective_snapshot(path)
```

On the fork use `starlette_context.request_cycle_context` and `tests/replay/profiles/baseline.toml`.
Call `effective_snapshot(path)` inside the active request **after** settings application and before case 1;
repeat for changed request contexts. Record its `sha256` and nested `settings`, never the whole settings
object. Only keys from the hash-pinned file are read back for export. A hash, type, value or resolved ensemble
mismatch stops validation. Keep the files immutable and the process free of ambient overrides; this checks
selected values, not arbitrary environment, process globals or every possible command argument.

- Both: non-draft open/reopen/ready → describe without final update, then review. Only the fork adds
  `/improve` (problem focus, minimum score 8, one previous table, empty output silent). Push → `/review -i`
  only, 3 commits **or** 30 minutes. Both use the strict [PRA-4](PRA-4-parity.md) P0/P1 instructions and
  target two findings. The fork target is prompt guidance; the candidate also caps the merged ensemble.
  Security and clean results stay on; publication, progress, check runs and approval stay off.
- Both: `openai/claude-opus-5-5` and `openai/gpt-6.3-astra`, medium, Opus consolidates. Astra is also the
  sequential fallback, not a substitute for participation. `https://example.invalid/v1` is a placeholder.
  The two 32000 settings supply and cap a synthetic window, **not** 32000 usable diff tokens. Prompts,
  output reserves and consolidation consume space differently. With only `max_model_tokens=32000` and
  `custom_model_max_tokens=-1`, **both aliases fail to resolve in both arms** on this offline image.
- Candidate: default-branch `AGENTS.md` instructions are distinct from user-side evidence. `org/primary`
  and `org/sibling` are approved for evidence; only `org/sibling` is a sibling. Fork: fixture selects the
  primary; the external URL allowlist permits only the synthetic sibling. No equivalent instruction-file
  loader is assumed. Related heads are enabled and limited to two on each side for comparison, not a claim
  about fork defaults (off, maximum three). Reject unmatched, unavailable or partial inputs separately.
- The candidate consumes the logging opt-out. The fork accepts the setting but does **not** enforce it;
  the test sets the LiteLLM flag and stubs fork reviewer/handler loggers. Fork draft exclusion is hardcoded;
  `publish_as_check_run=false` is a policy pin, not evidence of fork check support. Config is not isolation:
  use synthetic inputs, stub all external boundaries, reject writes and keep networking disabled.

## Focused verification

[Tests](tests/unittest/test_pra8_profiles.py): **9 passed per source**. The same file checks both policies,
then exercises the imported arm's request settings, malformed/drifted controls and `PRReviewer.run()` with
real token budgeting and a synthetic one-file diff. A stub at `acompletion` captured two identical member
inputs and Opus consolidation, medium effort and the dummy route. Evidence markers reached all three calls;
the clean reply rendered locally. This does not run webhook dispatch, `/describe`, fork suggestion generation,
real source retrieval, endpoint acceptance, a complete write audit, quality comparison or a soak.

Local `pra3-test:e34269a5` ID `sha256:e23a44069b82e284ff03f6d815cf9507a446c68370a38b202cefa262ddd40feb`,
Python 3.14.10, uv 0.13.10, Ruff 0.17.5. Candidate lock and project file hashes matched the pre-synced image;
lock check, Python compilation and Ruff passed. The fork used those same dependencies, **not** its pinned
runtime. Its missing `retry.api` import was stubbed and asserted unused. AnyIO deprecation in both; fork
also reported a `finally` syntax warning and unset pytest-asyncio loop scope.

Run in Bash at the clean candidate source plus these files. `-s` emits each allowlisted JSON snapshot.

```bash
set -eo pipefail
isolated() {
  docker run --pull=never --network none --rm -i --cpus=2 --memory=3g -w /tmp/check \
    -e PYTHONPATH=. -e UV_OFFLINE=1 -e UV_PYTHON=/app/.venv/bin/python -e LITELLM_LOCAL_MODEL_COST_MAP=True \
    -e TIKTOKEN_CACHE_DIR=/app/.venv/lib/python3.14/site-packages/litellm/litellm_core_utils/tokenizers \
    pra3-test:e34269a5 sh -ec "tar -xf -; $1"
}
{ git ls-files -z -- pr_agent ':(exclude)pr_agent/settings/.*' tests/unittest/conftest.py pyproject.toml uv.lock
  printf '%s\0' tests/replay/profiles/{baseline.toml,candidate.toml,validate.py} tests/unittest/test_pra8_profiles.py
} | COPYFILE_DISABLE=1 tar --no-xattrs -cf - --null -T - | isolated 'uv lock --check
python -c "import pr_agent; print(pr_agent.__file__); assert pr_agent.__file__.startswith(\"/tmp/check/\")"
python -m py_compile tests/replay/profiles/validate.py tests/unittest/test_pra8_profiles.py
ruff check tests/replay/profiles/validate.py tests/unittest/test_pra8_profiles.py
timeout 60 pytest -q -s --color=no -p no:cacheprovider --tb=short tests/unittest/test_pra8_profiles.py'

git archive --add-file=tests/replay/profiles/{baseline.toml,candidate.toml,validate.py} \
  --add-file=tests/unittest/test_pra8_profiles.py c92c1116 -- pr_agent ':(exclude)pr_agent/settings/.*' |
  isolated 'mkdir -p tests/replay/profiles tests/unittest
cp baseline.toml candidate.toml validate.py tests/replay/profiles/
cp test_pra8_profiles.py tests/unittest/
timeout 60 python - <<"PY"
import sys, types, pytest, pr_agent
from unittest.mock import Mock
print(pr_agent.__file__)
assert pr_agent.__file__.startswith("/tmp/check/")
sys.modules["retry.api"] = types.ModuleType("retry.api")
retry = sys.modules["retry.api"].retry_call = Mock(side_effect=AssertionError("No GitHub calls"))
rc = pytest.main(["-q", "-s", "--color=no", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider",
                  "--tb=short", "tests/unittest/test_pra8_profiles.py"])
retry.assert_not_called()
sys.exit(rc)
PY'
```
