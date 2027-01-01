"""The decisions the yoriwake action makes outside the build.

Eight subcommands, each run by one step of `action.yml` and each reading its facts from the
environment:

- `deepen`: fetch the base of the pull request or merge queue run and deepen a shallow clone until
  selection has a base the restored maps are related to. Answers `history-ready`, and with
  `isolated-capture: nightly` notes the maps' age for the summary.
- `trusted`: on a pull request or merge queue run, write the trusted-map list from the digests a
  run of the default branch uploaded for the restored cache entry; an empty list on anything it
  cannot establish.
- `flags`: choose the run's yoriwake flags from the event, for Gradle or Maven. Answers `kind`,
  `flags` and `save`, and for a scheduled run with `isolated-capture: nightly` also `nightly`, with
  a note of which restored maps are whole for `keep`.
- `keep`: after the build of a scheduled run with `isolated-capture: nightly`, say by its exit code
  whether the maps may be saved: only ones it recorded in isolation and wrote whole.
- `summary`: write the job summary from the files this run's test tasks wrote, and stage each
  observation report for upload.
- `digests`: on a run that saved the map, stage every map's digest for upload as the artifact a
  selecting run's `trusted` looks up. Answers `artifact-name`, `path` and `count`.
- `stash` and `unstash`: move each task's `raw/` and `selection.tsv` out of the map directory
  before the save, and back after it.

Every path that cannot establish what selection needs ends in a run that selects nothing: only
the exact word `true` counts as an established map or history, and anything this script cannot
read becomes a warning, never a selection flag.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import NamedTuple

FULL_RUN_LABEL = "yoriwake:full-run"
# The events whose runs may select; each has its base in `selection_base`.
SELECTING_EVENTS = ("pull_request", "merge_group")
# A merge queue entry's branch, `gh-readonly-queue/<target>/pr-<number>-<commit>`.
QUEUED_PULL_REQUEST = re.compile(r"refs/heads/gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]+")

# The flags this action sets. One named in the action's inputs would change what runs without
# the action knowing, so such a run records instead. The build step in action.yml drops the
# same flags from the build command in bash; change both together.
OWNED_FLAG = re.compile(r"yoriwake\.(select|observe|complement|fullRun|base|trustedMaps)(=|$)")

# How each build tool takes a yoriwake flag: Gradle as a project property, Maven as a user
# property.
PREFIX = {"gradle": "-P", "maven": "-D"}


# Maven ignores the property without its build cache extension.
NO_BUILD_CACHE = {"gradle": "--no-build-cache", "maven": "-Dmaven.build.cache.enabled=false"}


def off(tool: str = "gradle") -> list:
    """Both mode flags, stated on every run that does not select: the command line outranks
    gradle.properties and the environment, where a `yoriwake.select` would otherwise make a
    recording run select."""
    return [f"{PREFIX[tool]}yoriwake.select=false", f"{PREFIX[tool]}yoriwake.observe=false"]


# Deepening steps for a shallow clone, after the base's own tip: commits from each tip, then all.
DEPTHS = (1, 50, 500, None)
FETCH_REPEAT_SECONDS = 15
# What git says when the server refused for now or the connection broke. A 403 is also a missing
# permission's answer, which git's message does not tell apart. The lookahead leaves out a fetch
# this script itself ended: git was killed, and its lock file would fail the second one.
REFUSED_FETCH = re.compile(
    r"returned error: (?:403|429|5\d\d)\b|HTTP (?:403|429|5\d\d)\b"
    r"|timed out(?! after \d+ seconds)|too slow|could(?: not|n't) connect"
    r"|connection (?:was )?(?:reset|closed|aborted)|not closed cleanly|empty reply from server"
    r"|early EOF|hung up unexpectedly|unexpected disconnect|SSL_ERROR_SYSCALL|SSL_read|recv error",
    re.IGNORECASE)
# These can come with a closed connection, and no second fetch finds what is not there.
MISSING_ON_REMOTE = re.compile(
    r"couldn't find remote ref|not our ref|unadvertised object|repository .*not found",
    re.IGNORECASE)

# The trusted-map list: the digests a run of the default branch uploaded, as an artifact named
# from the cache key it saved (keys hold characters artifact names reject).
ARTIFACT_PREFIX = "yoriwake-maps-"
LIST_MEMBER = "trusted.tsv"
LIST_LINE = re.compile(r"[^\t\r\n]+\t[0-9a-f]{64}")
DIGEST_LINE = re.compile(r"sha256 ([0-9a-f]{64})")
SHA = re.compile(r"[0-9a-f]{40}")
# Events whose runs ran the default branch's own workflow and code.
TRUSTED_EVENTS = ("push", "schedule")
# Runs asked for their artifacts: the runs at one commit are few, and the requests a lookup makes
# stay bounded whatever runs exist.
LOOKUP_CAP = 5
MAX_LIST_BYTES = 1 << 20

STAMP = re.compile(r"[0-9a-fA-F]{7,40}")
MAP_DIR_SUFFIX = re.compile(r"-[0-9a-f]{8}$")


# With `isolated-capture: nightly`: how old the first commit a map lacks may be before a pull
# request's run warns. A schedule that skips weekends stays silent on a Monday.
NIGHTLY_LATE_DAYS = 4


class Decision(NamedTuple):
    kind: str
    flags: list
    save: bool
    warnings: list
    nightly: bool = False  # the scheduled recording whose maps `keep` checks before the save


NO_NIGHTLY_MAP = ("with `isolated-capture: nightly` only a scheduled run saves one, which needs an "
                  "`on: schedule` trigger in the workflow")


class LabelsUnread(Exception):
    """Why the labels of a queued pull request are not known."""


class History(NamedTuple):
    ready: bool
    steps: int
    notes: list
    repeats: tuple = ()  # the notes on fetches that were tried again


def is_branch_name(name) -> bool:
    """A name git accepts as a branch and that cannot be read as an option or a refspec."""
    if not isinstance(name, str) or not name or name.startswith(("-", "/", ".")):
        return False
    if name.endswith(("/", ".", ".lock")) or ".." in name or "//" in name or "@{" in name:
        return False
    if name == "@" or "/." in name:
        return False
    return not any(ch in name for ch in " ~^:?*[\\") and all(31 < ord(ch) != 127 for ch in name)


def pull_request_base(payload):
    try:
        base = payload["pull_request"]["base"]["ref"]
    except (KeyError, TypeError):
        return None
    return base if is_branch_name(base) else None


def queue_target(payload):
    """The branch a merge queue run's entry is to be merged into."""
    try:
        ref = payload["merge_group"]["base_ref"]
    except (KeyError, TypeError):
        return None
    if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
        return None
    target = ref[len("refs/heads/"):]
    return target if is_branch_name(target) else None


def selection_base(event, payload):
    """The branch a run of a selecting event compares against, or None."""
    return queue_target(payload) if event == "merge_group" else pull_request_base(payload)


def queued_pull_request(payload):
    """The number of the pull request a merge queue run's entry adds, as text, or None."""
    try:
        found = QUEUED_PULL_REQUEST.fullmatch(payload["merge_group"]["head_ref"])
    except (KeyError, TypeError):
        return None
    return found.group(1) if found else None


def labels(payload):
    try:
        return {label["name"] for label in payload["pull_request"]["labels"]}
    except (KeyError, TypeError):
        return set()


def owned_flags(tasks: str, gradle_args: str, maven_args: str = "") -> list:
    """Whatever the tool: a flag in the other tool's input is as much the user's intent."""
    words = f"{tasks} {gradle_args} {maven_args}".split()
    return [token for token in words if OWNED_FLAG.search(token)]


def repository_default(payload) -> str:
    """The repository's default branch as the event names it, or an empty string."""
    try:
        name = payload["repository"]["default_branch"]
    except (KeyError, TypeError):
        return ""
    return name if isinstance(name, str) else ""


def scheduled_elsewhere(default_branch, repository_branch) -> bool:
    """Whether the `default-branch` input names another branch than the one GitHub runs schedules
    on. Pull requests trust only runs of the former, so they could use no scheduled run's map."""
    return bool(default_branch and repository_branch and default_branch != repository_branch)


def capture_forks(value: str):
    """`value` as the plugin takes it, a positive 32-bit count or `cores`; None for any other."""
    if value.lower() == "cores":
        return "cores"
    count = re.fullmatch(r"0*([1-9][0-9]{0,9})", value)
    return count[1] if count and int(count[1]) < 1 << 31 else None


