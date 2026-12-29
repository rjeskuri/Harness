"""The self-hosted runners on the Mac (harness-runner, #420): one Docker container `runner-<repo>` per private
GitHub repository, registered as `harness-mac-<repo>` with the label `harness-mac`. harness-runner builds on
these helpers. harness-standup and harness-digest call runner_checks() to flag a project that needs a self-hosted
runner, by the `runs-on` of the workflows committed on its main, while GitHub has none online with the labels
(#841): with Docker or without, whatever the runner is called.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import shutil
import subprocess
import time

from harness_lib import redproof
from harness_lib.cli import Problem
from harness_lib.gh import gh_json, repo_slug
from harness_lib.text import first_line

CONTAINER_PREFIX = "runner-"
RUNNER_PREFIX = "harness-mac-"
CONFIG_DIR = "/home/runner/config"     # where the repository's named volume holds the registration
DOCKER_TIMEOUT = 5                     # seconds for a docker query (ps, inspect, logs)
CHECK_BUDGET = 6                       # seconds for one project's workflows and GitHub runner list in runner_checks
WORKFLOWS = ".github/workflows/"


def docker_binary():
    """docker on PATH, or None."""
    return shutil.which("docker")


def container_name(repo):
    return CONTAINER_PREFIX + repo


def runner_name(repo):
    return RUNNER_PREFIX + repo


def github_slug(origin_url):
    """OWNER/REPO for an origin on github.com, else None."""
    slug = repo_slug(origin_url or "")
    return slug if slug and slug.count("/") == 1 else None


def origin_slug(path, timeout=DOCKER_TIMEOUT):
    """The github.com OWNER/REPO of the project at `path` (its origin remote), else None."""
    try:
        done = subprocess.run(["git", "--no-optional-locks", "-C", path, "remote", "get-url", "origin"],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return github_slug(done.stdout.strip()) if done.returncode == 0 else None


def docker_containers(docker, timeout=DOCKER_TIMEOUT):
    """{container name: state} of every runner-* container, stopped ones included; Problem when docker does not
    answer (Docker Desktop not running)."""
    try:
        done = subprocess.run([docker, "ps", "-a", "--filter", f"name={CONTAINER_PREFIX}", "--format", "{{json .}}"],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Problem(f"docker ps timed out after {timeout} s") from None
    except OSError as err:
        raise Problem(f"cannot run docker ({docker}): {err.strerror or err}") from None
    if done.returncode != 0:
        raise Problem(f"docker ps failed: {first_line(done.stderr) or f'exit {done.returncode}'}")
    out = {}
    for line in done.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = str(row.get("Names") or "") if isinstance(row, dict) else ""
        if name.startswith(CONTAINER_PREFIX):
            out[name] = str(row.get("State") or "unknown")
    return out


def github_runner(slug, cwd=None, timeout=60):
    """GitHub's entry for the repository's runner harness-mac-<repo> (id, status, busy, ...), or None when none
    is registered; Problem when the list cannot be read."""
    data = gh_json(["api", f"repos/{slug}/actions/runners"], cwd, timeout=timeout)
    runners = data.get("runners") if isinstance(data, dict) else None
    want = runner_name(slug.split("/")[-1])
    for r in runners if isinstance(runners, list) else []:
        if isinstance(r, dict) and r.get("name") == want:
            return r
    return None


# --------------------------------------------------------------- which projects need a runner
def _value(line, key):
    """The text after `key:` on a YAML line that starts with that key, else None."""
    m = re.fullmatch(rf"""\s*(['"]?){key}\1\s*:(|\s.*)""", line)
    return m.group(2).strip() if m else None


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _block(lines, at):
    """The lines under the key on line `at`: the deeper ones, and list items beside it."""
    out, own = [], _indent(lines[at])
    for line in lines[at + 1:]:
        if _indent(line) < own or (_indent(line) == own and not line.lstrip().startswith("- ")):
            break
        out.append(line)
    return out


def _labels(lines, at, key):
    """The labels that `key` (runs-on, or labels in a group) names on line `at`: a string, a list in brackets or
    on lines, or a group's `labels`. [] for a value that holds an expression: only a run can tell what it is."""
    inline, block = _value(lines[at], key), _block(lines, at)
    text = "\n".join([inline] + block).strip()
    if "${{" in text:
        return []
    if text.startswith("{"):                                    # {group: macs, labels: [self-hosted, linux]}
        m = re.search(r"""\blabels['"]?\s*:\s*(\[[^\]]*\]|[^,}]*)""", text)
        text = m.group(1).strip() if m else ""
    elif not inline:
        for i, line in enumerate(block):
            if _value(line, "labels") is not None:
                return _labels(block, i, "labels")
    items = re.split(r"[,\n]", text.strip("[]")) if text.startswith("[") else text.split("\n")
    return [item for item in (re.sub(r"^\s*- ", "", i).strip().strip("'\"") for i in items) if item]


def self_hosted_jobs(text):
    """The labels of each job of a workflow file that asks for `self-hosted`, in order. A line reader, as the
    standard library has no YAML: only a job's own `runs-on` counts, not one in a step, a script or a comment."""
    lines = [line for line in (re.sub(r"(^|\s)#.*", "", raw).rstrip() for raw in text.splitlines()) if line]
    found, in_jobs, job, keys = [], False, None, None           # job, keys: the indents of a job's id and its keys
    for at, line in enumerate(lines):
        indent = _indent(line)
        if indent == 0:
            in_jobs, job = _value(line, "jobs") is not None, None
        elif in_jobs and (job is None or indent <= job):
            job, keys = indent, None
        elif in_jobs:
            keys = indent if keys is None else keys
            if indent == keys and _value(line, "runs-on") is not None:
                found.append(_labels(lines, at, "runs-on"))
    return [labels for labels in found if "self-hosted" in map(str.lower, labels)]


def needed_labels(path, deadline):
    """The labels of each self-hosted job in the workflows committed on main: origin/main as last fetched, else the
    local main; [] with neither. Never the working tree. Problem when git does not answer by `deadline`."""
    try:
        for ref in redproof.BASE_REFS:
            listed = redproof.git(path, ["ls-tree", "-z", "--name-only", "--full-tree", ref, "--", WORKFLOWS], deadline)
            if listed.returncode == 0:
                break
        else:
            return []
        names = listed.stdout.decode("utf-8", "surrogateescape").split("\0")
        names = [n for n in names if n.endswith((".yml", ".yaml"))]
        blobs = redproof.file_blobs(path, [(ref, n) for n in names], deadline) if names else {}
    except subprocess.TimeoutExpired:
        raise Problem("git timed out") from None
    if blobs is None:
        raise Problem("git cat-file failed")
    return [labels for blob in blobs.values() for labels in self_hosted_jobs((blob or b"").decode("utf-8", "replace"))]


# --------------------------------------------------------------- what GitHub and Docker say of it
def github_runners(slug, cwd, timeout):
    """Every runner registered for the repository, from one gh call; Problem when the list cannot be read."""
    data = gh_json(["api", "--paginate", "--slurp", f"repos/{slug}/actions/runners"], cwd, timeout=timeout)
    pages = data if isinstance(data, list) else [data]
    return [r for page in pages if isinstance(page, dict) for r in page.get("runners") or [] if isinstance(r, dict)]


def _serving(labels, runners):
    """(github, name) for a job's labels: `online` when one online runner has them all, else `offline` when a
    runner that is not online has them all, else `missing`."""
    want = {label.lower() for label in labels}
    able = [r for r in runners if want <= {str(label.get("name")).lower() for label in r.get("labels") or []}]
    for r in able:
        if r.get("status") == "online":
            return "online", r.get("name")
    return ("offline", able[0].get("name")) if able else ("missing", None)


def not_online(info):
    """True when GitHub answered and a job of the checked project has no online runner."""
    return info["github"] not in (None, "online")


def runner_checks(paths, budget=CHECK_BUDGET):
    """({path: {"labels", "name", "github", "container", "state", "error"}}, docker_error) for the projects at
    `paths` on github.com whose main has a job that asks for `self-hosted`; any other project has no entry and
    costs no gh call. `labels` are those of the first job without an online runner, else of the first job;
    `github` (online, offline, missing) and `name` are the runner's for them, None with `error` when GitHub's list
    or the workflows (`labels` then []) could not be read. Docker is asked only when a runner is not online, for
    the state of the repository's container; docker_error says why it did not answer. Reading a project's workflows
    and its runner list gets `budget` seconds, the projects side by side."""
    slugs = {}

    def one(path):
        slugs[path] = slug = origin_slug(path)
        if slug is None:
            return None
        info = {"labels": [], "name": None, "github": None, "container": None, "state": None, "error": None}
        deadline = time.monotonic() + budget
        try:
            jobs = needed_labels(path, deadline)
            if not jobs:
                return None
            info["labels"] = jobs[0]
            runners = github_runners(slug, path, max(0.1, round(deadline - time.monotonic(), 1)))
            answers = [(labels, *_serving(labels, runners)) for labels in jobs]
            info["labels"], info["github"], info["name"] = next((a for a in answers if a[1] != "online"), answers[0])
        except Problem as err:
            info["error"] = str(err)
        except Exception as err:          # one project never stops the others
            info["error"] = f"{type(err).__name__}: {' '.join(str(err).split())}"
        return info

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(paths)))) as pool:
        found = {path: info for path, info in zip(paths, pool.map(one, paths)) if info}
    waiting = [path for path in found if not_online(found[path])]
    docker = docker_binary() if waiting else None
    if docker is None:
        return found, None
    try:
        containers = docker_containers(docker)
    except Problem as err:
        return found, str(err)
    for path in waiting:
        name = container_name(slugs[path].split("/")[1])
        if name in containers:
            found[path].update(container=name, state=containers[name])
    return found, None


def runner_problem(info):
    """The one-line reason a checked project needs attention, or None when online runners serve its jobs."""
    if not info or info["github"] == "online":
        return None
    labels = f"[{', '.join(info['labels'])}]"
    if info["error"]:
        what = f"GitHub's runners for {labels}" if info["labels"] else "the workflows on main"
        return f"could not read {what} ({info['error']})"
    where = "offline on GitHub" if info["github"] == "offline" else "none with these labels is registered on GitHub"
    box = f"; container {info['container']} {info['state']}" if info["container"] else ""
    return (f"no online runner for {labels} ({where}{box}): its pull requests' CI queues, for up to 24 h, "
            "instead of failing")


DOCKER_DOWN = "docker does not answer, so no container is shown: start Docker Desktop if a runner lives there ({why})"
