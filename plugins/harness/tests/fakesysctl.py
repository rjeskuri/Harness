#!/usr/bin/env python3
"""A stand-in for macOS `sysctl`, the memory-pressure probe of harness-work dispatch (#704).

The tests point HARNESS_SYSCTL at it (work_support and pr_support put it in fakebin as `sysctl`). It answers only a
passive read of kern.memorystatus_vm_pressure_level, as `sysctl -n kern.memorystatus_vm_pressure_level` (the value
alone) or `sysctl kern.memorystatus_vm_pressure_level` ("name: value"); any other name, or a write (`name=value`),
fails as an unknown oid.

FAKESYSCTL_LEVELS names a file of whitespace-separated answers; call i gets answer i, the last one repeating, so a
file of one answer is a constant level. Unset, or the file missing: always "1" (normal). An answer is
- an integer: that level (1 normal, 2 warning, 4 critical), printed;
- "lots": a malformed value, printed;
- "unsupported": no such oid on this host, exit 1;
- "slow": sleeps 60 seconds before printing 4 (critical), for the probe's timeout;
- "<answer>@held": that answer while the dispatch lock is held by another process (the dispatcher reading under
  it), else "1": a reading taken outside the lock is normal, one taken under it is not.
Each call appends a JSON line to <FAKESYSCTL_LEVELS>.calls before answering: its argv, its answer, and whether
the dispatch lock (~/.claude/harness/dispatch.lock) was held by another process at that moment ("held", "free",
or "none" when the lock file does not exist)."""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time

OID = "kern.memorystatus_vm_pressure_level"


def lock_state():
    path = os.path.join(os.environ.get("HOME", ""), ".claude", "harness", "dispatch.lock")
    if not os.path.exists(path):
        return "none"
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "held"
        fcntl.flock(fh, fcntl.LOCK_UN)
        return "free"


def main(argv):
    levels = os.environ.get("FAKESYSCTL_LEVELS")
    answer = "1"
    if levels:
        try:
            with open(levels, encoding="utf-8") as fh:
                answers = fh.read().split()
        except OSError:
            answers = []
        try:
            with open(levels + ".calls", encoding="utf-8") as fh:
                done = sum(1 for _ in fh)
        except OSError:
            done = 0
        if answers:
            answer = answers[min(done, len(answers) - 1)]
        lock = lock_state()
        if answer.endswith("@held"):
            answer = answer[: -len("@held")] if lock == "held" else "1"
        with open(levels + ".calls", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv, "answer": answer, "lock": lock}) + "\n")
    names = [a for a in argv if not a.startswith("-")]
    if names != [OID] or answer == "unsupported":
        bad = names[0] if names else ""
        sys.stderr.write(f"sysctl: unknown oid '{bad}'\n")
        return 1
    if answer == "slow":
        time.sleep(60)
        answer = "4"
    value = answer
    print(value if "-n" in argv else f"{OID}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