def choose_flags(event, payload, *, observe, isolated_capture, default_branch, map_restored,
                 history_ready, job_total, key, tasks, gradle_args, trusted_list,
                 trusted_listed, trusted_ok, maven_args="", tool="gradle",
                 queued_labels=None, isolated_capture_forks="", isolated_nightly=False,
                 run_branch="") -> Decision:
    """The run kind, its build flags, and whether the map may be saved, for one event.

    `queued_labels` reads the labels of a merge queue entry's pull request, which that event does
    not carry; it is called only once nothing else keeps the run from selecting.

    With `isolated_nightly` a schedule records in isolation and is the only event that saves.
    `run_branch` is the branch a scheduled run is of, which that event does not carry.
    """
    repository_branch = run_branch if event == "schedule" else repository_default(payload)
    elsewhere = isolated_nightly and scheduled_elsewhere(default_branch, repository_branch)
    nightly = isolated_nightly and not elsewhere
    unusable = (f"GitHub runs schedules on {repository_branch} only, and pull requests trust maps "
                f"of the `default-branch` input's {default_branch} only, so "
                "`isolated-capture: nightly` cannot work here")
    p = PREFIX[tool]
    unselected = off(tool)
    capture, dropped = list(unselected), []
    if isolated_capture or nightly:
        capture.append(f"{p}yoriwake.isolatedCapture")
        forks = capture_forks(isolated_capture_forks)
        if forks:
            capture.append(f"{p}yoriwake.isolatedCaptureForks={forks}")
        elif isolated_capture_forks:
            # The plugin fails the build on a value it cannot read; the action never does.
            dropped.append(f"the `isolated-capture-forks` input is '{isolated_capture_forks}'; it "
                           "takes a count of 1 or more, or `cores`, so this run records without it")

    def record(why):
        return Decision("record", unselected, False, [f"{why}, so this run records every test"])

    # Before the saving events too: a map one leg saved would be restored by the others.
    if job_total > 1 and not key:
        return record(f"this job is one of {job_total} in a matrix and the `key` input is empty, "
                      "so its legs would share one map")

    if event == "schedule":
        if elsewhere:
            return Decision("record", unselected, False, [
                f"{unusable}: this run records and saves no map"])
        if nightly:
            # The pushes at this commit ran the same tests without isolation, and what they left in a
            # build cache would stand for the recording.
            capture.append(NO_BUILD_CACHE[tool])
        return Decision("record", capture, True, dropped, nightly)

    if event == "push":
        ref = payload.get("ref") if isinstance(payload, dict) else None
        default = default_branch or repository_branch
        if default and ref == f"refs/heads/{default}":
            if elsewhere:
                return Decision("record", unselected, True, [
                    f"{unusable}: this push records and saves as with `false`"])
            if nightly:
                # A map saved here would be the newest, and restored in place of the isolated one.
                return Decision("record", unselected, False, [] if map_restored else [
                    f"no map was restored, and this push saves none: {NO_NIGHTLY_MAP}"])
            return Decision("record", capture, True, dropped)
        if not default:
            why = "the default branch is unknown (set the `default-branch` input)"
        else:
            why = f"{ref} is not the default branch {default}"
        return Decision("record", unselected, False, [
            f"a push to {ref}: {why}, so this run records and saves no map"])

    if event not in SELECTING_EVENTS:
        return Decision("record", unselected, False, [
            f"the event {event or '(none)'} neither selects nor saves a map: this run records. "
            "The action selects on pull_request and merge_group and saves on a push to the "
            "default branch or a schedule"])

    named = owned_flags(tasks, gradle_args, maven_args)
    if named:
        return record(f"the inputs name {' '.join(named)}; the action owns those flags")
    base = selection_base(event, payload)
    if base is None:
        return record("the merge queue's target branch could not be read from the event"
                      if event == "merge_group" else
                      "the pull request's base branch could not be read from the event")
    if not map_restored:
        return record("no map was restored (a cache miss, or the restore failed)"
                      + (f"; {NO_NIGHTLY_MAP}" if nightly else ""))
    if history_ready is not True:
        return record(f"the history is not ready: no merge base with origin/{base}, or a "
                      "restored map's capture commit is not on it")
    # The lookup replaces the list before anything else, so only a lookup that finished proves
    # the list is its own and not one a restored cache entry put in its place.
    if not trusted_ok:
        return record("the trusted-map lookup did not finish")
    if not trusted_list:
        return record("the trusted-map list has no file")
    # A plugin that predates the list ignores it and would narrow from any map restored, so an
    # empty list is never left to the plugin to refuse.
    if not trusted_listed:
        return record("the trusted-map list names no map: no run of the default branch vouched "
                      "for the restored maps")
    # The flags reach the build word-split, so a path with whitespace would arrive cut in two and
    # fail the build instead of recording.
    if any(c.isspace() for c in trusted_list):
        return record(f"the trusted-map list's path holds whitespace: {trusted_list}")

    asked = labels(payload)
    if event == "merge_group":
        try:
            asked = queued_labels(payload)
        except LabelsUnread as error:
            return record(f"the labels of the queued pull request could not be read ({error})")

    if observe:
        flags = [f"{p}yoriwake.observe", f"{p}yoriwake.select=false"]
    else:
        flags = [f"{p}yoriwake.select", f"{p}yoriwake.observe=false"]
    flags.append(f"{p}yoriwake.base=origin/{base}")
    # The plugin then narrows only from a map the list names.
    flags.append(f"{p}yoriwake.trustedMaps={trusted_list}")
    if FULL_RUN_LABEL in asked:
        flags.append(f"{p}yoriwake.fullRun")
    return Decision("observe" if observe else "select", flags, False, [])


def _git(cwd, *args):
    # A fetch without credentials fails instead of asking for them: Git for Windows would open a
    # dialog nobody answers.
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"}
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, encoding="utf-8",
                                errors="replace", stdin=subprocess.DEVNULL, env=environment,
                                timeout=1800)
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)
    return result.returncode, (result.stdout if result.returncode == 0 else result.stderr).strip()


def capture_stamps(map_dir: Path):
    """Each task map's capture commit, as written; a map without one has nothing to relate."""
    stamps = {}
    if not map_dir.is_dir():
        return stamps
    for stamp_file in sorted(map_dir.glob("*/capture-commit")):
        try:
            stamps[stamp_file.parent.name] = stamp_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            stamps[stamp_file.parent.name] = ""
    return stamps


def deepen(base, map_dir, cwd) -> History:
    """Fetch `base` into origin/<base> and deepen until selection has a base the maps relate to.

    Ready when HEAD and origin/<base> have a merge base and every restored map's capture commit
    is an ancestor of origin/<base>. A shallow clone deepens both tips in steps, then
    unshallows; a full clone fetches the base once. A refused fetch is tried once more.
    """
    notes, repeats = [], []
    if not is_branch_name(base):
        return History(False, 0, [f"the base {base!r} is not a branch name"])
    code, shallow = _git(cwd, "rev-parse", "--is-shallow-repository")
    if code != 0:
        return History(False, 0, [f"not a git repository: {shallow}"])
    code, head = _git(cwd, "rev-parse", "HEAD")
    if code != 0:
        return History(False, 0, [f"HEAD does not resolve: {head}"])
    remote = f"refs/remotes/origin/{base}"
    refspec = f"+refs/heads/{base}:{remote}"
    stamps = capture_stamps(Path(map_dir))

    def fetch(options, wanted, what):
        command = ("fetch", "--no-tags", "--quiet", *options, "origin", wanted)
        code, out = _git(cwd, *command)
        if code != 0 and REFUSED_FETCH.search(out) and not MISSING_ON_REMOTE.search(out):
            repeats.append(f"fetching {what} from origin was refused and tried again after "
                           f"{FETCH_REPEAT_SECONDS} seconds: {' '.join(out.split())}")
            notes.append(repeats[-1])
            time.sleep(FETCH_REPEAT_SECONDS)
            code, out = _git(cwd, *command)
        return code, out

    def ready():
        code, _ = _git(cwd, "merge-base", "HEAD", remote)
        if code != 0:
            return f"no merge base between HEAD and origin/{base}"
        for task, stamp in stamps.items():
            if not STAMP.fullmatch(stamp):
                return f"the map {task} has a capture stamp that is not a commit"
            code, _ = _git(cwd, "merge-base", "--is-ancestor", stamp, remote)
            if code != 0:
                return f"the map {task} was captured at {stamp[:12]}, which is not on origin/{base}"
        return None

    depths = DEPTHS if shallow == "true" else ("full",)
    step = 0
    for step, depth in enumerate(depths, start=1):
        if depth is None and _git(cwd, "rev-parse", "--is-shallow-repository")[1] != "true":
            notes.append(f"step {step}: the clone is already complete")
            break
        if depth == "full":
            options = []
        elif depth is None:
            options = ["--unshallow"]
        else:
            options = [f"--depth={depth}"]
        code, out = fetch(options, refspec, base)
        if code != 0:
            notes.append(f"fetching {base} from origin failed: {out}")
            return History(False, step, notes, tuple(repeats))
        if depth not in ("full", 1):
            # HEAD may be a merge commit no branch holds, so its own history is fetched by id.
            code, out = fetch(options, head, "HEAD")
            if code != 0:
                notes.append(f"deepening HEAD failed: {out}")
        missing = ready()
        if missing is None:
            notes.append(f"history ready after step {step}")
            return History(True, step, notes, tuple(repeats))
        notes.append(f"step {step}: {missing}")
    return History(False, step, notes, tuple(repeats))


