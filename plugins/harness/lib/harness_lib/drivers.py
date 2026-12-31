"""Resolve the ticket driver and each provider's project data opt-in (Codex, and Gemini since #651)."""
from __future__ import annotations

import os

from harness_lib.settings import committed_env, setting, setting_from, settings_env
from harness_lib.text import home

DRIVERS = ("claude", "codex", "gemini")
DEFAULT_DRIVER = "claude"
# The builder and reviewer a stage preview selects (#652, #755).
FAMILIES = ("claude", "codex", "gemini")
PREFER_INDEPENDENT = "prefer-independent"
REVIEW_CHOICES = ("auto", PREFER_INDEPENDENT) + FAMILIES
# HARNESS_REVIEW_DRIVER=auto: the families that may review each builder's work, in priority order.
REVIEW_PRIORITY = {"claude": ("codex", "gemini"), "codex": ("claude", "gemini"), "gemini": ("claude", "codex")}
# "fallback" in the environment of a Codex session the fallback launched (#574), beside its HARNESS_DRIVER=codex.
FALLBACK_MARK = "HARNESS_DRIVER_FROM"
# A project that sets either marker declares sensitive data: each outside provider then needs its own opt-in (#651).
SENSITIVE_MARKERS = ("HARNESS_SENSITIVE_PATHS", "HARNESS_GPT_OMIT_PRIVATE")
DATA_OPT_INS = {"codex": "HARNESS_CODEX_DATA", "gemini": "HARNESS_GEMINI_DATA"}
PROVIDER_NAMES = {"codex": "Codex", "gemini": "Gemini"}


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


def active_cli(environ=None):
    """Detect the active host CLI from session environment markers (#754): explicit HARNESS_ACTIVE_CLI,
    else Codex (`CODEX_THREAD_ID`), Antigravity (`ANTIGRAVITY_AGENT` / `ANTIGRAVITY_CONVERSATION_ID`),
    or Claude Code (`CLAUDECODE` / `CLAUDE_CODE_SESSION_ID` / `CLAUDE_JOB_DIR`), else None."""
    env = os.environ if environ is None else environ
    explicit = env.get("HARNESS_ACTIVE_CLI")
    if isinstance(explicit, str):
        value = explicit.strip().lower()
        if value in FAMILIES:
            return value
    if env.get("CODEX_THREAD_ID"):
        return "codex"
    if env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "gemini"
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_JOB_DIR"):
        return "claude"
    return None


def resolve_driver(main, owner=False):
    """The first nonblank selection, retaining the original value for diagnostics. With `owner` (a dispatch deciding
    what it launches) a fallback session's environment does not select (fallback_session): the project's and the
    machine's settings do, so that session's own dispatches fall back again only while the usage-limit hold lasts.
    When HARNESS_DRIVER is unset everywhere, falls back to the active CLI session marker (#754) if supported."""
    ignore_env = owner and fallback_session()
    found = _selection(main, "HARNESS_DRIVER", environment=not ignore_env)
    if found is None:
        detected = None if ignore_env else active_cli()
        if detected in DRIVERS:
            return {"driver": detected, "from": "session", "value": detected, "problem": None}
        return {"driver": DEFAULT_DRIVER, "from": "default", "value": None, "problem": None}
    source, raw, driver = found
    if driver in DRIVERS:
        return {"driver": driver, "from": source, "value": raw, "problem": None}
    return {"driver": None, "from": source, "value": raw,
            "problem": f"HARNESS_DRIVER={raw!r} is not one of {', '.join(DRIVERS)}"}


def resolve_choice(main, name, allowed):
    """(value, source, problem) of setting `name`, read as HARNESS_DRIVER is (#652): (None, "default", None) when unset
    or blank, (None, source, problem) when its value is not one of `allowed`."""
    found = _selection(main, name)
    if found is None:
        return None, "default", None
    source, raw, value = found
    if value in allowed:
        return value, source, None
    return None, source, f"{name}={raw!r} is not one of {', '.join(allowed)}"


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


def resolve_driver_order(main):
    """Ordered spillover list from HARNESS_DRIVER_ORDER (#756), falling back to legacy HARNESS_DRIVER_FALLBACK=codex
    when HARNESS_DRIVER_ORDER is unset. Returns {"order": tuple[str, ...], "from", "value", "problem", "legacy"}."""
    found = _selection(main, "HARNESS_DRIVER_ORDER")
    if found is None:
        legacy = resolve_fallback(main)
        if legacy["problem"]:
            return {"order": (), "from": legacy["from"], "value": legacy["value"],
                    "problem": legacy["problem"], "legacy": True}
        if legacy["fallback"] == "codex":
            return {"order": ("claude", "codex"), "from": legacy["from"], "value": legacy["value"],
                    "problem": None, "legacy": True}
        return {"order": (), "from": "default", "value": None, "problem": None, "legacy": False}
    source, raw, text = found
    if text is None:
        return {"order": (), "from": source, "value": raw, "legacy": False,
                "problem": f"HARNESS_DRIVER_ORDER={raw!r} must be a comma-separated list of {', '.join(DRIVERS)}"}
    parts = [item.strip() for item in text.split(",")]
    if not parts or any(item not in DRIVERS for item in parts):
        return {"order": (), "from": source, "value": raw, "legacy": False,
                "problem": f"HARNESS_DRIVER_ORDER={raw!r} must be a comma-separated list of {', '.join(DRIVERS)}"}
    order = tuple(dict.fromkeys(parts))
    return {"order": order, "from": source, "value": raw, "problem": None, "legacy": False}


def data_refusal(main, provider, *, private=False, committed=None):
    """None when `provider` (codex or gemini) may receive this project's data, else the reason naming its opt-in. A
    project that declares sensitive data requires that provider's own `allow`: consent to one provider never authorizes
    another. Explicit private attachments require the same opt-in even without a project marker. Each name is read
    from the environment, then the settings committed at the main checkout's HEAD; or from `committed` alone, their
    `env` as the caller has read it, for a session that reads other projects than its own (#926)."""
    project = committed_env(main, "HEAD") if committed is None else committed
    read = setting if committed is None else setting_from
    opt_in = DATA_OPT_INS[provider]
    if read(opt_in, project) == "allow":
        return None
    if private:
        return f"private attachments for {PROVIDER_NAMES[provider]} require {opt_in}=allow"
    for name in SENSITIVE_MARKERS:
        if read(name, project):
            return f"{name} is set; using {PROVIDER_NAMES[provider]} in this project requires {opt_in}=allow"
    return None


def codex_refusal(main):
    """A project that declares sensitive data requires explicit consent to use Codex."""
    return data_refusal(main, "codex")
