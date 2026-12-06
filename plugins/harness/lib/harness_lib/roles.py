"""Repository-scoped role records and the detached process group that owns a run."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":  # The supervisor starts in isolated Python in the role's cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_lib.cli import Problem
from harness_lib.codex import read_events, usage_reset
from harness_lib.text import harness_home, parse_iso, read_json, write_json


def timestamp():
    return os.environ.get("HARNESS_NOW") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_role_id(ticket, role):
    second = timestamp().replace(":", "").replace("-", "")
    return f"{second}-{ticket or 'project'}-{role}-{secrets.token_hex(8)}"


def _path(key, role_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", role_id):
        raise Problem("invalid role run id")
    return Path(harness_home("repos", key, "roles", role_id + ".json"))


def save_role(key, record):
    write_json(_path(key, record["id"]), record, prefix=".role-")


def load_role(key, role_id):
    record = read_json(_path(key, role_id))
    if not record:
        raise Problem(f"role run {role_id} not found")
    return record


def roles_of(key, ticket, *, strict=True):
    """Read the ticket's role records. Dispatch requires every record to be readable."""
    records = []
    for path in sorted(_path(key, "index").parent.glob("[!.]*.json")):
        try:
            record = load_role(key, path.stem)
            if record["ticket"] == ticket:
                records.append(record)
        except (Problem, KeyError, TypeError):
            if strict:
                raise
    return records


@contextmanager
def _locked(log, blocking=True):
    # The log inode stays in place when the JSON record is atomically replaced.
    with open(log, "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def launch(key, record, argv, env, prompt):
    folder = Path(record["log"]).parent
    folder.mkdir(parents=True, mode=0o700)
    try:
        with tempfile.TemporaryFile() as brief, open(folder / "alive", "xb") as alive, _locked(record["log"]):
            brief.write(prompt.encode("utf-8"))
            brief.seek(0)
            # Only the supervisor inherits this lease. A later wait/stop can distinguish its
            # death from a recycled process-group ID without comparing wall clocks.
            fcntl.flock(alive, fcntl.LOCK_EX)
            with open(record["log"], "ab") as log:
                child = subprocess.Popen([sys.executable, "-I", __file__, key, record["id"], *argv],
                                         cwd=record["cwd"], env=env, stdin=brief, stdout=log, stderr=log,
                                         start_new_session=True, pass_fds=(alive.fileno(),))
            record["pid"] = child.pid
            try:
                save_role(key, record)
            except BaseException:
                # The supervisor cannot start Codex until we release the publication lock.
                child.kill()
                child.wait()
                raise
    except BaseException:
        if not _path(key, record["id"]).exists():
            shutil.rmtree(folder)
        raise


def supervise(key, role_id, argv):
    log = Path(harness_home("runs", role_id, "events.jsonl"))
    with _locked(log):  # Launch publishes the record before the first model turn.
        record = load_role(key, role_id)
        try:
            child = subprocess.Popen(argv)
        except OSError as exc:
            record.update(outcome="failed", error=str(exc), ended_at=timestamp())
            save_role(key, record)
            return
    exit_code = child.wait()
    # Keep the group leader alive until a process outside its group has killed any
    # remaining descendants. Its PID therefore cannot be reused during finalization.
    subprocess.run([sys.executable, "-I", __file__, "--finish", key, role_id, str(exit_code)],
                   start_new_session=True, stdin=subprocess.DEVNULL, check=True)


def finish(key, role_id, exit_code):
    record = load_role(key, role_id)
    log = record["log"]
    with _locked(log):
        record = load_role(key, role_id)
        if record["outcome"] or not _alive(record):
            return
        _signal_group(record["pid"], signal.SIGKILL)
        while _alive(record):
            time.sleep(0.01)
        events = read_events(log)
        error = events["error"]
        if events["usage_limit"]:
            outcome = "usage-limit"
        elif exit_code:
            outcome, error = "failed", error or f"codex exited {exit_code}"
        elif not Path(record["output"]).is_file() or not Path(record["output"]).stat().st_size:
            outcome, error = "failed", "codex produced no output"
        else:
            outcome = "ok"
        record.update(exit=exit_code, outcome=outcome, error=error, ended_at=timestamp())
        if outcome == "usage-limit":
            # Capture the provider's local reset while the launch timezone is available.
            record["codex_reset"] = usage_reset(events["reset"], parse_iso(record["ended_at"])).isoformat()
        save_role(key, record)


def _alive(record):
    with open(Path(record["log"]).parent / "alive", "rb") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False


def _refresh(key, role_id, stop=False):
    initial = load_role(key, role_id)
    if initial["outcome"] or (not stop and _alive(initial)):
        return initial
    with _locked(initial["log"], blocking=stop) as locked:
        if not locked:
            return initial
        record = load_role(key, role_id)
        if record["outcome"]:
            return record
        if not _alive(record):
            record.update(outcome="failed", error="role supervisor exited without a result")
        elif stop:
            pid = record["pid"]
            _signal_group(pid, signal.SIGTERM)
            deadline = time.monotonic() + 10
            while _signal_group(pid, 0):
                if time.monotonic() >= deadline:
                    _signal_group(pid, signal.SIGKILL)
                    break
                time.sleep(0.05)
            record.update(outcome="stopped", error="role stopped")
        else:
            return record
        record["ended_at"] = timestamp()
        save_role(key, record)
        return record


def wait_role(key, role_id, timeout):
    deadline = time.monotonic() + timeout
    while True:
        record = _refresh(key, role_id)
        remaining = deadline - time.monotonic()
        if record["outcome"] or remaining <= 0:
            return record
        time.sleep(min(0.1, remaining))


def stop_role(key, role_id):
    return _refresh(key, role_id, stop=True)


def settle(key, role_id, step):
    """`step(record)` on the run under its lock; the fields it returns (None for none) are saved before the lock
    goes, so a step that records its own result runs once however many waits race."""
    record = load_role(key, role_id)
    with _locked(record["log"]):
        record = load_role(key, role_id)
        fields = step(record)
        if fields:
            record.update(fields)
            save_role(key, record)
        return record


if __name__ == "__main__":
    if sys.argv[1] == "--finish":
        finish(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    else:
        supervise(sys.argv[1], sys.argv[2], sys.argv[3:])
