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
from harness_lib import codex, codex_config, snapshot
from harness_lib.text import harness_home, read_json, write_json

ROLE_RESULTS = {"codex": codex.role_result}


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
        if record["outcome"]:
            return
        try:
            env = None
            if "receipt_sha256" in record:
                argv, env = bundle_command(record, argv[0])
                save_role(key, record)
            child = subprocess.Popen(argv, env=env)
        except (OSError, Problem) as exc:
            record["error"] = str(exc)
            save_role(key, record)
            child = None
    try:
        result = str(child.wait(timeout=record.get("run_timeout"))) if child else "startup"
    except subprocess.TimeoutExpired:
        result = "timed-out"
    # Keep the group leader alive until a process outside its group has killed any
    # remaining descendants. Its PID therefore cannot be reused during finalization.
    subprocess.run([sys.executable, "-I", __file__, "--finish", key, role_id, result],
                   start_new_session=True, stdin=subprocess.DEVNULL, check=True)


def _bundle_permissions_match(permissions, home):
    if not isinstance(permissions, dict):
        return False
    profile = permissions.get("harness")
    if not isinstance(profile, dict):
        return False
    filesystem, network = profile.get("filesystem"), profile.get("network")
    if not isinstance(filesystem, dict) or not isinstance(network, dict):
        return False
    # Codex 0.174.0 config/read serializes these unset options as null.
    filesystem = {key: value for key, value in filesystem.items()
                  if key != "glob_scan_max_depth" or value is not None}
    home_access = filesystem.pop(home, None)
    network_options = {
        "allow_local_binding", "allow_upstream_proxy", "dangerously_allow_all_unix_sockets",
        "dangerously_allow_non_loopback_proxy", "domains", "enable_socks5", "enable_socks5_udp",
        "mitm", "mode", "proxy_url", "socks_url", "transparent_tcp", "unix_sockets",
    }
    return (home_access in ("deny", "none")
            and filesystem == {":minimal": "read", ":workspace_roots": "read"}
            and network.get("enabled") is False
            and all(key in network_options and value is None for key, value in network.items() if key != "enabled"))


def bundle_command(record, binary):
    cwd = Path(record["cwd"])
    env = codex.bundle_env(cwd.parent)
    home = env["CODEX_HOME"]
    flags = codex.bundle_flags(record["model"], record["effort"], cwd, home)
    prefix = codex.exec_prefix(binary)
    reply, _ = codex_config.read_config(binary, cwd, env, flags=[*prefix[-2:], *flags], shell_only=True)
    config = reply["config"]
    policy = config.get("shell_environment_policy") or {}
    servers = config.get("mcp_servers", {})
    if (not isinstance(policy, dict) or policy.get("inherit") != "none"
            or policy.get("set") or policy.get("experimental_use_profile")
            or config.get("model_provider") not in (None, "openai")
            or config.get("sandbox_mode") is not None
            or config.get("approval_policy") not in (None, "never")
            or config.get("default_permissions") != "harness"
            or not _bundle_permissions_match(config.get("permissions"), home)
            or not isinstance(servers, dict)
            or any(not isinstance(server, dict) or server.get("enabled") is not False for server in servers.values())):
        raise Problem("effective Codex configuration conflicts with bundle isolation")
    model = config.get("model")
    record["observed_model"] = model.strip() if isinstance(model, str) and model.strip() else None
    return (prefix + ["--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                      *flags, "-o", str(cwd.parent / "response.txt"), "-"], env)


def cleanup(record):
    if "private_identity" in record:
        root = Path(record["cwd"]).parent
        try:
            identity = snapshot.bundle_identity(root.lstat())
        except (FileNotFoundError, ValueError):
            return
        if identity == record["private_identity"]:
            shutil.rmtree(root)


def finish(key, role_id, result):
    record = load_role(key, role_id)
    log = record["log"]
    with _locked(log):
        record = load_role(key, role_id)
        if record["outcome"] or not _alive(record):
            return
        _signal_group(record["pid"], signal.SIGKILL)
        while _alive(record):
            time.sleep(0.01)
        record["ended_at"] = timestamp()
        if result == "timed-out":
            record.update(outcome=result, error="role deadline expired")
        elif result == "startup":
            record["outcome"] = "unavailable" if "receipt_sha256" in record else "failed"
        else:
            record["exit"] = int(result)
            record.update(ROLE_RESULTS[record.get("driver", "codex")](record, record["exit"]))
        cleanup(record)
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
        cleanup(record)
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
        finish(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        supervise(sys.argv[1], sys.argv[2], sys.argv[3:])
