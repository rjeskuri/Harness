"""Model routing every harness tool agrees on: the tier rubric, the four routing settings
(HARNESS_CODE_TIER, HARNESS_CODE_EFFORT, HARNESS_REVIEW_TIER and HARNESS_WAVE_REVIEW), each stage's route and where an escalation goes. See docs/design.md
(Settings, harness_lib).

No rule here picks fable: the labels give sonnet or opus (opus at effort xhigh for `size:L` or
`risk:high`, else DEFAULT_EFFORT), escalation tops out at opus xhigh, and fable runs only when a setting or a
caller names it. Every Claude route names an effort, so no role falls back to its session's or
the vendor's default; a Gemini route has none.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

from harness_lib.settings import setting, settings_env

TIERS = ("sonnet", "opus", "fable")
CODEX_CODER = "gpt-6.2-sol"
CODEX_REVIEWER = "gpt-6.3-astra"
GEMINI_CODER_SMALL = "gemini-4-neon-medium"
GEMINI_CODER = "gemini-4-neon-high"
GEMINI_REVIEWER = "gemini-4-carbon-high"
GEMINI_LADDER = (GEMINI_CODER_SMALL, GEMINI_CODER, GEMINI_REVIEWER)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
WAVE_EFFORT = "xhigh"
REVIEW_FABLE_EFFORT = "xhigh"
DEFAULT_EFFORT = "high"  # every Claude route that no rule or setting gives another effort
LABEL_EFFORT = "xhigh"  # size:L or risk:high, a risk:high review, and an escalation from opus

_OFF = ("off", "0", "false", "no")


def label_tier(kind, size, risk):
    """The tier the labels give: `size:S` and `risk:low` and a type other than `bug` is sonnet;
    everything else is opus, `size:L` and `risk:high` included (at effort xhigh, see
    label_effort)."""
    if size == "S" and risk == "low" and kind != "bug":
        return "sonnet"
    return "opus"


def label_effort(size, risk):
    """The coding stages' effort from the labels: xhigh for `size:L` or `risk:high`, else
    DEFAULT_EFFORT."""
    return LABEL_EFFORT if size == "L" or risk == "high" else DEFAULT_EFFORT


def review_label_tier(risk):
    """The review stage's tier from the labels: opus for every risk (its effort: see
    review_route)."""
    return "opus"


def _choice(key, file_env, allowed, problems):
    """The setting's value lower-cased when it is one of `allowed`; None when unset, or
    invalid (one line added to `problems`)."""
    raw = setting(key, file_env)
    if raw is None:
        return None
    value = raw.lower()
    if value in allowed:
        return value
    problems.append("%s=%r is not one of %s; ignored" % (key, raw, ", ".join(allowed)))
    return None


def load_routing(main):
    """The routing settings of the project whose main checkout is `main`: the environment
    when not blank, else `env` in <main>/.claude/settings.json (settings.local.json is never
    read). Keys: code_tier, code_effort, review_tier (a tier or None), wave_tier (a tier or
    None) and wave_effort (WAVE_EFFORT with a wave_tier, else None), and problems (one line
    per invalid value, which is ignored). Any other key, a retired one included (#443), is
    not read and adds no problem."""
    file_env = settings_env(main, ("settings.json",))
    problems = []
    code_tier = _choice("HARNESS_CODE_TIER", file_env, TIERS, problems)
    code_effort = _choice("HARNESS_CODE_EFFORT", file_env, EFFORTS, problems)
    review_tier = _choice("HARNESS_REVIEW_TIER", file_env, TIERS, problems)
    wave = _choice("HARNESS_WAVE_REVIEW", file_env, TIERS + _OFF, problems)
    wave_tier = wave if wave in TIERS else None
    return {
        "code_tier": code_tier,
        "code_effort": code_effort,
        "review_tier": review_tier,
        "wave_tier": wave_tier,
        "wave_effort": WAVE_EFFORT if wave_tier else None,
        "problems": problems,
    }


def _code(labels, labels_effort, routing):
    """The coding route from the labels' tier and effort under the settings: HARNESS_CODE_TIER
    replaces the labels' tier, and their effort with DEFAULT_EFFORT; HARNESS_CODE_EFFORT, when
    set, is the effort."""
    override = routing.get("code_tier")
    return {
        "tier": override or labels,
        "effort": routing.get("code_effort") or (DEFAULT_EFFORT if override else labels_effort),
        "from": "HARNESS_CODE_TIER" if override else "labels",
        "labels_tier": labels,
    }


def code_route(kind, size, risk, routing):
    """The coding stage's route: {tier, effort, from, labels_tier}. `from` is
    HARNESS_CODE_TIER when it overrides the labels, else "labels". Effort is
    HARNESS_CODE_EFFORT when set, else DEFAULT_EFFORT when HARNESS_CODE_TIER replaced the labels,
    else the labels' effort (see label_effort)."""
    return _code(label_tier(kind, size, risk), label_effort(size, risk), routing)


def cached_code_route(cached_tier, routing):
    """The coding stage's route for a ticket cache that holds a tier and no labels: the cached
    tier stands in for the labels' tier. A cached fable is the pre-#239 rubric's answer for
    `size:L` or `risk:high`, so it stands for opus at xhigh; a cached sonnet or opus runs at
    DEFAULT_EFFORT. The settings decide as in code_route."""
    if cached_tier == "fable":
        return _code("opus", LABEL_EFFORT, routing)
    return _code(cached_tier, DEFAULT_EFFORT, routing)


def review_route(risk, routing):
    """The review stage's route: {tier, effort, from, labels_tier}. `from` is
    HARNESS_REVIEW_TIER when it overrides the labels, else "labels". Effort is xhigh on a
    fable review (fable only ever from HARNESS_REVIEW_TIER) and on a `risk:high` review by the
    labels, else DEFAULT_EFFORT; an override replaces the labels' effort along with their tier."""
    labels = review_label_tier(risk)
    override = routing.get("review_tier")
    tier = override or labels
    if tier == "fable":
        effort = REVIEW_FABLE_EFFORT
    elif risk == "high" and not override:
        effort = LABEL_EFFORT
    else:
        effort = DEFAULT_EFFORT
    return {
        "tier": tier,
        "effort": effort,
        "from": "HARNESS_REVIEW_TIER" if override else "labels",
        "labels_tier": labels,
    }


def next_route(tier, effort):
    """Where an escalation from a stage that ran at (tier, effort) goes, as (tier, effort), or
    None when nothing is above it (needs-input): sonnet goes to opus at DEFAULT_EFFORT;
    opus below xhigh, or with no effort (a stage recorded before every route named one), goes to opus at xhigh; opus at xhigh or max, and an explicitly named fable, top
    out. An escalation never goes to fable."""
    if tier == "sonnet":
        return ("opus", DEFAULT_EFFORT)
    if tier == "opus" and effort in (None, "low", "medium", "high"):
        return ("opus", LABEL_EFFORT)
    return None


def _codex_route(model, effort):
    return {"tier": model, "effort": effort, "from": "labels", "labels_tier": model}


def codex_code_route(kind, size, risk):
    return _codex_route(CODEX_CODER, label_effort(size, risk))


def codex_review_route(risk):
    return _codex_route(CODEX_REVIEWER, LABEL_EFFORT if risk == "high" else "high")


def codex_planner_route():
    return _codex_route(CODEX_REVIEWER, LABEL_EFFORT)


def codex_next_route(model, effort):
    if model in (CODEX_CODER, CODEX_REVIEWER, "gpt-6-astra") and effort in (None, "low", "medium", "high"):
        return model, LABEL_EFFORT
    return None


def _gemini_route(model):
    return {"tier": model, "effort": None, "from": "labels", "labels_tier": model}


def gemini_code_route(kind, size, risk):
    if size == "S" and risk == "low" and kind != "bug":
        return _gemini_route(GEMINI_CODER_SMALL)
    if size == "L" or risk == "high":
        return _gemini_route(GEMINI_REVIEWER)
    return _gemini_route(GEMINI_CODER)


def gemini_review_route(risk):
    return _gemini_route(GEMINI_REVIEWER)


def gemini_next_route(model, effort):
    if model == GEMINI_CODER_SMALL:
        return GEMINI_CODER, None
    if model == GEMINI_CODER:
        return GEMINI_REVIEWER, None
    return None


def next_attempt_route(tier, effort, driver):
    """Select the escalation ladder for a live or recorded attempt."""
    if driver == "codex" or tier in (CODEX_CODER, CODEX_REVIEWER, "gpt-6-astra"):
        return codex_next_route(tier, effort)
    if driver == "gemini" or tier in GEMINI_LADDER:
        return gemini_next_route(tier, effort)
    return next_route(tier, effort)


def stage_route(stage, kind, size, risk, routing=None, *, driver="claude", attempt=1):
    """Asymmetric stage-aware model routing (#783).

    Attempt-1 `tests` and `code` on `size:S` and `size:M` `risk:low` tickets (including bugs, tasks,
    chores, refactors) route to Mid-Tier (`sonnet` / `gemini-4-neon-high` or `neon-medium` /
    `gpt-6.2-sol`), escalating to Frontier (`opus` / `gemini-4-carbon-high` / `gpt-6.3-astra`) on
    Attempt 2+. `review`, `breaker`, `size:L`, and `risk:high` stay on Frontier from Attempt 1.
    Explicit project routing overrides (`HARNESS_CODE_TIER`, `HARNESS_REVIEW_TIER`) still win.
    Every Claude route names an effort: DEFAULT_EFFORT unless a rule or a setting gives another.
    """
    routing = routing or {}
    attempt = max(1, int(attempt or 1))
    is_mid_eligible = stage in ("tests", "code") and attempt == 1 and size in ("S", "M") and risk == "low"

    if driver == "codex":
        if stage == "review":
            return codex_review_route(risk)
        if is_mid_eligible:
            return _codex_route(CODEX_CODER, "high")
        eff = LABEL_EFFORT if (size == "L" or risk == "high" or attempt >= 3) else "high"
        return _codex_route(CODEX_REVIEWER, eff)

    if driver == "gemini":
        if stage == "review":
            return gemini_review_route(risk)
        if is_mid_eligible:
            if size == "S" and kind != "bug":
                return _gemini_route(GEMINI_CODER_SMALL)
            return _gemini_route(GEMINI_CODER)
        return _gemini_route(GEMINI_REVIEWER)

    if stage == "review":
        return review_route(risk, routing)
    if is_mid_eligible:
        return _code("sonnet", DEFAULT_EFFORT, routing)
    if stage == "breaker":
        return _code("opus", label_effort(size, risk), routing)
    # Escalated retry (attempt >= 2) or size:L / risk:high on tests/code -> Frontier opus.
    eff = LABEL_EFFORT if (size == "L" or risk == "high" or attempt >= 3) else DEFAULT_EFFORT
    return _code("opus", eff, routing)
