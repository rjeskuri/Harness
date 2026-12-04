"""Resolve the ticket driver and the project data opt-in for Codex roles."""
from __future__ import annotations

import os

from harness_lib.settings import committed_env, setting, settings_env
from harness_lib.text import home

DRIVERS = ("claude", "codex")
DEFAULT_DRIVER = "claude"
# "fallback" in the environment of a Codex session the fallback launched (#574), beside its HARNESS_DRIVER=codex.
FALLBACK_MARK = "HARNESS_DRIVER_FROM"


def _driver_sources(main):
    yield "environment", os.environ
    yield "project", committed_env(main, "HEAD")
    yield "machine", settings_env(home(), ("settings.json",))


def _selection(main, name, environment=True):
    """(source, raw value, its lowercased strip or None when not a string) of the first nonblank `name`, else None.
    Without `environment`, the project's and the machine's settings alone."""
    for source, values in _driver_sources(main):
        if name not in values or (source == "environment" and not environment):
            continue
        raw = values[name]
        value = raw.strip().lower() if isinstance(raw, str) else None
        if value == "":
            continue
        return source, raw, value
    return None


def fallback_session():
    """True in a Codex session the fallback launched (#574) and in what it runs: its HARNESS_DRIVER=codex is the
    launch's, not the owner's."""
    return os.environ.get(FALLBACK_MARK) == "fallback"


def resolve_driver(main, owner=False):
    """The first nonblank selection, retaining the original value for diagnostics. With `owner` (a dispatch deciding
    what it launches) a fallback session's environment does not select (fallback_session): the project's and the
    machine's settings do, so that session's own dispatches fall back again only while the usage-limit hold lasts."""
    found = _selection(main, "HARNESS_DRIVER", environment=not (owner and fallback_session()))
    if found is None:
        return {"driver": DEFAULT_DRIVER, "from": "default", "value": None, "problem": None}
    source, raw, driver = found
    if driver in DRIVERS:
        return {"driver": driver, "from": source, "value": raw, "problem": None}
    return {"driver": None, "from": source, "value": raw,
            "problem": f"HARNESS_DRIVER={raw!r} is not one of {', '.join(DRIVERS)}"}


def resolve_fallback(main):
    """HARNESS_DRIVER_FALLBACK (#574), read as HARNESS_DRIVER is: `codex` lets a Claude dispatch held by a usage-limit
    refusal launch under Codex. {"fallback": "codex" or None, "from", "value", "problem"}; unset or blank gives None,
    any other value None and a problem."""
    found = _selection(main, "HARNESS_DRIVER_FALLBACK")
    if found is None:
        return {"fallback": None, "from": "default", "value": None, "problem": None}
    source, raw, fallback = found
    if fallback == "codex":
        return {"fallback": fallback, "from": source, "value": raw, "problem": None}
    return {"fallback": None, "from": source, "value": raw, "problem": f"HARNESS_DRIVER_FALLBACK={raw!r} is not codex"}


def codex_refusal(main):
    """A project that declares sensitive data requires explicit consent to use Codex."""
    project = committed_env(main, "HEAD")
    if setting("HARNESS_CODEX_DATA", project) == "allow":
        return None
    for name in ("HARNESS_SENSITIVE_PATHS", "HARNESS_GPT_OMIT_PRIVATE"):
        if setting(name, project):
            return f"{name} is set; using Codex in this project requires HARNESS_CODEX_DATA=allow"
    return None
