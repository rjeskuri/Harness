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
def codex_login(executable="codex"):
    """The executable/login part shared by optional GPT and the selected Codex driver."""
    if not shutil.which(executable):
        return "codex missing from PATH"
    try:
        login = subprocess.run([executable, "login", "status"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "Codex login check failed"
    return "Codex login unavailable" if login.returncode else None


def gpt_mode(main):
    """HARNESS_GPT for the main checkout `main` (None outside one): the setting committed at its HEAD, then the
    environment, then the machine settings; auto by default."""
    key = "HARNESS_GPT"
    project = committed_env(main, "HEAD") if main else {}
    mode = (setting_from(key, project)
            or setting(key, settings_env(os.path.expanduser("~"), ("settings.json",))) or "auto").lower()
    if mode not in ("off", "auto", "on"):
        raise Problem("HARNESS_GPT must be auto, on or off")
    return mode


@lru_cache(maxsize=None)
def gpt_status(repo):
    mode = gpt_mode(main_checkout(repo))
    reason = "HARNESS_GPT=off" if mode == "off" else None
    if not reason:
        reason = codex_login()
    return {"mode": mode, "available": reason is None, "reason": reason or "Codex logged in"}
