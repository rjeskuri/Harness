"""Optional OpenAI consultation policy, shared by the PR and consultation tools."""
from functools import lru_cache
import os
import shutil
import subprocess

from harness_lib.cli import Problem
from harness_lib.repo import main_checkout
from harness_lib.settings import committed_env, setting, setting_from, settings_env

UNAVAILABLE = 75


@lru_cache(maxsize=None)
def gpt_status(repo):
    key = "HARNESS_GPT"
    main = main_checkout(repo)
    project = committed_env(main, "HEAD") if main else {}
    mode = (setting_from(key, project)
            or setting(key, settings_env(os.path.expanduser("~"), ("settings.json",))) or "auto").lower()
    if mode not in ("off", "auto", "on"):
        raise Problem("HARNESS_GPT must be auto, on or off")
    reason = "HARNESS_GPT=off" if mode == "off" else None
    if not reason:
        if not shutil.which("codex"):
            reason = "codex missing from PATH"
        else:
            try:
                login = subprocess.run(["codex", "login", "status"], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                if login.returncode:
                    reason = "Codex login unavailable"
            except (OSError, subprocess.TimeoutExpired):
                reason = "Codex login check failed"
    return {"mode": mode, "available": reason is None, "reason": reason or "Codex logged in"}
