"""What a pull request needs before it is merged, as pure functions over facts the caller read (#840): no gh or git
call and no other harness_lib module, so a tool and a hook can judge by the same rule. See docs/design.md.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations


def check_ran(entries):
    """(whether a check really ran and succeeded, the reason when none did, else "") from the check entries of one
    head (autoland.check_entries). Only a check run whose conclusion is SUCCESS counts, whatever its name: a skipped
    or neutral run did no work, and any session with the owner's login can post a commit status. A failed or a
    pending entry beside it is not judged here: that is autoland.overall's answer, which the caller reads first."""
    if any(e["kind"] == "run" and e["bucket"] == "pass" and e["state"] == "SUCCESS" for e in entries):
        return True, ""
    seen = ", ".join(f"{e['name']} ({'commit status' if e['kind'] == 'status' else e['state'].lower()})"
                     for e in entries)
    return False, f"no check ran (only {seen})" if seen else "no check ran (none is registered)"
