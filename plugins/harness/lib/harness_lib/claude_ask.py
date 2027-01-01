"""One question that Claude can only answer: the run behind `harness-bugs group`, `harness-bugs check` and
`harness-golden review` (#868, #950, #962).

A tool-free print session on the subscription (claude_role.py), in a process of its own whose whole group ends at the
time limit. Contract: docs/contracts/bin-tools.md, harness-bugs and harness-golden.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

if __name__ == "__main__":  # `ask` starts this file in isolated Python.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_lib import claude_role
from harness_lib.cli import Problem
from harness_lib.routing import DEFAULT_EFFORT
from harness_lib.work_core import DEFAULT_TIER

TIMEOUT = 900  # seconds


def _stopped(number, _frame):
    sys.exit(128 + number)


@contextmanager
def stoppable():
    """Told to stop, this process leaves the block as by an exit, so that its folders and its child go first."""
    before = {sig: signal.signal(sig, _stopped) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


def ask(prompt, binary, timeout):
    """The JSON object in Claude's answer to `prompt`, as text; Problem when there is no answer, or none within
    `timeout` seconds. Claude ends with this call, also when this process is told to stop."""
    with tempfile.TemporaryDirectory(prefix="harness-ask-") as root:
        cwd = Path(root).resolve() / "session"
        cwd.mkdir(mode=0o700)
        record = json.dumps(dict(cwd=str(cwd), model=DEFAULT_TIER, effort=DEFAULT_EFFORT))
        with stoppable():
            proc = subprocess.Popen([sys.executable, "-I", "-X", "utf8", __file__, record, binary],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    encoding="utf-8", start_new_session=True)
            try:
                out, _ = proc.communicate(prompt, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise Problem(f"timed out after {timeout} s") from None
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
    try:
        result = json.loads(out)
    except ValueError:
        raise Problem("the Claude run ended without a result") from None
    if result["outcome"] != "ok":
        raise Problem(result["error"])
    answer = result["answer"]
    return answer[answer.find("{"):answer.rfind("}") + 1]      # without a code fence or a sentence around it


if __name__ == "__main__":
    sys.exit(claude_role.run(json.loads(sys.argv[1]), sys.argv[2]))
