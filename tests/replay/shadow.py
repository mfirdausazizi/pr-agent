"""Rehearse prospective capture → paired reviews → private scorecard. Synthetic inputs only."""

import io
import json
import os
import subprocess
import tarfile
import tempfile
from hashlib import sha256
from pathlib import Path

from tests.replay.pra8 import PRIMARY, snapshot
from tests.replay.shadow_capture import Collector
from tests.replay.shadow_scorecard import record_batch, scorecard

IMAGE = "sha256:e23a44069b82e284ff03f6d815cf9507a446c68370a38b202cefa262ddd40feb"
REVISIONS = {
    "baseline": "6b6528292eddc704b57a72c92bc4d9a06ea75b28",
    "candidate": "5f12fa228ae36f2d443350310063f99b9db48ca5",
}
# Independently specified decisions: neither arm can decide the expected outcome for the other.
CASES = (
    ("opened", 0, 0, "ok"), ("reopened", 0, 0, "ok"), ("ready_for_review", 0, 0, "ok"),
    ("synchronize", 2, 29, "skip"), ("synchronize", 3, 29, "ok"),
    ("synchronize", 1, 30, "ok"), ("synchronize", 3, 30, "ok"),
)


def capture_cases():
    collector = Collector()
    cases = []
    for index, (action, count, minutes, _) in enumerate(CASES, 1):
        event = snapshot(count, minutes)
        event["action"] = action
        payload = {
            "action": action, "number": 7, "repository": {"full_name": PRIMARY},
            "pull_request": {
                "draft": False, "base": {"sha": event["base"]}, "head": {"sha": event["head"]},
                "title": event["title"], "body": event["description"],
            },
        }
        delivery = f"00000000-0000-4000-8000-{index:012d}"
        blob = collector.capture(delivery, event["event"], payload, event)
        if not blob:
            raise ValueError("Missing synthetic delivery")
        cases.append((sha256(blob).hexdigest(), blob.decode()))
    return cases


def run_container(arm, cases):
    revision = REVISIONS[arm]
    source = subprocess.check_output(
        ["git", "archive", revision, "--", "pr_agent", ":(exclude)pr_agent/settings/.*"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}, timeout=30,
    )
    archive = io.BytesIO(source)
    with tarfile.open(fileobj=archive, mode="a") as bundle:
        for name in ("pra8.py", "shadow_capture.py", "shadow_runner.py", "shadow_arm.py",
                     "profiles/validate.py", f"profiles/{arm}.toml"):
            bundle.add(Path("tests/replay", name), recursive=False)
        bundle.add("tests/unittest/test_pra8_replay.py", recursive=False)
        bundle.add("tests/unittest/test_shadow_runner.py", recursive=False)
        inputs = json.dumps(cases).encode()
        entry = tarfile.TarInfo("cases.json")
        entry.size = len(inputs)
        bundle.addfile(entry, io.BytesIO(inputs))
    command = [
        "docker", "run", "--pull=never", "--rm", "-i", "--network", "none", "--cpus=2", "--memory=3g",
        "-w", "/tmp/check", "-e", "PYTHONPATH=.", "-e", "PYTHONHASHSEED=0", "-e", "LITELLM_LOCAL_MODEL_COST_MAP=True",
        "-e", "TIKTOKEN_CACHE_DIR=/app/.venv/lib/python3.14/site-packages/litellm/litellm_core_utils/tokenizers",
        "-e", f"PRA8_ARM={arm}", "-e", f"PRA8_REVISION={revision}",
        "-e", f"PRA8_PROFILE=tests/replay/profiles/{arm}.toml",
        IMAGE, "sh", "-ec", "tar -xf -; timeout 120 python -m tests.replay.shadow_arm",
    ]
    output = subprocess.check_output(command, input=archive.getvalue(), timeout=150)
    return json.loads(output)


def verify_batch(arm, cases, records):
    profile = sha256(Path(f"tests/replay/profiles/{arm}.toml").read_bytes()).hexdigest()
    for (action, _, _, expected), (digest, _), record in zip(CASES, cases, records, strict=True):
        identity = (record["arm"], record["revision"], record["profile_sha256"], record["snapshot_sha256"])
        if identity != (arm, REVISIONS[arm], profile, digest) or record["action"] != action:
            raise ValueError(f"{arm}: mismatched input, build or profile")
        if record["status"] != expected:
            raise ValueError(f"{arm}: unexpected review outcome")


def main():
    cases = capture_cases()
    directory = Path(tempfile.mkdtemp(prefix="pra8-synthetic-"))
    print(f"Synthetic rehearsal only. Private results: {directory}", flush=True)
    results = {}
    for arm in REVISIONS:
        try:
            results[arm] = run_container(arm, cases)
            verify_batch(arm, cases, results[arm])
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            # Never silently turn a partial run into a smaller successful sample.
            failure = {"arm": arm, "revision": REVISIONS[arm], "error": type(exc).__name__}
            (directory / "aborted.json").write_text(json.dumps(failure))
            raise
    record_batch(directory, results["baseline"], results["candidate"])
    print(json.dumps(scorecard(directory), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
