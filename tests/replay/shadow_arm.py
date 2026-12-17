"""Container-only entry point. Reuse the existing replay fixture and its side-effect tripwires."""

import json
import os
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

import pytest


def main():
    retry = Mock(side_effect=AssertionError("Unexpected GitHub call"))
    if os.environ["PRA8_ARM"] == "baseline":
        sys.modules["retry.api"] = types.ModuleType("retry.api")
        sys.modules["retry.api"].retry_call = retry
    with redirect_stdout(sys.stderr):
        result = pytest.main([
            "-q", "--tb=short", "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function",
            "-p", "no:cacheprovider",
            "-p", "tests.unittest.test_pra8_replay", "--import-mode=importlib",
            "tests/unittest/test_shadow_runner.py", __file__,
        ])
    retry.assert_not_called()
    if result:
        raise SystemExit(result)
    print(json.dumps([json.loads(Path(f"result-{i}.json").read_text()) for i in range(len(CASE_INPUTS))]))


CASE_INPUTS = json.loads(Path("cases.json").read_text())


@pytest.mark.parametrize(("index", "case"), list(enumerate(CASE_INPUTS)))
async def test_arm(monkeypatch, isolated, index, case):
    from tests.replay.shadow_capture import unpack
    from tests.replay.shadow_runner import run_arm

    digest, blob = case
    event = unpack(blob.encode(), digest)
    record = await run_arm(monkeypatch, isolated, event, digest, os.environ["PRA8_REVISION"])
    Path(f"result-{index}.json").write_text(json.dumps(record, allow_nan=False))


if __name__ == "__main__":
    main()
