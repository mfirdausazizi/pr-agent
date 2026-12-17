#!/usr/bin/env bash
# From the checkout root. No host mounts, installs, remote refs or provider credentials.
set -euo pipefail
if [[ $# != 0 ]] && [[ $# != 2 || ${1##*/} != candidate.toml || ${2##*/} != baseline.toml ]]; then
    echo 'Usage: bash tests/replay/run.sh [candidate.toml baseline.toml]' >&2
    exit 2
fi
export GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1
if [[ -n ${PRA8_CANDIDATE_TREE+x} ]]; then
    candidate_ref=$PRA8_CANDIDATE_TREE
    if [[ ! $candidate_ref =~ ^[0-9a-fA-F]{40}$ ]] || [[ $(git cat-file -t "$candidate_ref") != tree ]]; then
        echo 'PRA8_CANDIDATE_TREE must be a full local Git tree ID' >&2
        exit 2
    fi
else
    candidate_ref=$(git rev-parse --verify 'HEAD^{commit}')
fi
image=$(docker image inspect pra3-test:e34269a5 --format '{{.Id}}')
[[ $image == sha256:e23a44069b82e284ff03f6d815cf9507a446c68370a38b202cefa262ddd40feb ]] || {
    echo 'Unexpected test image' >&2; exit 1
}

run_arm() {
    local arm=$1 sha=$2 profile=$3
    local files=(--add-file=tests/replay/pra8.py --add-file=tests/replay/shadow_runner.py
                 --add-file=tests/unittest/test_pra8_replay.py)
    if [[ -n $profile ]]; then
        files+=(--add-file=tests/replay/profiles/validate.py --add-file="$profile")
    fi
    echo "$arm $sha" >&2
    git archive "${files[@]}" "$sha" -- pr_agent ':(exclude)pr_agent/settings/.*' |
        docker run --pull=never --network none --rm -i --cpus=2 --memory=3g -w /tmp/check \
            -e PYTHONPATH=. -e PYTHONHASHSEED=0 -e LITELLM_LOCAL_MODEL_COST_MAP=True \
            -e PRA8_ARM="$arm" -e PRA8_PROFILE="${profile##*/}" \
            -e TIKTOKEN_CACHE_DIR=/app/.venv/lib/python3.14/site-packages/litellm/litellm_core_utils/tokenizers \
            "$image" sh -ec 'tar -xf -
                mkdir -p tests/replay/profiles tests/unittest
                cp pra8.py shadow_runner.py tests/replay/; cp test_pra8_replay.py tests/unittest/
                if [ -n "$PRA8_PROFILE" ]; then cp validate.py tests/replay/profiles/; fi
                timeout 90 python - <<"PY"
import os, sys, types, pytest
from unittest.mock import Mock
baseline = os.environ["PRA8_ARM"] == "baseline"
if baseline:
    # The reference imports retry.api, absent from this image. No API lookup is valid.
    sys.modules["retry.api"] = types.ModuleType("retry.api")
    retry = sys.modules["retry.api"].retry_call = Mock(side_effect=AssertionError("GitHub call"))
rc = pytest.main(["-qs", "--tb=short", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider",
                  "tests/unittest/test_pra8_replay.py"])
if baseline:
    retry.assert_not_called()
sys.exit(rc)
PY' | PRA8_REFERENCE="${4-}" awk -f tests/replay/pairs.awk
}

candidate=$(run_arm candidate "$candidate_ref" "${1-}")
baseline=$(run_arm baseline c92c111620a677c7d378dd802507332114d1fa04 "${2-}" "$candidate")
printf 'Matched synthetic cases:\n%s\n' "$baseline"
