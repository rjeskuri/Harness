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
from harness_lib import claude_role, codex, codex_config, gemini_role, snapshot
from harness_lib.text import harness_home, read_json, write_json

ROLE_RESULTS = {"claude": claude_role.role_result, "codex": codex.role_result, "gemini": gemini_role.role_result}
OUTPUT_LIMIT = 8 * 1024 * 1024        # bytes of a bundle run's published answer (output.txt)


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
    if not isinstance(record, dict) or record.get("id") != role_id:
        raise Problem(f"role run {role_id} not found")
    return record


def roles_of(key, ticket, *, strict=True, worktree=None):
    """Read the ticket's role records. Dispatch requires every record to be readable."""
    records = []
    folder = _path(key, "index").parent
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return records
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            record = load_role(key, name[:-5])
            target = record.get("worktree") or record.get("cwd")
            if record["ticket"] == ticket or (worktree and target and os.path.realpath(target) == worktree):
                records.append(record)
        except (Problem, KeyError, TypeError):
            if strict:
                raise
    return records


def host_identity():
    """The calling host's identity, independent of the chosen execution provider."""
    names = ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_JOB_DIR")
    return {name: os.environ[name] for name in names if os.environ.get(name)} or {"session": os.getsid(0)}


def bound_role(fallback=None):
    """Recover a launched role by its OS session, even if its environment changed."""
    sid = os.getsid(0)
    for path in Path(harness_home("repos")).glob("*/roles/[!.]*.json"):
        record = read_json(path)
        if isinstance(record, dict) and not record.get("ended_at") and record.get("pid") == sid:
            return record["role"]
    return fallback if fallback is not None else os.environ.get("HARNESS_ROLE")


def require_owner(record):
    if ("writer_owner" in record or record.get("sandbox") == "workspace-write") and (
        record.get("writer_owner") != host_identity()
    ):
        raise Problem(f"only the launching host may wait for or stop writer {record['id']}")


@contextmanager
def _locked(record, blocking=True):
    # New runs reserve the log inode as a lease inherited by the provider tree.
    log = Path(record["log"])
    path = log.with_name("state.lock") if record.get("tree_lease") else log
    with open(path, "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def launch(key, record, argv, env, prompt, files=None):
    """Start the supervised run; `files` ({name: bytes}) are written to its new run folder first, such as the
    bundle manifest copy harness-pr findings --review-run checks (#657)."""
    folder = Path(record["log"]).parent
    folder.mkdir(parents=True, mode=0o700)
    try:
        for name, data in (files or {}).items():
            with open(folder / name, "xb") as stream:
                stream.write(data)
        record["tree_lease"] = True
        with tempfile.TemporaryFile() as brief, open(folder / "alive", "xb") as alive, _locked(record):
            brief.write(prompt.encode("utf-8"))
            brief.seek(0)
            # Only the supervisor inherits this lease. A later wait/stop can distinguish its
            # death from a recycled process-group ID without comparing wall clocks.
            fcntl.flock(alive, fcntl.LOCK_EX)
            with open(record["log"], "ab") as log:
                fcntl.flock(log, fcntl.LOCK_EX)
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
    # Keep the group ID bound through stop's TERM grace. Exec resets this handler for the provider.
    signal.signal(signal.SIGTERM, lambda *_: None)
    # Launch publishes the record before the first model turn.
    with _locked({"log": log, "tree_lease": True}):
        record = load_role(key, role_id)
        if record["outcome"]:
            return
        try:
            env = None
            if record.get("driver") in ("claude", "gemini"):
                argv = [sys.executable, "-I", __file__, "--" + record["driver"], key, role_id, argv[0]]
            elif "receipt_sha256" in record:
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
                   start_new_session=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)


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


def bundle_command(record, binary, env=None, *, ephemeral=True, resume=None):
    """(argv, env) of one bundle-isolated Codex exec over record's cwd, model and effort, after checking the effective
    configuration. A council followup (#665) passes ephemeral=False so the thread stays in the environment's private
    CODEX_HOME, then that `env` and `resume` (the thread ID) for each later turn."""
    cwd = Path(record["cwd"])
    env = env or codex.bundle_env(cwd.parent)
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
    return (prefix + ["--json", *(["--ephemeral"] if ephemeral else []), "--ignore-user-config", "--ignore-rules",
                      "--skip-git-repo-check", *flags, "-o", str(cwd.parent / "response.txt"),
                      *(["resume", resume] if resume else []), "-"], env)


