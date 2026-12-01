"""Resolve the ticket driver and the project data opt-in for Codex roles."""
from __future__ import annotations

import os

from harness_lib.settings import setting, settings_env
from harness_lib.text import home

DRIVERS = ("claude", "codex")
DEFAULT_DRIVER = "claude"


def resolve_driver(main):
    """The first nonblank selection, retaining the original value for diagnostics."""
    for source, root in (("environment", None), ("project", main), ("machine", home())):
        values = os.environ if root is None else settings_env(root, ("settings.json",))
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
    project = settings_env(main, ("settings.json",))
    if setting("HARNESS_CODEX_DATA", project) == "allow":
        return None
    for name in ("HARNESS_SENSITIVE_PATHS", "HARNESS_GPT_OMIT_PRIVATE"):
        if setting(name, project):
            return f"{name} is set; using Codex in this project requires HARNESS_CODEX_DATA=allow"
    return None
