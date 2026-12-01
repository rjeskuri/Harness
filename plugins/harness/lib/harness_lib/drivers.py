"""Resolve the ticket driver and the project data opt-in for Codex roles."""
from __future__ import annotations

import os

from harness_lib.settings import committed_env, setting, settings_env
from harness_lib.text import home

DRIVERS = ("claude", "codex")
DEFAULT_DRIVER = "claude"


def _driver_sources(main):
    yield "environment", os.environ
    yield "project", committed_env(main, "HEAD")
    yield "machine", settings_env(home(), ("settings.json",))


def resolve_driver(main):
    """The first nonblank selection, retaining the original value for diagnostics."""
    for source, values in _driver_sources(main):
        if "HARNESS_DRIVER" not in values:
            continue
        raw = values["HARNESS_DRIVER"]
        driver = raw.strip().lower() if isinstance(raw, str) else None
        if driver == "":
            continue
        if driver in DRIVERS:
            return {"driver": driver, "from": source, "value": raw, "problem": None}
        return {"driver": None, "from": source, "value": raw,
                "problem": f"HARNESS_DRIVER={raw!r} is not one of {', '.join(DRIVERS)}"}
    return {"driver": DEFAULT_DRIVER, "from": "default", "value": None, "problem": None}


def codex_refusal(main):
    """A project that declares sensitive data requires explicit consent to use Codex."""
    project = committed_env(main, "HEAD")
    if setting("HARNESS_CODEX_DATA", project) == "allow":
        return None
    for name in ("HARNESS_SENSITIVE_PATHS", "HARNESS_GPT_OMIT_PRIVATE"):
        if setting(name, project):
            return f"{name} is set; using Codex in this project requires HARNESS_CODEX_DATA=allow"
    return None
