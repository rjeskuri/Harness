"""The harness's installed LaunchAgents, checked by scripts/install.sh after it publishes a release (#838).

Each must run its tool through the `active-plugin` link, which outlives the dated release folders. Only agents
already in ~/Library/LaunchAgents are looked at; the tools' own `--install-launchd` commands add them.
"""
from __future__ import annotations

import os
import plistlib
import shlex
import stat

from harness_lib.text import harness_home, home, one_line, write_text
from harness_lib.work_core import LAUNCHD_LABEL, WATCHDOG_LAUNCHD_LABEL
from harness_lib.work_ops import launchctl

DEADCODE_LABEL = "com.ryaneskuri.harness-deadcode"      # and one per repository, "<this>.<repo key>"
TOOLS = {DEADCODE_LABEL: "harness-deadcode", LAUNCHD_LABEL: "harness-work", WATCHDOG_LAUNCHD_LABEL: "harness-work",
         "com.ryaneskuri.harness-digest": "harness-digest",
         "com.ryaneskuri.harness-compute-watchdog": "harness-compute"}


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
