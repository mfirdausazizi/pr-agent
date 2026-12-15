"""Verify an explicit offline host profile before use and its effective values before replay."""

import hashlib
import tomllib
from pathlib import Path

from dynaconf import Dynaconf

from pr_agent.algo.ensemble import resolve_ensemble_config
from pr_agent.config_loader import dynconf_kwargs, get_settings, global_settings

SHA256 = {
    "candidate.toml": "dc2b4505fca9891d4930596e04e2acf1aff856d3f55167287380cd5b6adac084",
    "baseline.toml": "6c9090f9fbf4231b8b93da9aef62a1e67887a52fc321bb1776fdfc12feeb275e",
}


def load_profile(path: Path) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256.get(path.name):
        raise ValueError("Unrecognized replay profile or SHA-256 mismatch")
    return tomllib.loads(raw.decode("utf-8"))


def profile_settings(path: Path):
    """Apply last via the project's loader: dotted set() appends lists on the fork."""
    load_profile(path)
    files = [f for f in global_settings.settings_file if not Path(f).name.startswith(".")]
    return Dynaconf(envvar_prefix=False, load_dotenv=False, settings_files=[*files, str(path.resolve())],
                    **dynconf_kwargs)


def effective_snapshot(path: Path) -> dict:
    """Read back only pinned keys. Never include unexpected values in errors or output."""
    profile = load_profile(path)
    settings = get_settings()
    snapshot = {}
    for section, fields in profile.items():
        snapshot[section] = {}
        for key, expected in fields.items():
            dotted = f"{section}.{key}"
            actual = settings.get(dotted)
            if isinstance(expected, list) and isinstance(actual, list):
                actual = list(actual)  # Unwrap Dynaconf list subclasses.
            if type(actual) is not type(expected) or actual != expected:
                raise ValueError(f"Replay setting mismatch: {dotted}")
            snapshot[section][key] = actual

    # A command override (including []) wins over the pinned host ensemble.
    sections = ["pr_reviewer"]
    if path.name == "baseline.toml":
        sections.append("pr_code_suggestions")
    elif settings.get("pr_code_suggestions.commitable_code_suggestions", False) is not False:
        raise ValueError("Deprecated commitable_code_suggestions must be off")
    for section in sections:
        route = resolve_ensemble_config(section)
        config = profile["config"]
        if (not route or list(route.models) != config["ensemble_models"]
                or route.consolidator != config["ensemble_consolidator_model"]):
            raise ValueError(f"Replay ensemble mismatch: {section}")
    return {"sha256": SHA256[path.name], "settings": snapshot}
