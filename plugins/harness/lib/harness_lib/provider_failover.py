"""Automatic cross-CLI quota failover across Claude, Gemini, and Codex (`#786`).

When a role or session hits `usage-limit`, records a time-bounded budget hold under
`~/.claude/harness/budgets/<budget>.json` and selects the next ready authenticated provider
that passes `providers.status` (data consent, budget hold, availability, and verified
capability), parking only when all eligible providers are exhausted or unready.

Standard library only; Python 3.9+ compatible; stateless module-level design.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from harness_lib import providers
from harness_lib.text import harness_home, parse_iso, read_json, write_json

FAILOVER_ORDER = {
    "claude": ("gemini", "codex"),
    "gemini": ("claude", "codex"),
    "codex": ("claude", "gemini"),
}
DEFAULT_HOLD_HOURS = 5.0


def _clock(clock: dt.datetime | None = None) -> dt.datetime:
    if clock is not None:
        return clock
    env_now = os.environ.get("HARNESS_NOW")
    if env_now:
        parsed = parse_iso(env_now)
        if parsed is not None:
            return parsed
    return dt.datetime.now(dt.timezone.utc)


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _budgets_root(budgets_dir: str | Path | None = None) -> Path:
    return Path(budgets_dir) if budgets_dir is not None else Path(harness_home("budgets"))


def record_budget_hold(
    provider: str,
    *,
    reason: str = "usage-limit",
    budgets_dir: str | Path | None = None,
    clock: dt.datetime | None = None,
    hold_hours: float = DEFAULT_HOLD_HOURS,
) -> dict:
    """Persist a time-bounded budget hold for `provider` under `<budgets_dir>/<budget>.json`."""
    budget = providers.BUDGETS.get(provider, provider)
    now_ts = _clock(clock)
    until_ts = now_ts + dt.timedelta(hours=max(0.1, float(hold_hours)))
    payload = {
        "budget": budget,
        "provider": provider,
        "exhausted_until": _iso(until_ts),
        "reason": str(reason or "usage-limit").strip(),
        "set_at": _iso(now_ts),
    }
    path = _budgets_root(budgets_dir) / f"{budget}.json"
    write_json(path, payload, prefix=".budget-")
    return payload


def read_budget_hold(
    provider: str,
    *,
    budgets_dir: str | Path | None = None,
    clock: dt.datetime | None = None,
) -> dict:
    """Return `providers.status`'s `hold` dict for `provider` from `<budgets_dir>/<budget>.json`."""
    budget = providers.BUDGETS.get(provider, provider)
    path = _budgets_root(budgets_dir) / f"{budget}.json"
    data = read_json(path) if path.is_file() else None
    if not isinstance(data, dict):
        return {"budget": budget, "exhausted": False, "exhausted_until": None, "reason": None}
    until_raw = data.get("exhausted_until")
    until = parse_iso(until_raw) if isinstance(until_raw, str) else None
    now_ts = _clock(clock)
    exhausted = until is None or until > now_ts
    return {
        "budget": budget,
        "exhausted": exhausted,
        "exhausted_until": until_raw if exhausted else None,
        "reason": data.get("reason") if exhausted else None,
    }


def failover_on_usage_limit(
    current_provider: str,
    *,
    purpose: str = "writer",
    reason: str = "usage-limit",
    main: str | None = None,
    budgets_dir: str | Path | None = None,
    status_fn=None,
    clock: dt.datetime | None = None,
    hold_hours: float = DEFAULT_HOLD_HOURS,
) -> dict:
    """Record a hold for `current_provider` and select the next ready authenticated provider.

    Returns:
      {"action": "failover", "from_provider": ..., "to_provider": ..., "recorded_hold": ..., "skipped": {...}}
    or when no other provider is ready (consent/hold/availability/capability):
      {"action": "park", "from_provider": ..., "to_provider": None, "recorded_hold": ..., "skipped": {...}}
    """
    now_ts = _clock(clock)
    recorded = record_budget_hold(
        current_provider,
        reason=reason,
        budgets_dir=budgets_dir,
        clock=now_ts,
        hold_hours=hold_hours,
    )
    skipped: dict[str, str] = {}
    candidates = FAILOVER_ORDER.get(current_provider, tuple(p for p in providers.PROVIDERS if p != current_provider))
    for candidate in candidates:
        hold = read_budget_hold(candidate, budgets_dir=budgets_dir, clock=now_ts)
        if status_fn is not None:
            st = status_fn(candidate, purpose, hold)
        else:
            st = providers.status(main or os.getcwd(), candidate, purpose, hold)
        if isinstance(st, dict) and st.get("ready") is True:
            return {
                "action": "failover",
                "from_provider": current_provider,
                "to_provider": candidate,
                "recorded_hold": recorded,
                "skipped": skipped,
            }
        why = st.get("reason") if isinstance(st, dict) and st.get("reason") else "unavailable"
        skipped[candidate] = str(why)
    return {
        "action": "park",
        "from_provider": current_provider,
        "to_provider": None,
        "recorded_hold": recorded,
        "skipped": skipped,
    }
