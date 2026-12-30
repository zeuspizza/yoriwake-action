"""Re-runs the failed jobs of a finished run when one of them never got a runner.

    python3 .github/repeat.py <run id> <attempt>

GitHub ends a job no runner took as `cancelled`, without a step, and the run as `failure`. Nothing
of it was tested, so it is started again, up to the sixth attempt. "Re-run failed jobs" repeats
every failed job, so each one that failed for another cause is first named in a warning, with its
failed step and the link to that attempt.

Needs `gh` and a GH_TOKEN with `actions: write` and `checks: read`, and GITHUB_REPOSITORY.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

MAX_ATTEMPTS = 6
NO_RUNNER = "not acquired by Runner"
PASSED = ("success", "skipped", "neutral")


def never_started(job: dict) -> bool:
    return job["conclusion"] == "cancelled" and not job.get("runner_id") and not job.get("steps")


def decide(run: dict, jobs: list, annotations: dict) -> tuple:
    """Whether to repeat, and the jobs that failed for another cause than a missing runner.

    `annotations` holds the messages of each job that never started, by the job's id. A run a
    person cancelled has jobs without a runner too, but its own conclusion is `cancelled`.
    """
    if run["conclusion"] != "failure" or run["run_attempt"] >= MAX_ATTEMPTS:
        return False, []
    without_runner = [job["id"] for job in jobs if never_started(job)
                      and any(NO_RUNNER in message for message in annotations.get(job["id"], ()))]
    if not without_runner:
        return False, []
    return True, [job for job in jobs
                  if job["conclusion"] not in PASSED and job["id"] not in without_runner]


def describe(job: dict) -> str:
    step = next((s["name"] for s in job.get("steps") or [] if s["conclusion"] not in PASSED), None)
    where = f"in the step '{step}'" if step else "without a failed step"
    return f"{job['name']} ended as {job['conclusion']} {where} and is repeated too: {job['html_url']}"


def warn(message: str) -> None:
    # A job's name comes from the run's own workflow file, so it must not start a new command.
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning title=repeat::{escaped}", flush=True)


def gh(*args) -> list:
    """The JSON values `gh api` printed, one per line."""
    result = subprocess.run(["gh", "api", *args], check=True, stdout=subprocess.PIPE,
                            encoding="utf-8")
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def outdated(repository: str, run: dict) -> bool:
    """Whether the run is of a pull request that has moved on, was merged or was closed.

    A repeat would join the concurrency group of a newer push's run and cancel it.
    """
    if run["event"] != "pull_request":
        return False
    heads = gh("--method", "GET", f"{repository}/pulls", "-f", "state=open",
               "-f", f"head={run['owner']}:{run['head_branch']}", "--jq", ".[].head.sha | tojson")
    return run["head_sha"] not in heads


def main(run_id: str, attempt: str) -> None:
    repository = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    run_path = f"{repository}/actions/runs/{run_id}"
    [run] = gh(run_path, "--jq", "{status, conclusion, run_attempt, event, "
               "head_sha, head_branch, owner: .head_repository.owner.login}")
    if run["status"] != "completed" or run["run_attempt"] != int(attempt):
        print(f"attempt {attempt} was already repeated")
        return
    jobs = gh("--paginate", f"{run_path}/attempts/{attempt}/jobs?per_page=100", "--jq", ".jobs[]")
    annotations = {
        job["id"]: gh("--paginate", f"{repository}/check-runs/{job['id']}/annotations?per_page=100",
                      "--jq", ".[].message | tojson")
        for job in jobs if never_started(job)}
    repeat, others = decide(run, jobs, annotations)
    if not repeat:
        print(f"attempt {attempt} is not repeated: it is the last one, or no job lacked a runner")
        return
    if outdated(repository, run):
        print(f"attempt {attempt} is not repeated: its pull request moved on or is closed")
        return
    for job in others:
        warn(describe(job))
    gh("--method", "POST", f"{run_path}/rerun-failed-jobs", "--silent")
    print(f"attempt {attempt} had a job without a runner: its failed jobs are repeated")


if __name__ == "__main__":
    main(*sys.argv[1:])
