"""Tests for the repeat of a run without a runner: run `python3 .github/test_repeat.py`."""

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import repeat  # noqa: E402

NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"


def run(conclusion="failure", attempt=1):
    return {"status": "completed", "conclusion": conclusion, "run_attempt": attempt,
            "event": "workflow_dispatch", "head_sha": "abc", "head_branch": "fix", "owner": "o"}


def job(number, name, conclusion, runner=7, steps=(("Run tests", "success"),)):
    return {"id": number, "name": name, "conclusion": conclusion, "runner_id": runner,
            "html_url": f"https://github.com/o/r/actions/runs/1/job/{number}",
            "steps": [{"name": step, "conclusion": end} for step, end in steps]}


GREEN = job(1, "helper tests (ubuntu-24.04)", "success")
SKIPPED = job(2, "lookup without actions read", "skipped", runner=None, steps=())
NO_MACHINE = job(3, "helper tests (macos-latest)", "cancelled", runner=0, steps=())
RED = job(4, "events (windows-latest)", "failure",
          steps=(("Set up job", "success"), ("Check the map", "failure"), ("Upload", "skipped")))
SEEN = {3: [NOT_ACQUIRED, "Due to capacity constraints, jobs may experience longer queue times."]}


class Decide(unittest.TestCase):
    def test_a_job_without_a_runner_is_repeated(self):
        self.assertEqual(repeat.decide(run(), [GREEN, SKIPPED, NO_MACHINE], SEEN), (True, []))

    def test_a_run_a_person_cancelled_is_not(self):
        self.assertEqual(repeat.decide(run("cancelled"), [GREEN, NO_MACHINE], SEEN), (False, []))

    def test_a_red_test_alone_is_not(self):
        self.assertEqual(repeat.decide(run(), [GREEN, RED], {}), (False, []))

    def test_a_red_test_beside_it_is_named(self):
        self.assertEqual(repeat.decide(run(), [GREEN, NO_MACHINE, RED], SEEN), (True, [RED]))
        self.assertEqual(repeat.describe(RED),
                         "events (windows-latest) ended as failure in the step 'Check the map' and "
                         "is repeated too: https://github.com/o/r/actions/runs/1/job/4")

    def test_another_job_that_ended_without_a_step_is_named_and_a_neutral_one_is_not(self):
        cancelled = job(5, "plugin", "cancelled", steps=())
        neutral = job(6, "scan", "neutral")
        self.assertEqual(repeat.decide(run(), [NO_MACHINE, cancelled, neutral], SEEN),
                         (True, [cancelled]))
        self.assertIn("plugin ended as cancelled without a failed step", repeat.describe(cancelled))

    def test_a_cancelled_job_that_had_steps_or_no_such_annotation_is_not(self):
        for started in ({"runner_id": 7}, {"steps": GREEN["steps"]}):
            self.assertEqual(repeat.decide(run(), [{**NO_MACHINE, **started}], SEEN), (False, []))
        self.assertEqual(repeat.decide(run(), [NO_MACHINE], {3: ["Canceled"]}), (False, []))

    def test_the_sixth_attempt_is_the_last(self):
        self.assertTrue(repeat.decide(run(attempt=5), [NO_MACHINE], SEEN)[0])
        self.assertEqual(repeat.decide(run(attempt=6), [NO_MACHINE], SEEN), (False, []))


class Main(unittest.TestCase):
    def play(self, now, jobs, heads=()):
        """What main prints and the paths it asks for, the run being `now` as `gh` answers."""
        calls = []

        def gh(*args):
            path = next(a for a in args if a.startswith("repos/"))
            calls.append(path)
            if "/annotations" in path:
                return SEEN[3]
            if path.endswith("/pulls"):
                self.assertIn("head=o:fix", args)
                return list(heads)
            return jobs if "/jobs" in path else [now]

        out = io.StringIO()
        with mock.patch.object(repeat, "gh", gh), contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}):
            repeat.main("9", "1")
        return out.getvalue(), calls

    def test_the_other_failure_is_written_down_before_the_repeat(self):
        out, calls = self.play(run(), [NO_MACHINE, {**RED, "name": "a\r\n::error::b%0A"}])
        self.assertIn("::warning title=repeat::a%0D%0A::error::b%250A ended as failure", out)
        self.assertEqual(calls[-1], "repos/o/r/actions/runs/9/rerun-failed-jobs")

    def test_a_pull_request_is_repeated_only_at_its_open_head(self):
        now = {**run(), "event": "pull_request"}
        for heads, repeated in ((["abc"], True), (["def"], False), ([], False)):
            out, calls = self.play(now, [NO_MACHINE, RED], heads)
            self.assertEqual(any("rerun" in call for call in calls), repeated, heads)
            self.assertEqual("::warning" in out, repeated, heads)

    def test_an_attempt_someone_already_repeated_is_left_alone(self):
        for now in (run(attempt=2), {**run(), "status": "queued"}):
            _, calls = self.play(now, [NO_MACHINE])
            self.assertEqual(calls, ["repos/o/r/actions/runs/9"])


if __name__ == "__main__":
    unittest.main()