class Behind(NamedTuple):
    """How far a base branch is ahead of a map."""
    commit: str
    count: int
    exact: bool  # False when a shallow clone ends before the map's commit: `count` is a minimum
    since: int | None  # when the oldest of those commits was committed


def behind(cwd, base, commit) -> Behind | None:
    """The commits `base` gained after `commit`, a merged pull request counting as one."""
    status, out = _git(cwd, "log", "--first-parent", "--format=%ct %P",
                       f"{commit}..refs/remotes/origin/{base}")
    if status != 0:
        return None
    gained = [line.split() for line in out.splitlines()]
    if not gained:
        return Behind(commit, 0, True, None)
    when, *parents = gained[-1]
    return Behind(commit, len(gained), bool(parents), int(when))


def map_age(cwd, base, commits, now, scheduled):
    """What the job summary says of the age of the maps captured at `commits`, and a warning when
    a scheduled run should have recorded since, which `scheduled` says `base` has; either can be
    empty.

    The line is about the oldest map. The warning is about the newest: a map left by a test task
    that no longer exists stays old although every night records.
    """
    found = [behind(cwd, base, commit) for commit in sorted(set(commits))]
    if not found or None in found:
        return "", ""
    oldest, newest = max(found, key=lambda b: b.count), min(found, key=lambda b: b.count)
    which = "The restored map was" if len(found) == 1 else "The oldest of the restored maps was"
    line = (f"{which} recorded at commit {code(oldest.commit[:12])}; {code(base)} is "
            f"{'' if oldest.exact else 'at least '}{plural(oldest.count, 'commit')} ahead of it.")
    late = scheduled and newest.since is not None and now - newest.since > NIGHTLY_LATE_DAYS * 86400
    return line, (
        f"{base} moved on from the newest restored map more than {NIGHTLY_LATE_DAYS} days ago and no "
        "scheduled run has saved one since: check that the workflow's schedule is enabled and that "
        "its runs save a map" if late else "")


# --- the trusted-map list ------------------------------------------------------------------------


def artifact_name(key: str) -> str:
    return ARTIFACT_PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def parse_trusted_list(text: str) -> list:
    """The well-formed `<map directory>\t<sha256>` lines; any other line names no map."""
    return [line for line in text.splitlines() if LIST_LINE.fullmatch(line)]


