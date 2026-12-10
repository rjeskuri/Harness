"""Verified agy (Antigravity CLI) plan-mode print turns for approved bundle roles (#656).

Only what docs/research/gemini-driver.md observed of agy 1.5.25 is relied on: a print turn's json result names no
model, so the model is the label its --log-file log records, mapped to an ID by `agy models`; plan mode is the only
mode whose probes denied writes and shell, and the log records it as `SetCycleMode called: plan` and `applying agent
mode plan`; a denied tool exits 0 with `denied_actions`; agy's own print timeout exits 3; failures carry an
`AGY_ERROR` status on stderr. A turn runs only on the execution tuple the installed host check verifies for the role's
purpose, read afresh for each start. Nothing here deletes agy's own conversation or brain state.

A writer (#662) runs the same turn in the verified writer tuple's mode in its worktree; harness-work settles its edits
from outside. No shipped checker verifies a writer tuple, so that path stays unavailable live.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from harness_lib import providers
from harness_lib.cli import Problem
from harness_lib.text import write_text

MODE = "plan"
# The probes' minimal environment: these names when set, then TMPDIR, TERM and PATH below. No credential reaches agy.
PASSED = ("HOME", "USER", "LOGNAME", "LANG")
PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
LABEL = re.compile(r'Propagating selected model override to backend:.*\blabel="([^"]*)"')
CYCLE = re.compile(r"SetCycleMode called: (\S+)")
# Logged only when plan mode's slash command expands: SetCycleMode still says plan when slash commands are off.
APPLIED = "applying agent mode plan"
STATUS = re.compile(r"[A-Z][A-Z_]{0,63}")
FAILURES = ("invalid", "unavailable", "timed-out", "usage-limit")


def environment(tmpdir):
    env = {name: os.environ[name] for name in PASSED if os.environ.get(name)}
    env.update(TMPDIR=str(tmpdir), TERM="dumb", PATH=PATH)
    return env


def listed_models(binary, env):
    """{ID: label} as `agy models` lists them, or None when it cannot be read."""
    try:
        done = subprocess.run([binary, "models"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=providers.PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    pairs = (line.split(None, 1) for line in done.stdout.splitlines())
    return {pair[0]: pair[1].strip() for pair in pairs if len(pair) == 2}


def authorize(checker, checkout, role, purpose, clock, model, scratch):
    """The execution tuple a Gemini bundle role may run, or Problem: agy signed in, the installed check's current
    tuple verified for `purpose` (provider-status's gate) in plan mode, a requested `model` only the tuple's, the
    tuple's executable the agy HARNESS_AGY or PATH resolves, and `agy models` listing its model so the log label of
    the run can name it. `scratch` is the run's private TMPDIR."""
    refused = f"Gemini {role} not started"
    available, detail, _ = providers.availability("gemini")
    if not available:
        raise Problem(f"{refused}: {detail}")
    _, detail, current = providers.gemini_observation(checker, checkout, purpose, clock)
    if current is None:
        raise Problem(f"{refused}: {detail}")
    # A writer runs in the verified writer tuple's own mode, which gemini_observation already refuses as plan (#662).
    if purpose != "writer" and current["mode"] != MODE:
        raise Problem(f"{refused}: the verified {purpose} mode is not plan, the only read-only mode agy has shown")
    target_model = current["model"] if model is None else model
    if (target_model != current["model"]
            and (purpose not in ("review", "writer")
                 or not (isinstance(target_model, str) and target_model.startswith("gemini-")))):
        raise Problem(f"{refused}: the requested model is not the verified {purpose} model {current['model']}")
    found = shutil.which(providers.agy_exe())
    if not found or str(Path(found).resolve()) != current["executable"]:
        raise Problem(f"{refused}: the verified executable is not the agy that HARNESS_AGY or PATH resolves")
    listed = listed_models(current["executable"], environment(scratch))
    if not listed or target_model not in listed:
        raise Problem(f"{refused}: agy models does not list the requested model {target_model}, "
                      "so the run's model cannot be observed")
    return dict(current, model=target_model)


def normalize(code, out, err, log, model, labels, mode=MODE):
    """The run's fields from agy's exit, stdout, stderr and --log-file text; `labels()` gives `agy models`. `mode` is
    the one the log must show throughout: plan for a reader, the verified writer tuple's mode for a writer (#662)."""
    status = providers._agy_error_status(err + "\n" + out)
    try:
        result = json.loads(out)
    except (ValueError, RecursionError):
        result = None
    if not isinstance(result, dict):
        result = None
    fields = dict(observed_model=None)
    if isinstance((result or {}).get("usage"), dict):
        fields["usage"] = result["usage"]      # agy's token counts, which the council reports (#663)
    conversation = (result or {}).get("conversation_id")
    if isinstance(conversation, str) and conversation.strip():
        fields["conversation_id"] = conversation.strip()
    emitted = set(LABEL.findall(log))
    if len(emitted) == 1:
        label = emitted.pop()
        matches = [key for key, name in (labels() or {}).items() if name == label]
        if len(matches) == 1:
            fields["observed_model"] = matches[0]
    named = f" ({status})" if isinstance(status, str) and STATUS.fullmatch(status) else ""
    if code == 3 and (status == "DEADLINE_EXCEEDED" or (result or {}).get("finished_reason") == "print_timeout"):
        return dict(fields, outcome="timed-out", error="agy print timeout")
    if code and status == "RESOURCE_EXHAUSTED":
        return dict(fields, outcome="usage-limit", error="Gemini usage limit (RESOURCE_EXHAUSTED)")
    if code:
        return dict(fields, outcome="unavailable", error=f"agy exited {code}{named}")
    if result is None or result.get("status") != "SUCCESS":
        return dict(fields, outcome="invalid", error="agy returned no successful json result")
    if result.get("denied_actions") not in (None, []):
        return dict(fields, outcome="invalid", error="agy denied a tool action, so the turn ended unfinished")
    response = result.get("response")
    if not isinstance(response, str) or not response.strip():
        return dict(fields, outcome="invalid", error="agy returned a blank response")
    modes = CYCLE.findall(log)
    if not modes or any(found != mode for found in modes) or (mode == MODE and APPLIED not in log):
        return dict(fields, outcome="invalid", error=f"agy's log does not show {mode} mode applied")
    if fields["observed_model"] != model:
        return dict(fields, outcome="invalid", error=f"agy's log does not show the verified model {model}")
    return dict(fields, outcome="ok", error=None, answer=response)


def run(record, binary):
    """The supervised turn (roles.py --gemini): the prompt from stdin, the result as one JSON line, exit 0 when ok.
    agy's log and TMPDIR go in the run's private root: a bundle's (the evidence copy's parent), or a writer's
    `private_root` outside every checkout, never the folder around a writer's worktree (#662)."""
    root = Path(record.get("private_root") or Path(record["cwd"]).parent)
    log = root / "agy.log"
    env = environment(root)
    try:
        # A writer (#662) runs in its verified tuple's mode, never plan, and, as a Codex writer, without a deadline.
        mode = record["execution_tuple"]["mode"] if "writer_owner" in record else MODE
        timeout = record.get("run_timeout")
        prompt = sys.stdin.buffer.read().decode("utf-8")
        argv = [binary, "--print", prompt, "--output-format", "json", "--mode", mode, "--model", record["model"],
                "--log-file", str(log)]
        if timeout is not None:
            argv += ["--print-timeout", f"{max(1, math.ceil(timeout))}s"]
        done = subprocess.run(argv, cwd=record["cwd"], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace")
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        result = normalize(done.returncode, done.stdout, done.stderr, text, record["model"],
                           lambda: listed_models(binary, env), mode)
    except OSError as exc:
        result = dict(outcome="unavailable", error=f"agy cannot run ({exc.strerror or type(exc).__name__})")
    except (ValueError, TypeError, KeyError, RecursionError):
        result = dict(outcome="invalid", error="invalid Gemini prompt or agy response")
    print(json.dumps(result))
    return 0 if result["outcome"] == "ok" else 1


def role_result(record, exit_code):
    try:
        with open(record["log"], encoding="utf-8") as stream:
            result = json.load(stream)
    except (OSError, ValueError):
        result = None
    if not isinstance(result, dict):
        return dict(outcome="invalid", error="Gemini adapter did not report a result")
    observed = result.get("observed_model")
    fields = dict(observed_model=observed if isinstance(observed, str) else None)
    if isinstance(result.get("conversation_id"), str):
        fields["conversation_id"] = result["conversation_id"]
    if isinstance(result.get("usage"), dict):
        fields["usage"] = result["usage"]
    outcome, answer = result.get("outcome"), result.get("answer")
    if exit_code or outcome != "ok" or not isinstance(answer, str) or not answer.strip():
        return dict(fields, outcome=outcome if outcome in FAILURES else "invalid",
                    error=result.get("error") or "Gemini adapter exited unsuccessfully")
    try:
        write_text(record["output"], answer, prefix=".gemini-answer-")
    except (OSError, UnicodeError):
        return dict(fields, outcome="invalid", error="cannot publish the completed Gemini answer")
    return dict(fields, outcome="ok", error=None)
