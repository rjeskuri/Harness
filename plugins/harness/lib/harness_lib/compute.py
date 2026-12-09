"""Shared cloud compute configuration, state layout, machine-wide lock and VM rate table.

Every Harness-registered repository shares one compute state folder under
`~/.claude/harness/compute/` serialized by `compute.lock` (fcntl.flock). Defaults target
Osaka (`japanwest`, Zone 3, `Standard_E4as_v5`: 4 vCPU / 32 GB RAM) to sit on a separate
Azure regional quota from `japaneast`, with clean settings/CLI overrides if the account is
upgraded to Pay-As-You-Go (e.g., `Standard_E8as_v5` 8 vCPU / 64 GB RAM).

Standard library only; works with Python 3.9 or newer.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import glob
import json
import os
import re
import secrets
import time

from harness_lib.cli import Problem
from harness_lib.gh import gh_binary, gh_run
from harness_lib.notify import notify
from harness_lib.paths import canonical_path
from harness_lib.registry import load_registry
from harness_lib.runners import origin_slug
from harness_lib.settings import committed_env, setting, setting_from, settings_env
from harness_lib.text import harness_home, home, now_iso, parse_iso, read_json, write_json

DEFAULT_LOCATION = "japanwest"
DEFAULT_OSAKA_ZONE = "3"
DEFAULT_SIZE = "Standard_E4as_v5"
DEFAULT_RG = "harness-compute"
DEFAULT_VM = "harness-compute"
DEFAULT_DISK_GB = 128
DEFAULT_DISK_SKU = "StandardSSD_LRS"
DEFAULT_PRIORITY = "Regular"
DEFAULT_AUTOSHUTDOWN_JST = "0200"
DEFAULT_REMOTE_USER = "harness"
DEFAULT_DATA_MOUNT = "/data"
DEFAULT_SSH_KEY = "~/.ssh/id_ed25519"
DEFAULT_CREDIT_USD = 180.0
DEFAULT_WARN_USD = 20.0
DEFAULT_FLOOR_USD = 5.0
DEFAULT_IDLE_MINUTES = 15
DEFAULT_LEASE_TTL_MIN = 120
SAFE_LEASE_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

VALID_PRIORITIES = ("Regular", "Spot")
VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3])([0-5]\d)$")

# Known Azure Linux Pay-As-You-Go rates (USD/hr, Japan East/West retail estimates) and
# quota family names from `az vm list-usage`.
VM_SPECS = {
    "Standard_B2s": {"vcpus": 2, "ram_gb": 4, "family": "standardBSFamily", "regular": 0.055, "spot": 0.015},
    "Standard_B2ms": {"vcpus": 2, "ram_gb": 8, "family": "standardBSFamily", "regular": 0.110, "spot": 0.025},
    "Standard_D4as_v5": {"vcpus": 4, "ram_gb": 16, "family": "standardDASv5Family", "regular": 0.224, "spot": 0.045},
    "Standard_D4s_v5": {"vcpus": 4, "ram_gb": 16, "family": "standardDSv5Family", "regular": 0.248, "spot": 0.050},
    "Standard_D8as_v5": {"vcpus": 8, "ram_gb": 32, "family": "standardDASv5Family", "regular": 0.448, "spot": 0.090},
    "Standard_D8s_v5": {"vcpus": 8, "ram_gb": 32, "family": "standardDSv5Family", "regular": 0.496, "spot": 0.100},
    "Standard_E4as_v5": {"vcpus": 4, "ram_gb": 32, "family": "standardEASv5Family", "regular": 0.290, "spot": 0.050},
    "Standard_E4as_v6": {"vcpus": 4, "ram_gb": 32, "family": "standardEav6Family", "regular": 0.300, "spot": 0.055},
    "Standard_E4as_v7": {"vcpus": 4, "ram_gb": 32, "family": "standardEasv7Family", "regular": 0.310, "spot": 0.060},
    "Standard_E4s_v5": {"vcpus": 4, "ram_gb": 32, "family": "standardESv5Family", "regular": 0.304, "spot": 0.055},
    "Standard_E4s_v6": {"vcpus": 4, "ram_gb": 32, "family": "standardEsv6Family", "regular": 0.315, "spot": 0.060},
    "Standard_E4s_v7": {"vcpus": 4, "ram_gb": 32, "family": "standardEsv7Family", "regular": 0.320, "spot": 0.060},
    "Standard_E8as_v5": {"vcpus": 8, "ram_gb": 64, "family": "standardEASv5Family", "regular": 0.548, "spot": 0.110},
    "Standard_E8s_v5": {"vcpus": 8, "ram_gb": 64, "family": "standardESv5Family", "regular": 0.608, "spot": 0.120},
    "Standard_E16as_v5": {"vcpus": 16, "ram_gb": 128, "family": "standardEASv5Family", "regular": 1.096, "spot": 0.220},
}

DISK_USD_PER_GB_MONTH = {
    "StandardSSD_LRS": 0.085,
    "Premium_LRS": 0.150,
    "Standard_LRS": 0.050,
}


# --------------------------------------------------------------- paths & time
def compute_dir(*parts):
    """~/.claude/harness/compute/<parts>."""
    return harness_home("compute", *parts)


def config_path():
    return compute_dir("config.json")


def state_path():
    return compute_dir("state.json")


def ledger_path():
    return compute_dir("ledger.jsonl")


def budget_path():
    return compute_dir("budget.json")


def leases_dir(*parts):
    return compute_dir("leases", *parts)


def hold_path():
    return compute_dir("hold.json")


def now_utc():
    """Current aware UTC datetime, or HARNESS_NOW when set (offline tests)."""
    raw = os.environ.get("HARNESS_NOW")
    if raw:
        parsed = parse_iso(raw)
        if parsed is not None:
            return parsed
    return dt.datetime.now(dt.timezone.utc)


def now_utc_iso():
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------- lock & state
@contextmanager
def compute_lock(timeout=10.0):
    """Machine-wide exclusive lock across every repository touching shared compute state."""
    path = compute_dir("compute.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a", encoding="utf-8")
    except OSError as err:
        raise Problem(f"cannot open compute lock {path}: {err}") from None
    with fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Problem(f"timed out waiting for compute lock {path}") from None
                time.sleep(0.05)
            except OSError as err:
                raise Problem(f"cannot lock {path}: {err}") from None
        yield


def load_state():
    data = read_json(state_path())
    return data if isinstance(data, dict) else {}


def save_state(state):
    try:
        write_json(state_path(), state, prefix=".compute-state-")
    except OSError as err:
        raise Problem(f"cannot write compute state: {err}") from None


# --------------------------------------------------------------- specs & config
def vm_spec(size):
    """Return {vcpus, ram_gb, family, regular, spot} for an Azure VM size name."""
    if size in VM_SPECS:
        return dict(VM_SPECS[size])
    match = re.match(r"^Standard_([A-Za-z]+)(\d+)(?:-\d+)?([a-z]*)(?:_(v\d+))?$", size)
    if not match:
        raise Problem(f"unrecognized Azure VM size: {size!r}")
    series, digits, suffix, ver = match.groups()
    vcpus = int(digits)
    # Reasonable memory-per-vCPU fallback by Azure series letter.
    mult = 8 if series.upper().startswith("E") else 4 if series.upper().startswith("D") else 2
    family = f"standard{series.upper()}{suffix.upper()}{ver or ''}Family"
    rate = round(vcpus * (0.075 if mult == 8 else 0.058), 3)
    return {"vcpus": vcpus, "ram_gb": vcpus * mult, "family": family, "regular": rate, "spot": round(rate * 0.2, 3)}


def hourly_rate(size, priority="Regular", *, custom_rate=None):
    if custom_rate is not None:
        return float(custom_rate)
    spec = vm_spec(size)
    return float(spec["spot"] if priority == "Spot" else spec["regular"])


def disk_hourly_rate(disk_gb, disk_sku=DEFAULT_DISK_SKU):
    monthly = float(disk_gb) * DISK_USD_PER_GB_MONTH.get(disk_sku, 0.085)
    return monthly / 730.0


def jst_hhmm_to_utc(hhmm):
    """Convert a JST HHMM string (e.g. '0200') to UTC HHMM ('1700') for az vm auto-shutdown."""
    m = HHMM_RE.match(str(hhmm).strip())
    if not m:
        raise Problem(f"invalid auto-shutdown time {hhmm!r}: expected HHMM (0000-2359)")
    hour, minute = int(m.group(1)), int(m.group(2))
    utc_hour = (hour - 9) % 24
    return f"{utc_hour:02d}{minute:02d}"


def _positive_int(raw, name):
    try:
        val = int(str(raw).strip())
    except ValueError:
        raise Problem(f"{name} must be a positive integer, not {raw!r}") from None
    if val <= 0:
        raise Problem(f"{name} must be a positive integer, not {raw!r}")
    return val


def _valid_name(value, label):
    if not VALID_NAME_RE.match(value):
        raise Problem(f"invalid {label} {value!r}: use letters, digits, '-' or '_'")
    return value


def _setting_allow_empty(name, file_env):
    """Like setting(), but distinguishes an explicit empty string from unset."""
    if name in os.environ:
        return os.environ[name].strip(), True
    if name in file_env and isinstance(file_env[name], (str, int, float)) and not isinstance(file_env[name], bool):
        return str(file_env[name]).strip(), True
    return None, False


def load_config(overrides=None):
    """Resolve compute configuration: CLI overrides > env > ~/.claude/settings.json > config.json > defaults."""
    overrides = {k: v for k, v in (overrides or {}).items() if v is not None}
    saved = read_json(config_path())
    saved = saved if isinstance(saved, dict) else {}
    user_env = settings_env(home(), ("settings.json",))

    def pick(key, env_name, default):
        if key in overrides:
            return overrides[key]
        val = setting(env_name, user_env)
        if val is not None:
            return val
        if key in saved and saved[key] not in (None, ""):
            return saved[key]
        return default

    location = _valid_name(str(pick("location", "HARNESS_COMPUTE_LOCATION", DEFAULT_LOCATION)), "location")
    size = str(pick("size", "HARNESS_COMPUTE_SIZE", DEFAULT_SIZE)).strip()
    vm_spec(size)  # validate size format early

    if "zone" in overrides:
        zone = str(overrides["zone"]).strip()
    else:
        z_val, z_set = _setting_allow_empty("HARNESS_COMPUTE_ZONE", user_env)
        if z_set:
            zone = z_val
        elif "zone" in saved and saved["zone"] is not None:
            zone = str(saved["zone"]).strip()
        else:
            zone = DEFAULT_OSAKA_ZONE if location.lower() == DEFAULT_LOCATION else ""

    priority = str(pick("priority", "HARNESS_COMPUTE_PRIORITY", DEFAULT_PRIORITY)).strip()
    if priority.lower() == "regular":
        priority = "Regular"
    elif priority.lower() == "spot":
        priority = "Spot"
    else:
        raise Problem(f"HARNESS_COMPUTE_PRIORITY must be Regular or Spot, not {priority!r}")

    resource_group = _valid_name(str(pick("resource_group", "HARNESS_COMPUTE_RG", DEFAULT_RG)), "resource group")
    vm_name = _valid_name(str(pick("vm_name", "HARNESS_COMPUTE_VM", DEFAULT_VM)), "VM name")
    disk_gb = _positive_int(pick("disk_gb", "HARNESS_COMPUTE_DISK_GB", DEFAULT_DISK_GB), "disk_gb")
    disk_sku = str(pick("disk_sku", "HARNESS_COMPUTE_DISK_SKU", DEFAULT_DISK_SKU)).strip()
    autoshutdown_jst = str(pick("autoshutdown_jst", "HARNESS_COMPUTE_AUTOSHUTDOWN", DEFAULT_AUTOSHUTDOWN_JST)).strip()
    if autoshutdown_jst.lower() in ("off", "none", ""):
        autoshutdown_jst = ""
        autoshutdown_utc = ""
    else:
        autoshutdown_utc = jst_hhmm_to_utc(autoshutdown_jst)

    ssh_raw = pick("ssh_key", "HARNESS_COMPUTE_SSH_KEY", "")
    ssh_key = os.path.expanduser(str(ssh_raw)) if ssh_raw else default_ssh_key()
    remote_user = _valid_name(str(pick("remote_user", "HARNESS_COMPUTE_USER", DEFAULT_REMOTE_USER)), "remote user")
    data_mount = str(pick("data_mount", "HARNESS_COMPUTE_DATA_MOUNT", DEFAULT_DATA_MOUNT)).strip()
    if not data_mount.startswith("/") or any(c.isspace() for c in data_mount):
        raise Problem(f"invalid data_mount {data_mount!r}: must be an absolute path without spaces")

    return {
        "location": location,
        "zone": zone,
        "size": size,
        "priority": priority,
        "resource_group": resource_group,
        "vm_name": vm_name,
        "disk_gb": disk_gb,
        "disk_sku": disk_sku,
        "autoshutdown_jst": autoshutdown_jst,
        "autoshutdown_utc": autoshutdown_utc,
        "ssh_key": ssh_key,
        "remote_user": remote_user,
        "data_mount": data_mount,
        "credit_usd": _nonneg_float(pick("credit_usd", "HARNESS_COMPUTE_CREDIT_USD", DEFAULT_CREDIT_USD), "credit_usd"),
        "warn_usd": _nonneg_float(pick("warn_usd", "HARNESS_COMPUTE_WARN_USD", DEFAULT_WARN_USD), "warn_usd"),
        "floor_usd": _nonneg_float(pick("floor_usd", "HARNESS_COMPUTE_FLOOR_USD", DEFAULT_FLOOR_USD), "floor_usd"),
        "idle_minutes": _nonneg_float(pick("idle_minutes", "HARNESS_COMPUTE_IDLE_MINUTES", DEFAULT_IDLE_MINUTES),
                                      "idle_minutes"),
        "custom_rate_usd_hr": _optional_float(pick("custom_rate_usd_hr", "HARNESS_COMPUTE_RATE_USD_HR", None),
                                              "HARNESS_COMPUTE_RATE_USD_HR"),
        "updated_at": now_iso(),
    }


def _nonneg_float(raw, name):
    try:
        val = float(str(raw).strip())
    except ValueError:
        raise Problem(f"{name} must be a non-negative number, not {raw!r}") from None
    if val < 0:
        raise Problem(f"{name} must be a non-negative number, not {raw!r}")
    return val


def _optional_float(raw, name):
    if raw is None or str(raw).strip() == "":
        return None
    return _nonneg_float(raw, name)


def default_ssh_key():
    """Prefer ~/.ssh/id_ed25519 when its .pub exists; else fall back to the sole ~/.ssh/*.pub key."""
    primary = os.path.expanduser(DEFAULT_SSH_KEY)
    if os.path.isfile(primary + ".pub"):
        return primary
    ssh_dir = home(".ssh")
    if os.path.isdir(ssh_dir):
        pubs = sorted(p for p in glob.glob(os.path.join(ssh_dir, "*.pub")) if os.path.isfile(p))
        with_priv = [p[:-4] for p in pubs if os.path.isfile(p[:-4])]
        if len(with_priv) == 1:
            return with_priv[0]
        if len(pubs) == 1:
            return pubs[0][:-4]
    return primary


# --------------------------------------------------------------- spend ledger & budget (#710)
def load_budget():
    data = read_json(budget_path())
    return data if isinstance(data, dict) else {}


def save_budget(data):
    try:
        write_json(budget_path(), data, prefix=".compute-budget-")
    except OSError as err:
        raise Problem(f"cannot write compute budget: {err}") from None


def load_ledger():
    path = ledger_path()
    if not os.path.isfile(path):
        return []
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = __import__("json").loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    return rows


def _append_ledger(entry):
    path = ledger_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(__import__("json").dumps(entry, ensure_ascii=False) + "\n")
    except OSError as err:
        raise Problem(f"cannot write compute ledger: {err}") from None


def record_interval_start(cfg, *, at=None):
    when = at or now_utc_iso()
    rate = hourly_rate(cfg["size"], cfg["priority"], custom_rate=cfg.get("custom_rate_usd_hr"))
    d_rate = disk_hourly_rate(cfg["disk_gb"], cfg["disk_sku"])
    _append_ledger({
        "event": "start",
        "at": when,
        "size": cfg["size"],
        "location": cfg["location"],
        "priority": cfg["priority"],
        "hourly_rate_usd": round(rate, 6),
        "disk_gb": cfg["disk_gb"],
        "disk_sku": cfg["disk_sku"],
        "disk_rate_usd_hr": round(d_rate, 6),
    })


def record_interval_stop(*, at=None, destroyed=False):
    when = at or now_utc_iso()
    _append_ledger({
        "event": "destroy" if destroyed else "stop",
        "at": when,
    })


def reconcile_budget(cfg, *, remaining=None, credit=None, note="", at=None):
    """Set a new remaining-credit anchor (or starting credit) and reset cleared warnings."""
    if remaining is None and credit is None:
        raise Problem("budget set requires --remaining or --credit")
    when = at or now_utc_iso()
    data = load_budget()
    if credit is not None:
        credit_val = _nonneg_float(credit, "credit")
        data["credit_usd"] = round(credit_val, 4)
        if remaining is None:
            remaining = credit_val
    else:
        data.setdefault("credit_usd", cfg["credit_usd"])

    rem_val = _nonneg_float(remaining, "remaining")
    data["anchor_remaining_usd"] = round(rem_val, 4)
    data["anchor_at"] = when
    if note:
        data["note"] = str(note)
    if rem_val > cfg["warn_usd"]:
        data["warn_notified_at"] = None
        data["floor_notified_at"] = None
    elif rem_val > cfg["floor_usd"]:
        data["floor_notified_at"] = None
    save_budget(data)
    return compute_budget(cfg)


def compute_budget(cfg=None, *, now=None):
    """Calculate spend from ledger events since the anchor plus any currently running VM/disk."""
    cfg = cfg or load_config()
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    bdata = load_budget()
    credit_usd = float(bdata.get("credit_usd", cfg["credit_usd"]))
    anchor_rem = float(bdata.get("anchor_remaining_usd", credit_usd))
    anchor_dt = parse_iso(bdata.get("anchor_at")) if bdata.get("anchor_at") else None

    events = load_ledger()
    running = False
    run_start = None
    run_rate = 0.0
    disk_present = False
    disk_start = None
    disk_rate = 0.0
    vm_spent = 0.0
    disk_spent = 0.0

    def _overlap_hours(start_dt, end_dt):
        if start_dt is None or end_dt <= start_dt:
            return 0.0
        eff_start = max(start_dt, anchor_dt) if anchor_dt is not None else start_dt
        if end_dt <= eff_start:
            return 0.0
        return (end_dt - eff_start).total_seconds() / 3600.0

    for ev in events:
        ev_dt = parse_iso(ev.get("at"))
        if ev_dt is None:
            continue
        kind = ev.get("event")
        if kind == "start":
            if running and run_start is not None:
                vm_spent += _overlap_hours(run_start, ev_dt) * run_rate
            running = True
            run_start = ev_dt
            run_rate = float(ev.get("hourly_rate_usd") or 0.0)
            if not disk_present:
                disk_present = True
                disk_start = ev_dt
                disk_rate = float(ev.get("disk_rate_usd_hr") or 0.0)
        elif kind == "stop":
            if running and run_start is not None:
                vm_spent += _overlap_hours(run_start, ev_dt) * run_rate
            running = False
            run_start = None
        elif kind == "destroy":
            if running and run_start is not None:
                vm_spent += _overlap_hours(run_start, ev_dt) * run_rate
            if disk_present and disk_start is not None:
                disk_spent += _overlap_hours(disk_start, ev_dt) * disk_rate
            running = False
            run_start = None
            disk_present = False
            disk_start = None

    if running and run_start is not None:
        vm_spent += _overlap_hours(run_start, now_dt) * run_rate
    if disk_present and disk_start is not None:
        disk_spent += _overlap_hours(disk_start, now_dt) * disk_rate

    spent_since_anchor = vm_spent + disk_spent
    remaining = max(0.0, anchor_rem - spent_since_anchor)
    total_spent = max(0.0, credit_usd - remaining)
    burn_rate = (run_rate if running else 0.0) + (disk_rate if disk_present else 0.0)
    hours_left = round(remaining / burn_rate, 2) if burn_rate > 0 else None

    warn_usd = float(cfg["warn_usd"])
    floor_usd = float(cfg["floor_usd"])
    if remaining <= floor_usd:
        status = "floor"
    elif remaining <= warn_usd:
        status = "warn"
    else:
        status = "ok"

    return {
        "credit_usd": round(credit_usd, 2),
        "anchor_remaining_usd": round(anchor_rem, 2),
        "anchor_at": bdata.get("anchor_at"),
        "spent_since_anchor_usd": round(spent_since_anchor, 4),
        "spent_usd": round(total_spent, 2),
        "remaining_usd": round(remaining, 2),
        "warn_usd": round(warn_usd, 2),
        "floor_usd": round(floor_usd, 2),
        "status": status,
        "burn_rate_usd_hr": round(burn_rate, 4),
        "hours_remaining": hours_left,
        "vm_running": running,
        "disk_present": disk_present,
    }


def evaluate_and_notify(cfg=None, *, now=None):
    """Evaluate budget thresholds and send a deduplicated macOS notification on warn/floor."""
    cfg = cfg or load_config()
    info = compute_budget(cfg, now=now)
    bdata = load_budget()
    notified = False
    when = (now.strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(now, dt.datetime) else now_utc_iso())

    if info["status"] == "floor" and not bdata.get("floor_notified_at"):
        notify(
            f"Azure compute credit at ${info['remaining_usd']:.2f} (<= ${info['floor_usd']:.2f} floor); "
            f"new starts blocked without --force",
            "harness-compute-budget",
            title="Harness Compute",
        )
        bdata["floor_notified_at"] = when
        bdata.setdefault("warn_notified_at", when)
        save_budget(bdata)
        notified = True
    elif info["status"] == "warn" and not bdata.get("warn_notified_at"):
        notify(
            f"Azure compute credit low: ${info['remaining_usd']:.2f} remaining (<= ${info['warn_usd']:.2f} warning)",
            "harness-compute-budget",
            title="Harness Compute",
        )
        bdata["warn_notified_at"] = when
        save_budget(bdata)
        notified = True

    info["notified"] = notified
    return info


def local_summary(now=None):
    """Read-only local compute summary for harness-standup and harness-digest (zero az calls).
    Returns None if harness-compute has never been initialized on this machine."""
    if not any(os.path.isfile(p) for p in (state_path(), budget_path(), ledger_path())):
        return None
    try:
        cfg = load_config()
        state = load_state()
        b = compute_budget(cfg, now=now)
    except Problem:
        return None
    return {
        "vm_name": state.get("vm_name") or cfg["vm_name"],
        "location": state.get("location") or cfg["location"],
        "size": state.get("size") or cfg["size"],
        "power_state": state.get("power_state") or ("running" if b["vm_running"] else "absent"),
        "remaining_usd": b["remaining_usd"],
        "spent_usd": b["spent_usd"],
        "credit_usd": b["credit_usd"],
        "warn_usd": b["warn_usd"],
        "floor_usd": b["floor_usd"],
        "status": b["status"],
        "burn_rate_usd_hr": b["burn_rate_usd_hr"],
    }


# --------------------------------------------------------------- leases, hold & lookahead (#711)
def pid_alive(pid):
    """Return True if POSIX process `pid` exists (or is owned by another user), False if dead."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lease_file(lease_id):
    if not SAFE_LEASE_RE.match(str(lease_id or "")):
        raise Problem(f"invalid lease id: {lease_id!r}")
    return leases_dir(f"{lease_id}.json")


def touch_active(at=None):
    when = at or now_utc_iso()
    state = load_state()
    prev = parse_iso(state.get("last_active_at"))
    cur = parse_iso(when)
    if prev is None or (cur is not None and cur >= prev):
        state["last_active_at"] = when
        state["updated_at"] = when
        save_state(state)


def active_leases(*, now=None, prune=True):
    """Return active non-expired, live-PID leases across all repositories; prune stale ones if requested."""
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    folder = leases_dir()
    if not os.path.isdir(folder):
        return []
    live = []
    pruned_any = False
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        rec = read_json(path)
        if not isinstance(rec, dict) or rec.get("released_at"):
            if prune:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        exp = parse_iso(rec.get("expires_at"))
        pid = rec.get("pid")
        expired = exp is not None and exp <= now_dt
        dead = isinstance(pid, int) and not pid_alive(pid)
        if expired or dead:
            pruned_any = True
            if prune:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        live.append(rec)
    if pruned_any and prune:
        touch_active(now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return live


def acquire_lease(repo_path, *, ticket=None, ttl_minutes=DEFAULT_LEASE_TTL_MIN, pid=None, reason="", now=None):
    if ttl_minutes <= 0:
        raise Problem("--ttl must be positive")
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    when = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires = (now_dt + dt.timedelta(minutes=float(ttl_minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")
    canon = canonical_path(os.path.abspath(os.path.expanduser(repo_path)))
    repo_name = os.path.basename(canon) or "repo"
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "-", repo_name)[:24]
    lid = f"{now_dt.strftime('%Y%m%dT%H%M%SZ')}-{safe_name}-{secrets.token_hex(4)}"
    rec = {
        "id": lid,
        "repo": canon,
        "repo_name": repo_name,
        "ticket": int(ticket) if ticket is not None else None,
        "pid": int(pid) if pid is not None else None,
        "reason": str(reason or ""),
        "acquired_at": when,
        "heartbeat_at": when,
        "expires_at": expires,
        "released_at": None,
    }
    try:
        write_json(_lease_file(lid), rec, prefix=".lease-")
    except OSError as err:
        raise Problem(f"cannot write lease {lid}: {err}") from None
    touch_active(when)
    return rec


def renew_lease(lease_id, *, ttl_minutes=DEFAULT_LEASE_TTL_MIN, now=None):
    if ttl_minutes <= 0:
        raise Problem("--ttl must be positive")
    path = _lease_file(lease_id)
    rec = read_json(path)
    if not isinstance(rec, dict) or rec.get("released_at"):
        raise Problem(f"lease {lease_id} not found or already released")
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    when = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["heartbeat_at"] = when
    rec["expires_at"] = (now_dt + dt.timedelta(minutes=float(ttl_minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json(path, rec, prefix=".lease-")
    touch_active(when)
    return rec


def release_lease(lease_id, *, now=None):
    path = _lease_file(lease_id)
    rec = read_json(path)
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    when = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(rec, dict):
        rec["released_at"] = when
        try:
            os.unlink(path)
        except OSError:
            pass
        touch_active(when)
        return rec
    touch_active(when)
    return {"id": lease_id, "released_at": when, "already_gone": True}


def set_hold(minutes, *, reason="", now=None):
    if minutes <= 0:
        raise Problem("--minutes must be positive")
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    when = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    until = (now_dt + dt.timedelta(minutes=float(minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {"created_at": when, "until": until, "reason": str(reason or "")}
    write_json(hold_path(), data, prefix=".compute-hold-")
    touch_active(when)
    return data


def clear_hold():
    path = hold_path()
    existed = os.path.isfile(path)
    if existed:
        try:
            os.unlink(path)
        except OSError:
            pass
    return {"cleared": existed}


def active_hold(*, now=None):
    data = read_json(hold_path())
    if not isinstance(data, dict):
        return None
    until = parse_iso(data.get("until"))
    now_dt = now if isinstance(now, dt.datetime) else now_utc()
    if until is None or until <= now_dt:
        return None
    return data


def compute_repos():
    """Registered projects opted into shared compute (HARNESS_COMPUTE=1 in committed or local settings)."""
    try:
        projects = load_registry()
    except Problem:
        return []
    out = []
    for p in projects:
        if not os.path.isdir(p.path):
            continue
        env_committed = committed_env(p.path, "HEAD")
        env_local = settings_env(p.path)
        if setting_from("HARNESS_COMPUTE", env_committed) == "1" or setting_from("HARNESS_COMPUTE", env_local) == "1":
            out.append(p)
    return out


def live_compute_runs(repos):
    """Unended local/remote run records in ~/.claude/harness/runs/ belonging to any compute-opted-in repo."""
    if not repos:
        return []
    by_canon = {canonical_path(p.path): p.name for p in repos}
    runs_folder = harness_home("runs")
    if not os.path.isdir(runs_folder):
        return []
    hits = []
    for path in sorted(glob.glob(os.path.join(runs_folder, "*.json"))):
        rec = read_json(path)
        if not isinstance(rec, dict) or rec.get("ended_at"):
            continue
        rpath = rec.get("repo")
        if not isinstance(rpath, str) or not rpath:
            continue
        canon = canonical_path(rpath)
        if canon in by_canon:
            ticket = rec.get("ticket")
            hits.append(f"{by_canon[canon]}#{ticket}" if ticket else by_canon[canon])
    return hits


def board_compute_work(repos, *, timeout=6):
    """Inspect open GitHub issues across compute-opted-in repos for active/queued modeling work.
    Matches open non-PR issues labeled `status:in-progress` OR (`status:ready` AND `compute`).
    Returns (queued_labels, errors)."""
    if not repos:
        return [], []
    if not gh_binary():
        return [], []
    queued = []
    errors = []
    for p in repos:
        slug = origin_slug(p.path)
        if not slug:
            continue
        try:
            done = gh_run(["api", f"repos/{slug}/issues?state=open&per_page=50"], p.path, timeout=timeout, log=False)
        except Problem as err:
            errors.append(f"{p.name}: {err}")
            continue
        if done.returncode != 0:
            errors.append(f"{p.name}: gh api exit {done.returncode}")
            continue
        try:
            items = json.loads(done.stdout or "[]")
        except ValueError:
            errors.append(f"{p.name}: invalid JSON from gh api")
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            labels = {str(lb.get("name") or "").lower() for lb in (item.get("labels") or []) if isinstance(lb, dict)}
            num = item.get("number")
            if not isinstance(num, int):
                continue
            if "status:in-progress" in labels or ("status:ready" in labels and "compute" in labels):
                queued.append(f"{p.name}#{num}")
    return queued, errors


# --------------------------------------------------------------- sync exclusions & remote paths (#712)
DEFAULT_SYNC_EXCLUDES = (
    ".git/",
    ".venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".env",
    ".env.*",
    "credentials/",
    "*.pem",
    "*.key",
)


def repo_remote_name(repo_path):
    canon = canonical_path(os.path.abspath(os.path.expanduser(repo_path)))
    base = os.path.basename(canon) or "repo"
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", base).strip(".-")
    return safe or "repo"


def safe_subpath(subpath):
    """Validate a relative path inside the remote repo workspace (never escapes with '..')."""
    if not subpath:
        return ""
    norm = os.path.normpath(str(subpath)).replace("\\", "/")
    if norm in (".", ""):
        return ""
    if norm.startswith("/") or norm == ".." or norm.startswith("../"):
        raise Problem(f"remote subpath must stay inside the repo workspace, not {subpath!r}")
    return norm


def sync_excludes(repo_path, extra=()):
    """Collect default secret/venv exclusions, .computeignore entries, HARNESS_COMPUTE_EXCLUDE and CLI extras."""
    out = list(DEFAULT_SYNC_EXCLUDES)
    seen = set(out)
    ignore_file = os.path.join(os.path.abspath(os.path.expanduser(repo_path)), ".computeignore")
    if os.path.isfile(ignore_file):
        try:
            with open(ignore_file, encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if line and not line.startswith("#") and line not in seen:
                        out.append(line)
                        seen.add(line)
        except OSError:
            pass
    env_excl = setting("HARNESS_COMPUTE_EXCLUDE", settings_env(repo_path))
    if env_excl:
        for pat in (p.strip() for p in env_excl.split(",") if p.strip()):
            if pat not in seen:
                out.append(pat)
                seen.add(pat)
    for pat in extra or ():
        pat = str(pat).strip()
        if pat and pat not in seen:
            out.append(pat)
            seen.add(pat)
    return out


# --------------------------------------------------------------- remote Harness bootstrap (#713, #724)
DEFAULT_HARNESS_REPO_URL = "https://github.com/rjeskuri/Harness.git"
DEFAULT_HARNESS_REF = "main"


def remote_cli_path(data_mount=DEFAULT_DATA_MOUNT):
    """Agnostic PATH prefix for non-interactive SSH commands so Harness bins plus claude, codex, and agy
    installed in ~/.local/bin, ~/.npm-global/bin, or /usr/local/bin are always found (#724)."""
    bin_dir = f"{data_mount.rstrip('/')}/harness/plugins/harness/bin"
    return f"{bin_dir}:$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:$PATH"


def build_bootstrap_script(*, data_mount=DEFAULT_DATA_MOUNT, repo_url=DEFAULT_HARNESS_REPO_URL,
                           ref=DEFAULT_HARNESS_REF, install_systemd=False):
    """Build an idempotent Linux setup script for bootstrapping the agnostic Harness on the VM.
    Never reads or transfers any local Mac keychain, .env, or auth files."""
    if any(ch in repo_url for ch in ("'", '"', "\n", "\r", ";", "&", "|", "`", "$")):
        raise Problem(f"invalid --repo-url: {repo_url!r}")
    if not re.fullmatch(r"[A-Za-z0-9._/@+-]{1,80}", str(ref or "")):
        raise Problem(f"invalid --ref: {ref!r}")
    harness_dir = f"{data_mount.rstrip('/')}/harness"
    bin_dir = f"{harness_dir}/plugins/harness/bin"
    cli_path = remote_cli_path(data_mount)

    lines = [
        "set -euo pipefail",
        f'export PATH="{cli_path}"',
        f"mkdir -p {data_mount.rstrip('/')}/repos {data_mount.rstrip('/')}/shared",
        "command -v python3 >/dev/null 2>&1 || { echo 'python3 missing' >&2; exit 1; }",
        "command -v git >/dev/null 2>&1 || { echo 'git missing' >&2; exit 1; }",
        "if ! command -v gh >/dev/null 2>&1; then",
        "  if command -v apt-get >/dev/null 2>&1; then",
        "    sudo mkdir -p -m 755 /etc/apt/keyrings",
        "    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null",
        "    sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg",
        '    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null',
        "    sudo apt-get update -qq && sudo apt-get install -y -qq gh || echo 'warning: could not auto-install gh' >&2",
        "  fi",
        "fi",
        f"if [ -d '{harness_dir}/.git' ]; then",
        f"  git -C '{harness_dir}' fetch origin",
        f"  git -C '{harness_dir}' checkout '{ref}'",
        f"  git -C '{harness_dir}' pull --ff-only origin '{ref}'",
        "else",
        f"  git clone --branch '{ref}' '{repo_url}' '{harness_dir}'",
        "fi",
        "python3 - <<'PY'",
        "import json, os, pathlib",
        "home = pathlib.Path.home()",
        f"block = '# harness-compute:begin\\nexport PATH=\"{cli_path}\"\\nexport HARNESS_SKIP_LOCAL=1\\n# harness-compute:end\\n'",
        "for rc in (home / '.bashrc', home / '.profile'):",
        "    text = rc.read_text(encoding='utf-8') if rc.exists() else ''",
        "    start = text.find('# harness-compute:begin')",
        "    end = text.find('# harness-compute:end')",
        "    if start != -1 and end != -1:",
        "        end = text.find('\\n', end) + 1 or len(text)",
        "        text = text[:start] + block + text[end:]",
        "    else:",
        "        if text and not text.endswith('\\n'):",
        "            text += '\\n'",
        "        text += block",
        "    rc.write_text(text, encoding='utf-8')",
        "cfg_path = home / '.claude' / 'settings.json'",
        "cfg_path.parent.mkdir(parents=True, exist_ok=True)",
        "try:",
        "    cfg = json.loads(cfg_path.read_text(encoding='utf-8')) if cfg_path.exists() else {}",
        "except ValueError:",
        "    cfg = {}",
        "if not isinstance(cfg, dict):",
        "    cfg = {}",
        "env = cfg.setdefault('env', {})",
        "if isinstance(env, dict):",
        "    env['HARNESS_SKIP_LOCAL'] = '1'",
        "cfg_path.write_text(json.dumps(cfg, indent=2) + '\\n', encoding='utf-8')",
        "PY",
    ]

    if install_systemd:
        lines += [
            "mkdir -p \"$HOME/.config/systemd/user\"",
            f"cat > \"$HOME/.config/systemd/user/harness-compute-watchdog.service\" <<'UNIT'\n"
            "[Unit]\n"
            "Description=Harness shared compute idle-check watchdog\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart=/usr/bin/env python3 {bin_dir}/harness-compute idle-check\n"
            "UNIT",
            "cat > \"$HOME/.config/systemd/user/harness-compute-watchdog.timer\" <<'UNIT'\n"
            "[Unit]\n"
            "Description=Run harness-compute idle-check every 5 minutes\n\n"
            "[Timer]\n"
            "OnBootSec=2min\n"
            "OnUnitActiveSec=5min\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
            "UNIT",
            "systemctl --user daemon-reload >/dev/null 2>&1 && systemctl --user enable --now harness-compute-watchdog.timer >/dev/null 2>&1 || true",
        ]

    lines += [
        "echo '=== Harness VM bootstrap check ==='",
        "for tool in python3 git rsync uv gh claude codex agy; do",
        "  if command -v \"$tool\" >/dev/null 2>&1; then echo \"  $tool: ok ($(command -v \"$tool\"))\"; else echo \"  $tool: missing\"; fi",
        "done",
        f"echo 'To wire Harness for all installed CLIs on this VM: sh {harness_dir}/scripts/install.sh --all'",
    ]
    return "\n".join(lines) + "\n"