def collect_digests(map_dir: Path) -> list:
    """Each task map's digest, as the plugin wrote it to `map-digest`, as list lines."""
    lines = []
    if not map_dir.is_dir():
        return lines
    for digest_file in sorted(map_dir.glob("*/map-digest")):
        try:
            found = DIGEST_LINE.fullmatch(digest_file.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            continue
        line = f"{digest_file.parent.name}\t{found.group(1)}" if found else ""
        if LIST_LINE.fullmatch(line):
            lines.append(line)
    return lines


def listed_any(path: str) -> bool:
    """Whether the list at `path` names at least one map."""
    try:
        return bool(path) and bool(parse_trusted_list(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return False


def write_list(path: Path, lines: list):
    """Replaced whole, so a reader sees the old list or the new one, never part of one."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    os.replace(temporary, path)


class GitHub:
    """The few REST calls the lookup makes, with stdlib urllib."""

    def __init__(self, api_url: str, repository: str, token: str):
        self.api = api_url.rstrip("/")
        self.repo = repository
        self.token = token

    def request(self, path: str):
        request = urllib.request.Request(f"{self.api}/repos/{self.repo}/{path}", headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "yoriwake-action",
        })
        if self.token:
            # Not copied onto a redirect, so the pre-signed storage URL an artifact's zip
            # redirects to never receives the token.
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return urllib.request.urlopen(request, timeout=30)

    def json(self, path: str):
        with self.request(path) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path} did not answer an object")
        return data

    def download(self, path: str) -> bytes:
        with self.request(path) as response:
            body = response.read(MAX_LIST_BYTES * 4 + 1)
        if len(body) > MAX_LIST_BYTES * 4:
            raise ValueError("the artifact is larger than a list of digests can be")
        return body


def key_commit(key: str):
    """The commit the cache key names: the action ends every key with the saving run's commit."""
    commit = key.rsplit("-", 1)[-1]
    return commit if SHA.fullmatch(commit) else None


def nightly_run(key: str):
    """The run a nightly map's key names, or None for any other key. Asked for directly, since any
    number of later scheduled runs can share its commit."""
    found = re.search(r"-nightly-([0-9]{1,18})-[0-9a-f]{40}$", key)
    return found[1] if found else None


def find_trusted(github: GitHub, *, name: str, branch: str, repo_id: str, events, head_sha: str,
                 run_id: str | None = None):
    """The newest artifact named `name` that a run of `events` on `branch` of this repository
    uploaded at `head_sha`, a commit `branch` contains, or None, and why candidates were passed
    over.

    The runs are found by the commit, so artifacts anyone else uploads under the name never
    crowd them out; at most LOOKUP_CAP of them are asked for their artifacts.
    """
    notes = []
    if run_id is not None:
        runs = [github.json(f"actions/runs/{int(run_id)}")]
    else:
        runs = []
        for wanted_event in events:
            listing = github.json(
                f"actions/runs?branch={urllib.parse.quote(branch, safe='')}&event={wanted_event}"
                f"&head_sha={head_sha}&per_page=100")
            runs += listing.get("workflow_runs") or []
    candidates = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        head_repository = run.get("head_repository_id",
                                  (run.get("head_repository") or {}).get("id"))
        if (run.get("event") in events and run.get("head_branch") == branch
                and run.get("head_sha") == head_sha and str(head_repository) == repo_id
                and (run_id is None or str(run.get("id")) == run_id)):
            candidates.append(run)
        else:
            notes.append(f"run {run.get('id')}: a {run.get('event')} run of "
                         f"{run.get('head_branch')} in repository {head_repository}, passed over")
    if not candidates:
        return None, notes
    # By the branch's commit, never its name: a tag can share the name.
    ref = github.json(f"git/ref/heads/{urllib.parse.quote(branch, safe='/')}")
    branch_sha = str((ref.get("object") or {}).get("sha"))
    if not SHA.fullmatch(branch_sha):
        raise ValueError(f"the branch {branch} did not resolve to a commit")
    try:
        status = github.json(f"compare/{head_sha}...{branch_sha}?per_page=1").get("status")
    except (urllib.error.URLError, OSError, ValueError) as error:
        notes.append(f"{head_sha[:12]} could not be compared with {branch} ({error})")
        return None, notes
    if status not in ("identical", "ahead"):
        notes.append(f"{branch} does not contain {head_sha[:12]} ({status})")
        return None, notes
    candidates.sort(key=lambda r: (str(r.get("created_at")), int(r.get("id") or 0)), reverse=True)
    for run in candidates[:LOOKUP_CAP]:
        listing = github.json(f"actions/runs/{int(run['id'])}/artifacts"
                              f"?name={urllib.parse.quote(name)}&per_page=100")
        found = []
        for artifact in listing.get("artifacts") or []:
            uploaded = artifact.get("workflow_run") or {}
            if (artifact.get("name") == name and artifact.get("expired") is False
                    and str(uploaded.get("id")) == str(run["id"])
                    and uploaded.get("head_sha") == head_sha
                    and str(uploaded.get("head_repository_id")) == repo_id):
                found.append(artifact)
        if found:
            newest = max(found, key=lambda a: (str(a.get("created_at")), int(a.get("id") or 0)))
            return newest, notes
        notes.append(f"run {run['id']}: no unexpired artifact {name} of its own")
    if len(candidates) > LOOKUP_CAP:
        notes.append(f"stopped after {LOOKUP_CAP} of {len(candidates)} candidates")
    return None, notes


def trusted_lines(github: GitHub, artifact) -> list:
    body = github.download(f"actions/artifacts/{int(artifact['id'])}/zip")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        member = archive.getinfo(LIST_MEMBER)
        if member.file_size > MAX_LIST_BYTES:
            raise ValueError("the list is larger than a list of digests can be")
        return parse_trusted_list(archive.read(member).decode("utf-8"))


# --- summary -------------------------------------------------------------------------------------


def cell(text) -> str:
    """Text from a file, safe inside a markdown table cell."""
    return re.sub(r"[^A-Za-z0-9 ._:;,=/()+-]", "?", str(text)).strip()


def task_label(dir_name: str) -> str:
    return MAP_DIR_SUFFIX.sub("", dir_name)


class Record(NamedTuple):
    notes: dict
    run: set
    skipped: set


def read_decisions(paths) -> Record | None:
    """Merge decision records: a test any writer included ran; one every writer excluded did not."""
    notes, verdicts, readable = {}, {}, False
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.rstrip("\n")
                if line.startswith("#!"):
                    key, _, value = line[2:].partition("\t")
                    notes.setdefault(key, value)
                    readable = readable or key == "record-version" or key == "outcome"
                elif line and not line.startswith("#"):
                    fields = line.split("\t")
                    if len(fields) != 3 or fields[1] not in ("included", "excluded"):
                        return None
                    verdicts.setdefault(fields[0], set()).add(fields[1])
    if not readable:
        return None
    # A record lists containers (an engine, a class) beside their tests; count only the leaves.
    containers = {test[:at + 1] for test in verdicts
                  for at in range(len(test)) if test.startswith("]/[", at)}
    leaves = {test: seen for test, seen in verdicts.items() if test not in containers}
    run = {test for test, seen in leaves.items() if "included" in seen}
    return Record(notes, run, set(leaves) - run)


def describe_run(notes: dict):
    """The run column and the forced-or-declined column for one task."""
    outcome = notes.get("outcome", "")
    why = notes.get("refusal-kind") or notes.get("full-run-kind") or ""
    declines = notes.get("declines", "")
    if "observed-outcome" in notes:
        observed = notes["observed-outcome"].split("\t")
        kind = "observed: would have " + (
            "narrowed" if observed[0] == "narrowed" else "run everything")
        why = next((token for token in reversed(observed[1:]) if token), "")
    elif outcome == "selection-not-requested":
        kind = "recorded"
    elif outcome == "narrowed":
        kind = "narrowed"
    elif outcome == "full-run":
        kind = "ran everything"
    elif outcome == "not-decided":
        kind = "not decided"
    else:
        kind = outcome or "unknown"
    reasons = [why] if why else []
    reasons += [d for d in declines.split(",") if d and d not in reasons]
    return kind, ", ".join(reasons)


def seconds(nanos) -> str:
    value = nanos / 1e9
    return f"{value:.3f}" if value < 1 else f"{value:.1f}"


def describe_observation(data: dict) -> str:
    outcome = data.get("observedOutcome")
    if outcome == "narrowed":
        head = "selection would have narrowed"
    else:
        why = data.get("refusalKind") or data.get("fullRunKind") or "no reason given"
        head = f"selection would have run everything ({cell(why)})"
    misses = len(data.get("wouldBeMisses") or [])
    parts = [
        head,
        f"{int(data.get('failures', 0))} failed, {int(data.get('failuresKept', 0))} of them kept",
        f"{misses} would-be miss" + ("" if misses == 1 else "es"),
        f"{int(data.get('wouldBeSkipped', 0))} tests would have been skipped, "
        f"{seconds(int(data.get('recordedInstrumentedTestNanos', 0)))} s of recorded test time "
        "(instrumented, summed over forks; not a wall-clock saving)",
    ]
    if data.get("complete") is False:
        parts.append(f"{int(data.get('testsWithoutVerdict', 0))} tests ran with no verdict")
    if data.get("note"):
        parts.append(cell(data["note"]))
    return "; ".join(parts)


def fresh(path: Path, since: float | None) -> bool:
    try:
        return since is not None and path.is_file() and path.stat().st_mtime >= since
    except OSError:
        return False


# --- the failing tests ---------------------------------------------------------------------------

LAST_RUN_VERSION = 1
MAX_LAST_RUN_BYTES = 64 << 20
# GitHub drops a step's whole summary over 1 MiB. Each group lists tests up to its share.
GROUP_BYTES = 150 << 10
SECTION_BYTES = 700 << 10
SHOWN = 10
NAMES_SHOWN = 3
FILES_SHOWN = 5
NAME_LENGTH = 200
# Of the failures a changed class caused, those the rule below finds no link for: counted over
# generated edits of one class each. The README names the figure too.
UNLINKED_CAUSED, CAUSED, MEASURED_ON = 60, 4054, "0.14.0"

LINKED, BEFORE, NO_LINK, NOT_PLACED = "linked", "before", "no-link", "not-placed"
GROUPS = (LINKED, BEFORE, NO_LINK, NOT_PLACED)

INCOMPLETE = {
    "jvm-did-not-finish": "a test JVM ended before its tests did",
    "stopped-early": "the build stops after a number of failures",
    "reported-class-missing": "the build tool's report names failed classes that are not listed here",
    "task-failed": "the build tool reports a failure the listed tests do not explain, or cannot tell",
    "runner-not-journaled": "yoriwake could not note what failed on this test runner",
    "develocity": "Develocity ran or chose the tests",
    "journal-unreadable": "what a test JVM noted could not be read whole",
}
# True of every run of such a task, so with a build that passed they say nothing of this one.
ALWAYS_INCOMPLETE = {"runner-not-journaled", "develocity"}

# What the plugin says of a map the trusted list does not vouch for, which it clears.
NOT_TRUSTED = {"map-untrusted", "map-unverified"}

# Why the plugin could not judge every change against a test, by the token of its `linkUnjudged`.
UNJUDGED = {
    "map-unreadable": "the map could not be read",
    "no-class-in-id": "its name gives no class",
    "rules-not-computed": "what the change reaches could not be worked out",
    "change-incomplete": "not everything that changed could be listed",
    "class-not-named": "a changed class reaches it, and which one could not be told",
    "changed-class-not-recorded": "the map cannot say which tests one of the changed classes reaches",
    "change-set-empty": "no change that counts for its task was found",
    "declarations-not-read": "what a test of its class may declare that it depends on was not compared "
                             "with the change",
}

ID_SEGMENT = re.compile(r"\[([^\[\]:/]+):([^\[\]]*)\]")
# A plain JUnit 4 test, whose method is written as the runner names it, a row of a parameterized one
# after it: `sums[0]`, `sums[1: x=2]`. No method's own name can hold a `[`, and no segment follows.
PLAIN_ID = re.compile(r"\[engine:junit4\]/\[class:([^\[\]]*)\]/\[method:(.*?)\]?", re.DOTALL)
CLASS_KINDS = {"class", "class-template", "runner", "spec"}
NESTED_KINDS = {"nested-class", "nested-class-template"}
INVOCATION_KINDS = {"invoc", "test-template-invocation", "class-template-invocation", "dynamic-test",
                    "dynamic-container", "iteration"}


def code(text) -> str:
    """Text a pull request may have chosen, as one code span on one line: GitHub makes no link,
    mention, HTML or formatting of what is in one, and nothing in it can end it."""
    text = str(text)
    clean = "".join(
        "?" if ch == "`" or unicodedata.category(ch)[0] == "C"
        else " " if ch.isspace() else ch for ch in text[:NAME_LENGTH])
    return f"`{clean.strip() or '?'}{'...' if len(text) > NAME_LENGTH else ''}`"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


class ChangedClass(NamedTuple):
    name: str
    file: str | None


class Failure(NamedTuple):
    """One entry of `failures` in last-run.json; the plugin's reference describes the fields.
    `unjudged` is None only when the file says that everything that changed was judged."""
    id: str
    container: bool
    finished: bool
    passed_on_retry: bool
    before: str
    link: str
    unjudged: str | None
    own: list
    own_count: int
    of_class: list
    of_class_count: int
    rules: list


class LastRun(NamedTuple):
    task: str
    map: bool
    change_set: bool
    refusal: str
    map_digest: str
    map_commit: str
    complete: bool
    incomplete: list
    also_changed: list
    failures: list


def text_of(value) -> str:
    return value if isinstance(value, str) else ""


def dicts(value) -> list:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def strings(value) -> list:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def changed_classes(value) -> list:
    return [ChangedClass(text_of(item.get("name")), text_of(item.get("file")) or None)
            for item in dicts(value)]


def read_last_run(path: Path) -> LastRun:
    """The file, or a ValueError that says why not without quoting it."""
    if path.stat().st_size > MAX_LAST_RUN_BYTES:
        raise ValueError("it is too large")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:  # an undecodable byte is one too
        raise ValueError("it is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("failures"), list):
        raise ValueError("it is not what the plugin writes")
    if data.get("version") != LAST_RUN_VERSION:
        raise ValueError("this action does not know its version")
    failures = []
    for item in data["failures"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("it is not what the plugin writes")
        own = changed_classes(item.get("changedClasses"))
        of_class = changed_classes(item.get("classChangedClasses"))

        def count(name, listed):
            value = item.get(name)
            return max(value, len(listed)) if type(value) is int else len(listed)

        unjudged = item.get("linkUnjudged", "absent")
        unjudged = None if unjudged is None else str(unjudged)
        failures.append(Failure(
            item["id"], item.get("type") == "container", item.get("outcome") != "DID_NOT_FINISH",
            item.get("passedOnRetry") is True, text_of(item.get("outcomeAtCapture")),
            text_of(item.get("link")), unjudged, own, count("changedClassCount", own), of_class,
            count("classChangedClassCount", of_class), strings(item.get("rules"))))
    notes = data.get("run") if isinstance(data.get("run"), dict) else {}
    return LastRun(text_of(data.get("task")), data.get("map") is True,
                   data.get("changeSet") is True, text_of(notes.get("refusalKind")),
                   text_of(data.get("mapDigest")), text_of(data.get("mapCommit")),
                   data.get("complete") is True, dicts(data.get("incomplete")),
                   strings(data.get("alsoChangedUnlinked")), failures)


def paths_between(cwd, *commits):
    """The files that differ, from the repository's top level, or None."""
    status, out = _git(cwd, "diff", "--name-only", "--no-renames", "--no-relative", "-z",
                        *commits, "--")
    return {path for path in out.split("\0") if path} if status == 0 else None


def changed_elsewhere(cwd, base, map_commit):
    """The files that differ between the map's commit and where the pull request left `base`, and
    that the pull request did not change; None when git does not say. A file in neither diff, such
    as one the job itself wrote, is not among them."""
    if base is None or not STAMP.fullmatch(map_commit):
        return None
    status, fork = _git(cwd, "merge-base", f"refs/remotes/origin/{base}", "HEAD")
    if status != 0 or not SHA.fullmatch(fork):
        return None
    own, since = paths_between(cwd, fork, "HEAD"), paths_between(cwd, map_commit, fork)
    return None if own is None or since is None else since - own


def named(classes, hidden: bool) -> str:
    text = ", ".join(code(c.name) for c in classes[:NAMES_SHOWN])
    if hidden:
        return text + " and others"
    rest = len(classes) - NAMES_SHOWN
    return f"{text} and {rest} more" if rest > 0 else text


def place(failure: Failure, run: LastRun, vouched: bool, elsewhere, base: str):
    """The group of one failure and what its line adds to its name; the first that holds. A file
    counts as changed elsewhere only when `elsewhere` names it: in doubt it is the pull request's."""
    if not run.map and run.refusal not in NOT_TRUSTED:
        return NOT_PLACED, "this run had no map to compare with"
    if not vouched:
        return NOT_PLACED, "this run's map is not known to be one the default branch recorded"
    if failure.link == "not-in-map":
        return NOT_PLACED, "new, or renamed"

    def mine(classes):
        return [c for c in classes if c.file is None or c.file not in (elsewhere or ())]

    was = {"FAILED": "failed", "FLAKY": "was flaky"}.get(failure.before)
    earlier = f"; it already {was} when the map was recorded" if was else ""
    for ran, classes, count in (("ran", failure.own, failure.own_count),
                                ("another test of its class ran", failure.of_class,
                                 failure.of_class_count)):
        found, hidden = mine(classes), count > len(classes)
        if found:
            return LINKED, f"{ran} {named(found, hidden)}{earlier}"
        if hidden:
            return LINKED, (f"{ran} {count} changed classes, too many to tell this pull "
                            f"request's from the others{earlier}")
    if failure.link == "declares" or "declares-changed-path" in failure.rules:
        return LINKED, f"its class declares a dependency on a changed file{earlier}"
    ran_changed = failure.link in ("coverage", "class")
    unchecked = failure.unjudged is not None or not (ran_changed or failure.link in ("shared-jvm", "none"))
    because = f": {UNJUDGED[failure.unjudged]}" if failure.unjudged in UNJUDGED else ""
    if was:
        notes = ["flaky then"] if failure.before == "FLAKY" else []
        if failure.link == "no-change-set":
            notes.append("this run checked neither where the map comes from nor whether this change "
                         "reaches it")
        elif unchecked:
            notes.append(f"whether this change reaches it could not be checked{because}")
        return BEFORE, "; ".join(notes)
    if failure.link == "no-change-set":
        return NOT_PLACED, "this run did not work out what changed"
    if unchecked and not ran_changed:
        return NOT_PLACED, f"yoriwake cannot tell whether this change reaches it{because}"
    notes = []
    for ran, classes in (("it ran", failure.own), ("another test of its class ran", failure.of_class)):
        if classes:
            files = "whose file" if len(classes) == 1 else "whose files"
            notes.append(f"{ran} {named(classes, False)}, {files} {base} changed and this pull request did not")
            break
    if unchecked:
        return NOT_PLACED, "; ".join([*notes, f"yoriwake cannot tell whether this change reaches it too{because}"])
    if failure.link == "shared-jvm" or any(r.startswith("shares-jvm-") for r in failure.rules):
        notes.append("it ran in a test JVM after something that changed was loaded or read")
    return NO_LINK, "; ".join(notes)


class TestName(NamedTuple):
    """What an id names. The invocations of one parameterized test share it."""
    classes: tuple
    test: str

    def label(self, whole: bool) -> str:
        names = list(self.classes)
        if names and not whole:
            names[0] = names[0].rsplit(".", 1)[-1]
        return ".".join(names + ([self.test] if self.test else []))


def test_name(test_id: str) -> TestName:
    classes, rest = [], []
    # An id is as long as the pull request makes it, and only its start is shown.
    plain = PLAIN_ID.fullmatch(test_id[:4000])
    if plain:
        return TestName((plain[1],), plain[2].split("[")[0].strip() or plain[2])
    for kind, value in ID_SEGMENT.findall(test_id[:4000]):
        value = urllib.parse.unquote(value)
        if kind in CLASS_KINDS:
            classes, rest = [value], []
        elif kind in NESTED_KINDS:
            classes.append(value)
        elif kind not in INVOCATION_KINDS and kind != "engine":
            rest.append(value)
    test = " > ".join(rest)
    # Vintage names a test `adds(dev.demo.SumTest)`.
    if classes and test.endswith(f"({classes[0]})"):
        test = test[:-len(classes[0]) - 2]
    return TestName(tuple(classes), test if classes or test else test_id)


class Line(NamedTuple):
    name: TestName
    container: bool
    finished: bool
    task: str
    note: str


def write_group(lines: dict, several_tasks: bool) -> list:
    """The group's list: the first ten open, the rest folded, up to the group's share of bytes."""
    spelled = {}
    for line in lines:
        spelled.setdefault(line.name.label(False), set()).add(line.name)
    out, size, shown = [], 0, 0
    for index, (line, count) in enumerate(lines.items()):
        short = line.name.label(False)
        text = "- " + code(line.name.label(True) if len(spelled[short]) > 1 else short)
        if line.container and not line.name.test:
            text += " (its set-up, or the class as a whole)"
        if count > 1:
            text += f" ({count} failures)"
        if several_tasks:
            text += f" in {code(line.task)}"
        if not line.finished:
            text += ", which did not finish"
        if line.note.startswith("ran "):
            text += ("" if line.finished else ",") + f" {line.note}"
        elif line.note:
            text += f": {line.note}"
        size += len(text.encode("utf-8")) + 1
        if size > GROUP_BYTES:
            break
        if index == SHOWN:
            out += ["", "", ""]
        out.append(text)
        shown += count
    folded = len(out) - SHOWN - 3
    if folded > 0:
        out[SHOWN + 1] = f"<details><summary>{plural(folded, 'more line')}</summary>"
        out += ["", "</details>"]
    hidden = sum(lines.values()) - shown
    if hidden:
        out += ["", f"{plural(hidden, 'more failure')} not shown: this summary has a size limit."]
    return out


def why_incomplete(runs, several_tasks: bool) -> list:
    out = []
    for run in runs:
        reasons = {}
        for item in run.incomplete:
            kind = text_of(item.get("kind"))
            classes = reasons.setdefault(INCOMPLETE.get(kind, "for a reason this action does not know"), [])
            if kind == "reported-class-missing" and text_of(item.get("detail")):
                classes.append(item["detail"])
        told = []
        for reason, classes in reasons.items():
            names = ", ".join(code(name) for name in classes[:FILES_SHOWN])
            rest = len(classes) - FILES_SHOWN
            told.append(reason + (f" ({names}{f' and {rest} more' if rest > 0 else ''})" if names else ""))
        out += [(f"In {code(run.task)}, this" if several_tasks else "This")
                + f" list may be incomplete: {'; '.join(told) or 'no reason is given'}.", ""]
    return out


def failures_section(runs, *, elsewhere, base: str, default_branch: str, recorded, passed: bool) -> list:
    """The failing tests of a pull request, sorted by what the map knows of them.

    `runs` are `(last run, whether its map is one a run of the default branch recorded)`;
    `elsewhere` answers a run's files that only the base branch changed. Nothing where nothing failed."""
    groups = {group: {} for group in GROUPS}
    retried, containers, unsure, also_changed = 0, 0, False, set()
    several = len({run.task for run, _ in runs}) > 1
    for run, vouched in runs:
        listed = [failure for failure in run.failures if not failure.passed_on_retry]
        retried += len(run.failures) - len(listed)
        if not listed:
            continue
        files, unlinked = elsewhere(run), False
        for failure in listed:
            containers += failure.container
            group, note = place(failure, run, vouched, files, base)
            unsure = unsure or (group == LINKED and files is None)
            unlinked = unlinked or (vouched and group != LINKED)
            line = Line(test_name(failure.id), failure.container, failure.finished, run.task, note)
            groups[group][line] = groups[group].get(line, 0) + 1
        if unlinked:
            also_changed.update(path for path in run.also_changed if path not in (files or ()))
    totals = {group: sum(lines.values()) for group, lines in groups.items()}
    total = sum(totals.values())
    # With a build that passed, only what tells this run from any other of its task counts.
    in_doubt = [run for run, _ in runs if not run.complete and (total or not passed or any(
        item.get("kind") not in ALWAYS_INCOMPLETE for item in run.incomplete))]
    if not total and not retried and not in_doubt:
        return []
    if total:
        what = plural(total, "failure") if containers else f"{plural(total, 'test')} failed"
        out = [f"#### {'At least ' if in_doubt else ''}{what}", ""]
    else:
        out = ["#### No failing test is listed", ""] if in_doubt else []
    out += why_incomplete(in_doubt, several)

    def group(kind, title, before=(), after=()):
        if groups[kind]:
            out.extend([title, "", *before, *write_group(groups[kind], several), "", *after])

    group(LINKED, f"**Linked to this pull request ({totals[LINKED]})**", before=[
        f"Changes only {base} made may be among these: git did not tell them apart.", ""] if unsure else [])
    files = sorted(also_changed)
    rest = len(files) - FILES_SHOWN
    also = [f"Also changed, and yoriwake cannot link {'it' if len(files) == 1 else 'them'} to tests: "
            f"{', '.join(code(path) for path in files[:FILES_SHOWN])}"
            + (f" and {rest} more." if rest > 0 else "."), ""] if files else []
    group(BEFORE, f"**Failing before ({totals[BEFORE]})**, in the map {default_branch} saved"
                  + (f" at {code(recorded[:7])}" if recorded else ""), before=also)
    group(NO_LINK, f"**No link found ({totals[NO_LINK]})**", before=() if groups[BEFORE] else also, after=[
        "This can be a flaky test, or a link yoriwake cannot see: this pull request can still be "
        f"the cause. Measured on yoriwake {MEASURED_ON} over open source projects, "
        f"{UNLINKED_CAUSED} of {CAUSED:,} failures that an edit of one class caused had no link. That is not the chance that a failure listed here is unrelated.",
        ""])
    group(NOT_PLACED, f"**Not placed ({totals[NOT_PLACED]})**",
          before=() if groups[BEFORE] or groups[NO_LINK] else also)
    if retried:
        out += [f"{plural(retried, 'more test' if total else 'test')} failed, then passed on a retry.", ""]
    return out


# --- the summary's text --------------------------------------------------------------------------


def summarise(map_dir, since, commit, kind, flags, warnings, stage_dir, failing=(), age=""):
    """The job summary's markdown, and the observation reports staged for upload. `failing` is the
    section on the failing tests, `age` the line on how old the restored map is."""
    map_dir, stage_dir = Path(map_dir), Path(stage_dir)
    lines = ["### yoriwake", "", *failing]
    asked = f"**{kind}**" if kind else "**record** (no flags were chosen)"
    lines.append(f"Commit `{cell(commit)}`. Run kind the action asked for: {asked}"
                 + (f", with `{cell(flags)}`." if flags else "."))
    lines.append("")
    if age:
        lines += [age, ""]
    staged, observations, unreadable = [], [], []
    task_dirs = sorted(p for p in map_dir.iterdir() if p.is_dir()) if map_dir.is_dir() else []
    if not task_dirs:
        lines.append(f"No map directory under `{cell(map_dir.as_posix())}`: no test task applied the plugin, "
                     "or none ran.")
    else:
        lines += ["| Task | Map version | Run | Forced or declined | Tests run | Tests skipped |",
                  "|---|---|---|---|---|---|"]
    for task_dir in task_dirs:
        label = task_label(task_dir.name)
        version = ""
        try:
            version = (task_dir / "schema-version").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            pass
        if version and not version.isdigit():
            unreadable.append(f"`{cell(label)}`: schema-version could not be read")
            version = "?"
        parts = [p for p in sorted(task_dir.glob("decisions.tsv.*.part")) if fresh(p, since)]
        if not parts and fresh(task_dir / "decisions.tsv", since):
            parts = [task_dir / "decisions.tsv"]
        observation = task_dir / "observation.json"
        row = [f"`{cell(label)}`", cell(version)]
        if parts:
            try:
                record = read_decisions(parts)
            except (OSError, UnicodeDecodeError):
                record = None
            if record is None:
                unreadable.append(f"`{cell(label)}`: the decision record could not be read")
                row += ["could not be read", "", "", ""]
            else:
                run, why = describe_run(record.notes)
                row += [cell(run), cell(why), str(len(record.run)), str(len(record.skipped))]
        else:
            row += ["did not run", "", "", ""]
        lines.append("| " + " | ".join(row) + " |")
        if fresh(observation, since):
            try:
                data = json.loads(observation.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("not an object")
                observations.append(f"- `{cell(label)}`: {describe_observation(data)}.")
                target = stage_dir / cell(label).replace(" ", "_") / "observation.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(observation, target)
                staged.append(target)
            except (OSError, UnicodeDecodeError, ValueError, TypeError) as error:
                unreadable.append(f"`{cell(label)}`: observation.json could not be read "
                                  f"({cell(error)})")
    if observations:
        lines += ["", "Observed:", ""] + observations
    if unreadable:
        lines += ["", "Unreadable:", ""] + [f"- {item}" for item in unreadable]
    if warnings:
        lines += ["", "Warnings:", ""] + [f"- {cell(w)}" for w in warnings]
    return "\n".join(lines) + "\n", staged


# --- the steps -----------------------------------------------------------------------------------


def state_dir() -> Path | None:
    path = os.environ.get("YORIWAKE_STATE")
    return Path(path) if path else None


def warn(message: str):
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning title=yoriwake::{escaped}", flush=True)
    state = state_dir()
    if state is not None:
        try:
            with open(state / "warnings", "a", encoding="utf-8") as handle:
                handle.write(message.replace("\n", " ") + "\n")
        except OSError:
            pass


def set_outputs(**values):
    text = "".join(f"{name.replace('_', '-')}={value}\n" for name, value in values.items())
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


def event(quiet=False):
    """The event's name and payload. A dispatched test of the action may supply both instead.

    Only on a dispatched run: elsewhere an earlier step can set the variables through
    GITHUB_ENV, and a pull request's code posing as a push would save the map.

    `quiet` where an earlier step has warned of an unreadable one already.
    """
    name = os.environ.get("GITHUB_EVENT_NAME", "")
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if name == "workflow_dispatch":
        name = os.environ.get("YORIWAKE_EVENT_NAME") or name
        path = os.environ.get("YORIWAKE_EVENT_PATH") or path
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as error:
        if not quiet:
            warn(f"the event payload could not be read ({error})")
        payload = None
    return name, payload


def established(name: str) -> bool:
    return os.environ.get(name, "") == "true"


def read_queued_labels(payload) -> set:
    """The labels the queued pull request has now, or LabelsUnread."""
    number = queued_pull_request(payload)
    if number is None:
        raise LabelsUnread("the event names no pull request")
    github = GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                    os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("YORIWAKE_TOKEN", ""))
    try:
        return {label["name"] for label in github.json(f"pulls/{number}")["labels"]}
    except urllib.error.HTTPError as error:
        if rate_limited(error):
            why = f"GitHub's API rate limit, HTTP {error.code}"
        elif error.code in (401, 403, 404):
            # A private repository answers a token without the permission with either.
            why = f"HTTP {error.code}; give the job `permissions: pull-requests: read`"
        else:
            why = f"HTTP {error.code}"
        raise LabelsUnread(why) from error
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError,
            TypeError) as error:
        raise LabelsUnread(str(error)) from error


def isolated_nightly() -> bool:
    return os.environ.get("YORIWAKE_ISOLATED_CAPTURE", "") == "nightly"


def digests_note() -> Path | None:
    state = state_dir()
    return state / "digests-before.tsv" if state is not None else None


def map_directory() -> Path:
    return Path(os.environ.get("YORIWAKE_MAP_DIR", ".gradle/yoriwake"))


def run_flags():
    name, payload = event()
    isolated = os.environ.get("YORIWAKE_ISOLATED_CAPTURE", "")
    if isolated not in ("", "true", "false", "nightly"):
        warn(f"the `isolated-capture` input is '{isolated}'; it takes true, false or nightly, and "
             "counts as false")
    try:
        job_total = int(os.environ.get("YORIWAKE_JOB_TOTAL") or "1")
    except ValueError:
        job_total = 1
    decision = choose_flags(
        name, payload,
        observe=established("YORIWAKE_OBSERVE"),
        isolated_capture=established("YORIWAKE_ISOLATED_CAPTURE"),
        isolated_capture_forks=os.environ.get("YORIWAKE_ISOLATED_CAPTURE_FORKS", "").strip(),
        default_branch=os.environ.get("YORIWAKE_DEFAULT_BRANCH", "").strip(),
        map_restored=established("YORIWAKE_MAP_RESTORED"),
        history_ready=True if established("YORIWAKE_HISTORY_READY") else None,
        job_total=job_total,
        key=os.environ.get("YORIWAKE_KEY", "").strip(),
        tasks=os.environ.get("YORIWAKE_TASKS", ""),
        gradle_args=os.environ.get("YORIWAKE_GRADLE_ARGS", ""),
        maven_args=os.environ.get("YORIWAKE_MAVEN_ARGS", ""),
        tool="maven" if os.environ.get("YORIWAKE_TOOL") == "maven" else "gradle",
        trusted_list=os.environ.get("YORIWAKE_TRUSTED_LIST", ""),
        trusted_listed=listed_any(os.environ.get("YORIWAKE_TRUSTED_LIST", "")),
        trusted_ok=os.environ.get("YORIWAKE_TRUSTED_OUTCOME") == "success",
        queued_labels=read_queued_labels,
        isolated_nightly=isolated_nightly(),
        run_branch=os.environ.get("GITHUB_REF_NAME", ""),
    )
    for message in decision.warnings:
        warn(message)
    print(f"yoriwake: {decision.kind} {' '.join(decision.flags)}".rstrip())
    set_outputs(kind=decision.kind, flags=" ".join(decision.flags),
                save="true" if decision.save else "false")
    if decision.nightly:
        set_outputs(nightly="true")
        try:
            write_list(digests_note(), collect_digests(map_directory()))
        except (OSError, AttributeError) as error:
            print(f"yoriwake: the restored maps' digests could not be noted ({error})")


def run_keep():
    """Exits 1 when the maps of a nightly run must not be saved, and says why.

    The plugin removes a map's digest before it writes the map and puts it back last, so a digest
    that is gone is a write that stopped halfway.
    """
    def refuse(why):
        warn(f"{why}, so this run saves no map and pull requests keep the last one saved")
        return 1

    flags = os.environ.get("YORIWAKE_FLAGS", "").split()
    if not any(flag[2:] == "yoriwake.isolatedCapture" for flag in flags):
        return refuse("the build did not record in isolation")
    map_dir = map_directory()
    note = digests_note()
    try:
        before = {line.split("\t")[0] for line in parse_trusted_list(note.read_text(encoding="utf-8"))}
    except (OSError, UnicodeDecodeError, AttributeError):
        return refuse("which maps were whole before the build is not known")
    after = {line.split("\t")[0] for line in collect_digests(map_dir)}
    lost = sorted(before - after)
    if lost:
        return refuse(f"the map of {', '.join(task_label(task) for task in lost)} was not written whole")
    started = os.environ.get("YORIWAKE_STARTED", "")
    since = float(started) if started.isdigit() else None
    # A run whose records were thrown away, as after a test JVM that crashed, can still rewrite the
    # older map's digest. Only a whole recording names its own commit.
    stamps, commit = capture_stamps(map_dir), os.environ.get("GITHUB_SHA", "")
    if not any(fresh(map_dir / task / "map-digest", since) and stamps.get(task) == commit for task in after):
        return refuse("no test task recorded a whole map of this commit")
    return 0


def note_map_age(base, payload):
    """Leaves the line on the restored maps' age for the summary. Decides nothing."""
    default = os.environ.get("YORIWAKE_DEFAULT_BRANCH", "").strip()
    repository_branch = repository_default(payload)
    if scheduled_elsewhere(default, repository_branch):
        return
    state = state_dir()
    line, late = map_age(os.getcwd(), base, capture_stamps(map_directory()).values(), time.time(),
                         scheduled=base == (default or repository_branch))
    if line and state is not None:
        (state / "map-age").write_text(line + "\n", encoding="utf-8")
    if late:
        warn(late)


def run_deepen():
    name, payload = event()
    if name not in SELECTING_EVENTS:
        return
    ready = False
    try:
        base = selection_base(name, payload)
        history = deepen(base, map_directory(),
                         os.getcwd())
        for note in history.notes:
            print(f"yoriwake: {note}")
        for repeat in history.repeats:
            warn(repeat)
        ready = history.ready
    finally:
        set_outputs(history_ready="true" if ready else "false")
    if ready and isolated_nightly():
        try:
            note_map_age(base, payload)
        except Exception as error:  # a failed step would take the run's selection with it
            print(f"yoriwake: the age of the restored map is not known ({type(error).__name__})")


def rate_limited(error: urllib.error.HTTPError) -> bool:
    """Whether GitHub refused for its rate limit, which it answers with 429 or with the 403 a
    missing permission also gets."""
    if error.code == 429:
        return True
    if error.code != 403:
        return False
    if (error.headers or {}).get("x-ratelimit-remaining") == "0":
        return True
    try:
        body = error.read(4096).decode("utf-8", "replace")
    except (OSError, ValueError):
        return False
    return "rate limit" in body.lower()


def run_trusted():
    """Writes the empty list before anything else, so every failure leaves a list naming no map,
    and a run with such a list records."""
    target = Path(os.environ["YORIWAKE_TRUSTED_LIST"])
    write_list(target, [])
    name, payload = event()
    if name not in SELECTING_EVENTS:
        return
    key = os.environ.get("YORIWAKE_MATCHED_KEY", "")
    if not key:
        return
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        branch = os.environ.get("YORIWAKE_DEFAULT_BRANCH", "").strip()
        if not branch and isinstance(payload, dict):
            branch = (payload.get("repository") or {}).get("default_branch") or ""
        events, run_id = TRUSTED_EVENTS, nightly_run(key)
    else:
        # A dispatched test of the action plays the default branch with the branch it was
        # dispatched from, and trusts only what its own run uploaded.
        branch = os.environ.get("GITHUB_REF_NAME", "")
        events, run_id = ("workflow_dispatch",), os.environ.get("GITHUB_RUN_ID", "")
    repo_id = os.environ.get("GITHUB_REPOSITORY_ID", "")
    records = "this run records every test"
    if not is_branch_name(branch) or not repo_id:
        warn(f"the default branch or the repository id is unknown, so {records}")
        return
    github = GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                    os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("YORIWAKE_TOKEN", ""))
    wanted = artifact_name(key)
    commit = key_commit(key)
    if commit is None:
        warn(f"the restored cache entry's key names no commit, so {records}")
        return
    try:
        artifact, notes = find_trusted(github, name=wanted, branch=branch, repo_id=repo_id,
                                       events=events, head_sha=commit, run_id=run_id)
        for note in notes:
            print(f"yoriwake: {note}")
        if artifact is None:
            warn(f"no run of {branch} uploaded the digests of the restored cache entry "
                 f"({wanted}), so {records}")
            return
        lines = trusted_lines(github, artifact)
    except urllib.error.HTTPError as error:
        if rate_limited(error):
            warn(f"GitHub's API rate limit refused the lookup of the default branch's digests "
                 f"(HTTP {error.code}), so {records}")
        elif error.code in (401, 403):
            warn(f"the token cannot read this repository's artifacts (HTTP {error.code}); give the "
                 f"job `permissions: actions: read`. Until then {records}")
        else:
            warn(f"looking up the default branch's digests failed (HTTP {error.code}), so "
                 f"{records}")
        return
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError,
            TypeError, zipfile.BadZipFile) as error:
        warn(f"looking up the default branch's digests failed ({error}), so {records}")
        return
    write_list(target, lines)
    print(f"yoriwake: trusted-map list from artifact {artifact.get('id')}: {len(lines)} maps")


def run_digests():
    key = os.environ.get("YORIWAKE_CACHE_KEY", "")
    lines = collect_digests(map_directory())
    stage = (state_dir() or Path(".")) / "digests"
    stage.mkdir(parents=True, exist_ok=True)
    write_list(stage / LIST_MEMBER, lines)
    set_outputs(artifact_name=artifact_name(key), path=str(stage), count=str(len(lines)))


# Each task's undecoded records and selection record: never part of a saved entry. The save's
# excluding paths match nothing (see action.yml), so only moving them out keeps them out.
UNSAVED = ("raw", "selection.tsv")


def stash_dir() -> Path | None:
    state = state_dir()
    return state / "unsaved" if state is not None else None


def run_stash():
    map_dir = map_directory()
    stash = stash_dir()
    if stash is None or not map_dir.is_dir():
        return
    moved = 0
    for task_dir in sorted(path for path in map_dir.iterdir() if path.is_dir()):
        for name in UNSAVED:
            source = task_dir / name
            if source.exists():
                (stash / task_dir.name).mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(stash / task_dir.name / name))
                moved += 1
    print(f"moved {moved} raw/ directories and selection.tsv files aside for the save")


def run_unstash():
    map_dir = map_directory()
    stash = stash_dir()
    if stash is None or not stash.is_dir():
        return
    for task_stash in sorted(stash.iterdir()):
        target = map_dir / task_stash.name
        target.mkdir(parents=True, exist_ok=True)
        for source in sorted(task_stash.iterdir()):
            shutil.move(str(source), str(target / source.name))
    shutil.rmtree(stash)


def failing_tests(map_dir: Path, since) -> list:
    """The summary's section on the failing tests of a pull request, from the `last-run.json` each
    task left; empty with a plugin release that writes none."""
    name, payload = event(quiet=True)
    if name != "pull_request" or not map_dir.is_dir():
        return []
    trusted_list = Path(os.environ.get("YORIWAKE_TRUSTED_LIST", ""))
    try:
        trusted = set(parse_trusted_list(trusted_list.read_text(encoding="utf-8"))
                      if trusted_list.is_file() else ())
    except (OSError, UnicodeDecodeError):
        trusted = set()
    # The digest in the file is the restored map's own word. The plugin holds the map against the
    # list only when it was passed one, and before it works out what changed. A requested full run
    # works nothing out, so what is said of it says that too.
    flags = [flag[2:].partition("=")[0] for flag in os.environ.get("YORIWAKE_FLAGS", "").split()]

    def vouched(run, task_dir):
        digest = DIGEST_LINE.fullmatch(run.map_digest)
        return ("yoriwake.trustedMaps" in flags
                and run.refusal not in NOT_TRUSTED
                and (run.change_set or "yoriwake.fullRun" in flags)
                and digest is not None and f"{task_dir}\t{digest.group(1)}" in trusted)

    runs, unreadable = [], []
    for path in sorted(map_dir.glob("*/raw/last-run.json")):
        task_dir = path.parent.parent.name
        if not fresh(path, since):
            continue
        try:
            run = read_last_run(path)
        except (OSError, ValueError, RecursionError, MemoryError) as error:
            why = error if type(error) is ValueError else type(error).__name__
            unreadable += [f"The failing tests of {code(task_label(task_dir))} could not be read: {why}.", ""]
            continue
        runs.append((run, vouched(run, task_dir)))
    branch = os.environ.get("YORIWAKE_DEFAULT_BRANCH", "").strip()
    if not branch and isinstance(payload, dict):
        branch = (payload.get("repository") or {}).get("default_branch") or ""
    base = pull_request_base(payload)
    known = {}

    def elsewhere(run):
        if run.map_commit not in known:
            known[run.map_commit] = changed_elsewhere(os.getcwd(), base, run.map_commit)
        return known[run.map_commit]

    section = failures_section(
        runs, elsewhere=elsewhere, base=code(base) if base else "the base branch",
        default_branch=code(branch) if is_branch_name(branch) else "the default branch",
        recorded=key_commit(os.environ.get("YORIWAKE_MATCHED_KEY", "")),
        passed=os.environ.get("YORIWAKE_BUILD_OUTCOME") == "success") + unreadable
    if len("\n".join(section).encode("utf-8")) > SECTION_BYTES:
        return ["The failing tests are not listed: they take more than a summary can hold.", ""]
    return section


def run_summary():
    started = os.environ.get("YORIWAKE_STARTED", "")
    since = float(started) if started.replace(".", "", 1).isdigit() else None
    warnings = []
    state = state_dir()
    if state is not None and (state / "warnings").is_file():
        warnings = [line for line in (state / "warnings").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
    code, commit = _git(os.getcwd(), "rev-parse", "HEAD")
    if code != 0:
        commit = os.environ.get("GITHUB_SHA", "unknown")
    age = ""
    if state is not None:
        try:
            age = (state / "map-age").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            pass
    stage = (state or Path(".")) / "observation"
    map_dir = map_directory()
    try:
        failing = failing_tests(map_dir, since)
    except Exception as error:  # whatever a file holds, the rest of the summary is written
        failing = [f"The failing tests could not be sorted ({type(error).__name__}).", ""]
    text, staged = summarise(
        map_dir, since, commit, os.environ.get("YORIWAKE_KIND", ""),
        os.environ.get("YORIWAKE_FLAGS", ""), warnings, stage, failing, age)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    set_outputs(observations="true" if staged else "false", observation_dir=str(stage))
    if state is not None:
        # A copy, since no later step can read what this one gave GitHub.
        try:
            handle, copy = tempfile.mkstemp(dir=state)
            with os.fdopen(handle, "w", encoding="utf-8") as opened:
                opened.write(text)
            os.replace(copy, state / "summary.md")
        except OSError as error:
            print(f"yoriwake: no copy of the summary was kept ({type(error).__name__})")


COMMANDS = {"flags": run_flags, "deepen": run_deepen, "trusted": run_trusted,
            "summary": run_summary, "digests": run_digests, "stash": run_stash,
            "unstash": run_unstash, "keep": run_keep}


def main(argv):
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print(f"usage: {Path(argv[0]).name} {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    # A Windows runner's code page cannot print every branch name, and a failed print would stop
    # the step before its outputs.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return COMMANDS[argv[1]]() or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
