"""The harness's LaunchAgents: the installed ones, checked by scripts/install.sh after it publishes a release (#838),
and the daily ones of harness-digest and harness-golden, whose `--install-launchd` and `--uninstall-launchd` are here.

Each must run its tool through the `active-plugin` link, which outlives the dated release folders. The check looks only
at agents already in ~/Library/LaunchAgents; the tools' own `--install-launchd` commands add them.
"""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shlex
import shutil
import stat
import sys

from harness_lib.active_plugin import stable_plugin
from harness_lib.cli import Problem
from harness_lib.text import harness_home, home, one_line, write_text
from harness_lib.work_core import LAUNCHD_LABEL, WATCHDOG_LAUNCHD_LABEL
from harness_lib.work_ops import launchctl

DEADCODE_LABEL = "com.ryaneskuri.harness-deadcode"      # and one per repository, "<this>.<repo key>"
DIGEST_LABEL, GOLDEN_LABEL = "com.ryaneskuri.harness-digest", "com.ryaneskuri.harness-golden"
TOOLS = {DEADCODE_LABEL: "harness-deadcode", LAUNCHD_LABEL: "harness-work", WATCHDOG_LAUNCHD_LABEL: "harness-work",
         DIGEST_LABEL: "harness-digest", GOLDEN_LABEL: "harness-golden",
         "com.ryaneskuri.harness-compute-watchdog": "harness-compute"}


# --------------------------------------------------------------- one daily agent
def plist_path(label):
    return home("Library", "LaunchAgents", f"{label}.plist")


def install_daily(label, arguments, hour, minute, log):
    """Write the LaunchAgent `label`, which runs its tool with `arguments` every day at that time, its output in the
    file `log`, and load it. Prints one line; Problem when it cannot be written or loaded."""
    path, name = plist_path(label), TOOLS[label]
    tool = f"bin/{name}"
    script = str(stable_plugin(Path(__file__).resolve().parents[2], tool) / tool)      # outlives the releases (#838)
    job_path = ":".join(["/opt/homebrew/bin", "/usr/local/bin", home(".local", "bin"), "/usr/bin", "/bin"])
    python = shutil.which("python3", path=job_path) or sys.executable    # the python3 the job's own PATH finds
    job = {"Label": label, "ProgramArguments": [python, script, *arguments],
           "StartCalendarInterval": {"Hour": hour, "Minute": minute}, "EnvironmentVariables": {"PATH": job_path},
           "StandardOutPath": log, "StandardErrorPath": log, "RunAtLoad": False}
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            plistlib.dump(job, fh)
    except OSError as err:
        raise Problem(f"cannot write {path}: {err.strerror or err}") from None
    domain, runs = f"gui/{os.getuid()}", f"it runs daily at {hour:02}:{minute:02}, log {log}"
    launchctl(["bootout", f"{domain}/{label}"])          # an older copy; failing means none was loaded
    code, why = launchctl(["bootstrap", domain, path])
    if code == 0:
        print(f"{name}: wrote {path} and loaded it (launchctl bootstrap {domain}); {runs}")
        return
    code2, why2 = launchctl(["load", "-w", path])
    if code2 == 0:
        print(f"{name}: wrote {path}; launchctl bootstrap failed ({why}), loaded it with launchctl load -w instead; "
              f"{runs}")
        return
    raise Problem(f"wrote {path} but could not load it: launchctl bootstrap: {why}; launchctl load -w: {why2}")


def uninstall(label):
    """Unload the LaunchAgent `label` and remove its plist, whether or not they are there. Prints one line."""
    path = plist_path(label)
    code, why = launchctl(["bootout", f"gui/{os.getuid()}/{label}"])
    unloaded = "unloaded it (launchctl bootout)" if code == 0 else f"it was not loaded ({why})"
    try:
        os.remove(path)
        removed = f"removed {path}"
    except FileNotFoundError:
        removed = f"no {path} to remove"
    except OSError as err:
        raise Problem(f"{unloaded}; cannot remove {path}: {err.strerror or err}") from None
    print(f"{TOOLS[label]}: {unloaded}; {removed}")


# --------------------------------------------------------------- the installed ones
def refresh_agents():
    """Move every installed harness agent to the link and load it again, one line each; never raises for an agent."""
    folder = home("Library", "LaunchAgents")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        label, ext = os.path.splitext(name)
        tool = TOOLS[DEADCODE_LABEL] if label.startswith(f"{DEADCODE_LABEL}.") else TOOLS.get(label)
        if ext != ".plist" or not tool:
            continue
        try:
            status = _refresh(label, tool, os.path.join(folder, name))
        except Exception as err:        # whatever one plist holds, the others still get their turn
            status = f"could not be checked or repaired ({type(err).__name__}: {err})"
        print(one_line(f"LaunchAgent {label}: {status}"))


def _refresh(label, tool, path):
    """What was done with the agent `label` of `tool`, whose plist is `path`."""
    with open(path, "rb") as fh:
        job = plistlib.load(fh)
    args = job.get("ProgramArguments") if isinstance(job, dict) and job.get("Label") == label else None
    if not (isinstance(args, list) and len(args) > 1 and all(isinstance(a, str) for a in args)
            and os.path.basename(args[1]) == tool):
        return f"left as it is: {path} is not as {tool} writes it"
    domain = f"gui/{os.getuid()}"
    if "--repo" in args[:-1]:
        at = args.index("--repo") + 1
        if not os.path.isdir(args[at]):
            again = " ".join([tool, *args[2:at], "<new folder>", *args[at + 1:], "--install-launchd"])
            return (f"left as it is: its folder {args[at]} is gone; install it again from the new folder ({again}), "
                    f"then remove this one (launchctl bootout {domain}/{label}; rm {shlex.quote(path)})")
    program = harness_home("active-plugin", "bin", tool)
    if not os.path.isfile(program):
        return f"left as it is: there is no {program}"
    # Kept from before the change until the agent is loaded: a right plist does not show that a load failed.
    pending = harness_home("launchd-reload", label)
    if args[1] == program and not os.path.exists(pending):
        return "already runs through active-plugin"
    write_text(pending, "", prefix=".reload-")
    if args[1] != program:
        args[1] = program
        target = os.path.realpath(path)                 # a symlinked plist stays a symlink
        mode = stat.S_IMODE(os.stat(target).st_mode)
        write_text(target, plistlib.dumps(job, sort_keys=False).decode("utf-8"), prefix=f".{label}-")
        os.chmod(target, mode)
    launchctl(["bootout", f"{domain}/{label}"])         # the older copy; failing means none was loaded
    code, why = launchctl(["bootstrap", domain, path])
    if code != 0:
        return (f"runs {program} but is not loaded ({why}); load it with launchctl bootstrap {domain} "
                f"{shlex.quote(path)}, or run this installer again")
    os.unlink(pending)
    return f"runs {program}, loaded again"