def cleanup(record):
    """Remove a run's private root once: a bundle's evidence copy's parent, or a Gemini writer's `private_root`
    (#662), whose cwd is the worktree, so the folder around it is never removed."""
    if "private_identity" in record:
        root = Path(record["private_root"]) if "private_root" in record else Path(record["cwd"]).parent
        if "writer_owner" in record and "private_root" not in record:
            return
        try:
            identity = snapshot.bundle_identity(root.lstat())
        except (FileNotFoundError, ValueError):
            return
        if identity == record["private_identity"]:
            shutil.rmtree(root)


def bound_output(record):
    """The digest of a completed bundle run's published answer, which harness-pr findings --review-run checks
    (#657); an answer that cannot be read back makes the run invalid."""
    try:
        return {"output_sha256": snapshot.digest(snapshot.read_regular(record["output"], OUTPUT_LIMIT))}
    except (OSError, ValueError):
        return dict(outcome="invalid", error="cannot read back the published answer")


def finish(key, role_id, result):
    record = load_role(key, role_id)
    with _locked(record):
        record = load_role(key, role_id)
        if record["outcome"] or not _alive(record):
            return
        _signal_group(record["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 5
        while role_live(record):
            if time.monotonic() >= deadline:
                return
            time.sleep(0.01)
        record["ended_at"] = timestamp()
        if result == "timed-out":
            record.update(outcome=result, error="role deadline expired")
        elif result == "startup":
            if "receipt_sha256" in record:
                record["outcome"] = "unavailable"
            else:
                record.update(outcome="failed", exit=1)
        else:
            record["exit"] = int(result)
            record.update(ROLE_RESULTS[record.get("driver", "codex")](record, record["exit"]))
            if "receipt_sha256" in record and record["outcome"] == "ok":
                record.update(bound_output(record))
        cleanup(record)
        save_role(key, record)


def _held(path):
    with open(path, "rb") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def _alive(record):
    return _held(Path(record["log"]).parent / "alive")


def role_live(record):
    """No release until the supervisor, inherited log lease and process group are gone."""
    pid = record.get("pid")
    if type(pid) is not int or pid <= 0:
        return True
    try:
        if _alive(record) or (record.get("tree_lease") and _held(record["log"])):
            return True
        if not _signal_group(pid, 0):
            return False
        # Some systems keep an orphaned zombie in its group until init reaps it.
        listing = subprocess.run(["/bin/ps", "-ax", "-o", "pgid=,stat="], capture_output=True,
                                 text=True, check=True, timeout=2)
        rows = [row.split() for row in listing.stdout.splitlines() if row.strip()]
        if not rows or any(len(row) != 2 or not row[0].isdigit() for row in rows):
            return True
        group_states = [state for group, state in rows if int(group) == pid]
        if not group_states:
            return _signal_group(pid, 0)
        return any(not state.startswith("Z") for state in group_states)
    except (OSError, OverflowError, subprocess.SubprocessError):
        return True


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False


def _refresh(key, role_id, stop=False):
    initial = load_role(key, role_id)
    require_owner(initial)
    if initial["outcome"] or (not stop and role_live(initial)):
        return initial
    with _locked(initial, blocking=stop) as locked:
        if not locked:
            return initial
        record = load_role(key, role_id)
        if record["outcome"]:
            return record
        if stop and _alive(record):
            pid = record["pid"]
            _signal_group(pid, signal.SIGTERM)
            deadline = time.monotonic() + 2
            while role_live(record):
                if time.monotonic() >= deadline:
                    if _alive(record):
                        _signal_group(pid, signal.SIGKILL)
                    break
                time.sleep(0.05)
            deadline = time.monotonic() + 3
            while role_live(record) and time.monotonic() < deadline:
                time.sleep(0.05)
        if role_live(record):
            return record
        if stop:
            record.update(outcome="stopped", error="role stopped")
        else:
            record.update(outcome="failed", error="role supervisor exited without a result")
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
    require_owner(record)
    with _locked(record):
        record = load_role(key, role_id)
        if record.get("released_at") or not record.get("outcome"):
            return record
        writer = "writer_owner" in record
        if writer and role_live(record):
            raise Problem(f"writer {role_id} still has live or uncertain descendants")
        fields = step(record) or {}
        if writer:
            fields["released_at"] = timestamp()
        if fields:
            record.update(fields)
            save_role(key, record)
        return record


if __name__ == "__main__":
    if sys.argv[1] == "--finish":
        finish(sys.argv[2], sys.argv[3], sys.argv[4])
    elif sys.argv[1] == "--claude":
        sys.exit(claude_role.run(load_role(sys.argv[2], sys.argv[3]), sys.argv[4]))
    elif sys.argv[1] == "--gemini":
        sys.exit(gemini_role.run(load_role(sys.argv[2], sys.argv[3]), sys.argv[4]))
    else:
        supervise(sys.argv[1], sys.argv[2], sys.argv[3:])
