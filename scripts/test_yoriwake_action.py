"""Tests for the helper the action runs: run `python3 scripts/test_yoriwake_action.py`.

The decision-record and observation fixtures under `fixtures/` were written by real runs of the
plugin on its demo sample, so a change in what the plugin writes shows up here as a failing read.
"""

import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yoriwake_action as ya  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# What a child process needs of this one's environment; without SYSTEMROOT, Windows opens no socket.
BASE_ENV = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}

# By its path: Windows looks for a bare `bash` in System32 first, where WSL's is.
BASH = shutil.which("bash")

# A run that does not select says so, so a `yoriwake.select` in the build's gradle.properties
# or environment cannot make it select.
OFF = ["-Pyoriwake.select=false", "-Pyoriwake.observe=false"]

LIST = "/tmp/state/trusted.tsv"
TRUSTED = f"-Pyoriwake.trustedMaps={LIST}"


def choose(event, payload=None, **overrides):
    facts = dict(
        observe=False,
        isolated_capture=False,
        isolated_capture_forks="",
        isolated_nightly=False,
        run_branch="main",
        default_branch="",
        map_restored=True,
        history_ready=True,
        job_total=1,
        key="",
        tasks="test",
        gradle_args="",
        trusted_list=LIST,
        trusted_listed=True,
        trusted_ok=True,
    )
    facts.update(overrides)
    return ya.choose_flags(event, payload, **facts)


def pull_request(base="main", labels=()):
    return {
        "pull_request": {
            "base": {"ref": base},
            "labels": [{"name": name} for name in labels],
        }
    }


def merge_group(target="main", number="12"):
    return {
        "action": "checks_requested",
        "merge_group": {
            "base_ref": f"refs/heads/{target}",
            "base_sha": "b" * 40,
            "head_ref": f"refs/heads/gh-readonly-queue/{target}/pr-{number}-{'b' * 40}",
            "head_sha": "c" * 40,
        },
        "repository": {"default_branch": "main"},
    }


def push(ref="refs/heads/main", default="main"):
    return {"ref": ref, "repository": {"default_branch": default}}


class ChooseFlags(unittest.TestCase):
    def test_a_push_to_the_default_branch_records_and_saves(self):
        decision = choose("push", push())
        self.assertEqual((decision.kind, decision.flags, decision.save), ("record", OFF, True))
        self.assertEqual(decision.warnings, [])

    def test_a_recording_run_asks_for_isolated_capture_when_the_input_is_set(self):
        decision = choose("push", push(), isolated_capture=True)
        self.assertEqual(decision.flags, [*OFF, "-Pyoriwake.isolatedCapture"])
        self.assertTrue(decision.save)

    def test_a_schedule_records_and_saves(self):
        decision = choose("schedule", {"schedule": "0 3 * * *"}, isolated_capture=True)
        self.assertEqual((decision.kind, decision.flags, decision.save),
                         ("record", [*OFF, "-Pyoriwake.isolatedCapture"], True))

    def test_a_saving_run_passes_the_forks_beside_isolated_capture(self):
        for value, passed in (("4", "4"), ("04", "4"), ("2147483647", "2147483647"),
                              ("cores", "cores"), ("CORES", "cores")):
            for event, payload in (("push", push()), ("schedule", {})):
                decision = choose(event, payload, isolated_capture=True,
                                  isolated_capture_forks=value)
                self.assertEqual(decision.flags,
                                 [*OFF, "-Pyoriwake.isolatedCapture",
                                  f"-Pyoriwake.isolatedCaptureForks={passed}"], (event, value))
                self.assertEqual((decision.save, decision.warnings), (True, []), (event, value))

    def test_forks_that_are_no_plain_count_are_left_out_with_a_warning(self):
        for value in ("0", "00", "-1", "+4", "two", "4 cores", "4.0", "2147483648", "9" * 5000,
                      "\u0664", "4\n4"):
            for event, payload in (("push", push()), ("schedule", {})):
                decision = choose(event, payload, isolated_capture=True,
                                  isolated_capture_forks=value)
                self.assertEqual((decision.kind, decision.flags, decision.save),
                                 ("record", [*OFF, "-Pyoriwake.isolatedCapture"], True), value)
                self.assertEqual(len(decision.warnings), 1, value)
                self.assertIn(f"`isolated-capture-forks` input is '{value}'", decision.warnings[0])

    def test_the_forks_do_nothing_without_isolated_capture(self):
        for value in ("4", "two"):
            decision = choose("push", push(), isolated_capture_forks=value)
            self.assertEqual((decision.flags, decision.save, decision.warnings), (OFF, True, []))

    def test_the_forks_reach_no_run_that_saves_nothing(self):
        for event, payload, overrides in (
            ("pull_request", pull_request(), {}),
            ("pull_request", pull_request(), {"observe": True}),
            ("pull_request", pull_request(), {"map_restored": False}),
            ("pull_request", pull_request(), {"history_ready": None}),
            ("pull_request", pull_request(), {"trusted_ok": False}),
            ("merge_group", merge_group(), {"queued_labels": lambda payload: set()}),
            ("push", push(ref="refs/heads/feature/x"), {}),
            ("push", push(), {"job_total": 2}),
            ("workflow_dispatch", push(), {}),
        ):
            for value in ("4", "two"):
                without = choose(event, payload, isolated_capture=True, **overrides)
                self.assertFalse(without.save)
                self.assertEqual(choose(event, payload, isolated_capture=True,
                                        isolated_capture_forks=value, **overrides),
                                 without, (event, overrides, value))

    def test_the_default_branch_input_wins_over_the_payload(self):
        decision = choose("push", push(ref="refs/heads/trunk", default="main"),
                          default_branch="trunk")
        self.assertTrue(decision.save)

    def test_a_push_to_another_branch_records_saves_nothing_and_warns(self):
        decision = choose("push", push(ref="refs/heads/feature/x"))
        self.assertEqual((decision.kind, decision.flags, decision.save), ("record", OFF, False))
        self.assertIn("refs/heads/feature/x", decision.warnings[0])

    def test_a_push_whose_default_branch_is_unknown_saves_nothing(self):
        decision = choose("push", {"ref": "refs/heads/main"})
        self.assertFalse(decision.save)
        self.assertTrue(decision.warnings)

    def test_a_pull_request_selects_against_its_base(self):
        decision = choose("pull_request", pull_request(base="release/1.x"))
        self.assertEqual(decision.kind, "select")
        self.assertEqual(decision.flags,
                         ["-Pyoriwake.select", "-Pyoriwake.observe=false",
                          "-Pyoriwake.base=origin/release/1.x", TRUSTED])
        self.assertFalse(decision.save)
        self.assertEqual(decision.warnings, [])

    def test_a_pull_request_that_narrows_always_passes_the_trusted_list(self):
        for observe, labels in ((False, ()), (True, ()), (False, ["yoriwake:full-run"])):
            decision = choose("pull_request", pull_request(labels=labels), observe=observe)
            self.assertIn(TRUSTED, decision.flags, (observe, labels))

    def test_a_pull_request_without_a_trusted_list_file_records_and_warns(self):
        decision = choose("pull_request", pull_request(), trusted_list="", trusted_listed=False)
        self.assertEqual((decision.kind, decision.flags), ("record", OFF))
        self.assertIn("trusted-map list", decision.warnings[0])

    def test_a_pull_request_whose_trusted_list_names_no_map_records_and_says_why(self):
        # A plugin that ignores the list would otherwise narrow from whatever was restored.
        for observe in (False, True):
            decision = choose("pull_request", pull_request(), observe=observe,
                              trusted_listed=False)
            self.assertEqual((decision.kind, decision.flags), ("record", OFF), observe)
            self.assertIn("vouched", decision.warnings[0])

    def test_a_pull_request_whose_lookup_did_not_finish_records_whatever_the_list_holds(self):
        # A restore can plant a list where the lookup writes it; only a finished lookup replaced it.
        decision = choose("pull_request", pull_request(), trusted_ok=False)
        self.assertEqual((decision.kind, decision.flags), ("record", OFF))
        self.assertIn("lookup", decision.warnings[0])

    def test_a_pull_request_whose_trusted_list_path_holds_whitespace_records(self):
        # A self-hosted runner's temp directory can hold a space; the flags are word-split.
        decision = choose("pull_request", pull_request(), trusted_list="/runner one/trusted.tsv")
        self.assertEqual((decision.kind, decision.flags), ("record", OFF))
        self.assertIn("whitespace", decision.warnings[0])

    def test_a_recording_run_passes_no_trusted_list(self):
        for event, payload in (("push", push()), ("schedule", {}), ("pull_request_target", push())):
            self.assertFalse(any("trustedMaps" in flag for flag in choose(event, payload).flags),
                             event)

    def test_a_pull_request_observes_instead_when_asked_and_never_both(self):
        decision = choose("pull_request", pull_request(), observe=True)
        self.assertEqual(decision.kind, "observe")
        self.assertIn("-Pyoriwake.observe", decision.flags)
        self.assertNotIn("-Pyoriwake.select", decision.flags)
        self.assertIn("-Pyoriwake.select=false", decision.flags)
        self.assertIn("-Pyoriwake.base=origin/main", decision.flags)

    def test_the_full_run_label_adds_the_full_run_flag(self):
        decision = choose("pull_request", pull_request(labels=["bug", "yoriwake:full-run"]))
        self.assertEqual(decision.flags[-1], "-Pyoriwake.fullRun")
        self.assertIn("-Pyoriwake.select", decision.flags)

    def test_another_label_adds_nothing(self):
        decision = choose("pull_request", pull_request(labels=["yoriwake:full"]))
        self.assertNotIn("-Pyoriwake.fullRun", decision.flags)

    def test_a_pull_request_never_saves_and_never_isolates(self):
        decision = choose("pull_request", pull_request(), isolated_capture=True)
        self.assertFalse(decision.save)
        self.assertNotIn("-Pyoriwake.isolatedCapture", decision.flags)

    def test_a_pull_request_without_a_restored_map_records_and_warns(self):
        decision = choose("pull_request", pull_request(labels=["yoriwake:full-run"]),
                          map_restored=False)
        self.assertEqual((decision.kind, decision.flags, decision.save), ("record", OFF, False))
        self.assertIn("no map", decision.warnings[0])

    def test_a_pull_request_whose_history_is_not_ready_records_and_warns(self):
        for ready in (False, None):
            decision = choose("pull_request", pull_request(), observe=True, history_ready=ready)
            self.assertEqual((decision.kind, decision.flags), ("record", OFF))
            self.assertIn("history", decision.warnings[0])

    def test_a_pull_request_without_a_base_records(self):
        for payload in ({}, {"pull_request": {"base": {}}}, pull_request(base="bad..name"),
                        pull_request(base="-x"), None):
            decision = choose("pull_request", payload)
            self.assertEqual((decision.kind, decision.flags), ("record", OFF), payload)
            self.assertTrue(decision.warnings)

    def test_a_matrix_job_without_a_key_records_and_names_the_input(self):
        decision = choose("pull_request", pull_request(), job_total=3)
        self.assertEqual((decision.kind, decision.flags), ("record", OFF))
        self.assertIn("`key`", decision.warnings[0])
        self.assertEqual(choose("pull_request", pull_request(), job_total=3, key="jdk17").kind,
                         "select")

    def test_a_matrix_job_without_a_key_saves_no_map_and_names_the_input(self):
        for event, payload in (("push", push()), ("schedule", {})):
            decision = choose(event, payload, job_total=2, isolated_capture=True)
            self.assertEqual((decision.kind, decision.flags, decision.save),
                             ("record", OFF, False), event)
            self.assertIn("`key`", decision.warnings[0])
            self.assertTrue(choose(event, payload, job_total=2, key="jdk17").save, event)

    def test_flags_the_action_owns_in_the_inputs_make_the_run_record(self):
        for tasks, gradle_args in (
            ("test", "-Pyoriwake.select"),
            ("test", "--info -Pyoriwake.base=origin/x"),
            ("test", "-P yoriwake.observe"),
            ("test", "--project-prop=yoriwake.fullRun"),
            ("test -Pyoriwake.complement", ""),
            ("test", "-Dorg.gradle.project.yoriwake.select=true"),
            ("test", "-Pyoriwake.trustedMaps=/tmp/mine.tsv"),
            ("test", "-P yoriwake.trustedMaps"),
        ):
            decision = choose("pull_request", pull_request(), tasks=tasks, gradle_args=gradle_args)
            self.assertEqual((decision.kind, decision.flags), ("record", OFF), gradle_args)
            self.assertIn("owns", decision.warnings[0])

    def test_other_flags_in_the_inputs_change_nothing(self):
        decision = choose("pull_request", pull_request(),
                          gradle_args="-Pyoriwake.isolatedCapture -Pyoriwake.alwaysRun=a.B --info")
        self.assertEqual(decision.kind, "select")

    def test_every_other_event_records_saves_nothing_and_names_the_event(self):
        for event in ("pull_request_target", "issue_comment", "workflow_dispatch",
                      "workflow_run"):
            decision = choose(event, push(), isolated_capture=True)
            self.assertEqual((decision.kind, decision.flags, decision.save),
                             ("record", OFF, False), event)
            self.assertIn(event, decision.warnings[0])

    def test_a_merge_queue_run_selects_against_the_queue_s_target_and_saves_nothing(self):
        for target in ("main", "release/1.x"):
            decision = choose("merge_group", merge_group(target), isolated_capture=True,
                              queued_labels=lambda payload: {"bug"})
            self.assertEqual(decision.kind, "select")
            self.assertEqual(decision.flags,
                             ["-Pyoriwake.select", "-Pyoriwake.observe=false",
                              f"-Pyoriwake.base=origin/{target}", TRUSTED])
            self.assertFalse(decision.save)
            self.assertEqual(decision.warnings, [])

    def test_a_merge_queue_run_observes_instead_when_asked(self):
        decision = choose("merge_group", merge_group(), observe=True,
                          queued_labels=lambda payload: set())
        self.assertEqual(decision.kind, "observe")
        self.assertEqual(decision.flags[:2], ["-Pyoriwake.observe", "-Pyoriwake.select=false"])

    def test_the_full_run_label_of_the_queued_pull_request_adds_the_full_run_flag(self):
        decision = choose("merge_group", merge_group(),
                          queued_labels=lambda payload: {"yoriwake:full-run"})
        self.assertEqual(decision.flags[-1], "-Pyoriwake.fullRun")

    def test_a_merge_queue_run_whose_labels_cannot_be_read_records_and_says_why(self):
        def unread(payload):
            raise ya.LabelsUnread("HTTP 500")
        decision = choose("merge_group", merge_group(), queued_labels=unread)
        self.assertEqual((decision.kind, decision.flags, decision.save), ("record", OFF, False))
        self.assertIn("labels", decision.warnings[0])
        self.assertIn("HTTP 500", decision.warnings[0])

    def test_a_merge_queue_run_records_where_a_pull_request_does_without_asking_for_labels(self):
        def never(payload):
            self.fail("the labels were read for a run that records")
        for overrides, why in (
            ({"map_restored": False}, "no map"),
            ({"history_ready": None}, "history"),
            ({"trusted_ok": False}, "lookup"),
            ({"trusted_listed": False}, "vouched"),
            ({"trusted_list": "/a b/trusted.tsv"}, "whitespace"),
            ({"job_total": 2}, "`key`"),
            ({"gradle_args": "-Pyoriwake.select"}, "owns"),
        ):
            decision = choose("merge_group", merge_group(), queued_labels=never, **overrides)
            self.assertEqual((decision.kind, decision.flags, decision.save),
                             ("record", OFF, False), overrides)
            self.assertIn(why, decision.warnings[0])

    def test_a_merge_queue_run_without_a_target_branch_records(self):
        for payload in ({}, None, {"merge_group": None}, {"merge_group": {"base_ref": None}},
                        {"merge_group": {"base_ref": "main"}},
                        {"merge_group": {"base_ref": "refs/tags/main"}},
                        {"merge_group": {"base_ref": "refs/heads/-x"}}):
            decision = choose("merge_group", payload)
            self.assertEqual((decision.kind, decision.flags), ("record", OFF), payload)
            self.assertIn("target branch", decision.warnings[0])

    def test_the_queued_pull_request_is_read_from_the_entry_s_branch(self):
        for target in ("main", "release/1.x", "team/pr-3-abc"):
            self.assertEqual(ya.queued_pull_request(merge_group(target)), "12", target)
        for head in ("refs/heads/main", "refs/heads/gh-readonly-queue/main/pr-x-abc",
                     "refs/heads/gh-readonly-queue/main/pr-1-abc/../../x", None, 3):
            self.assertIsNone(ya.queued_pull_request({"merge_group": {"head_ref": head}}), head)
        self.assertIsNone(ya.queued_pull_request(None))

    def test_the_default_branch_s_run_ignores_preconditions_of_selection(self):
        decision = choose("push", push(), map_restored=False, history_ready=None)
        self.assertEqual((decision.kind, decision.save), ("record", True))


MAVEN_OFF = ["-Dyoriwake.select=false", "-Dyoriwake.observe=false"]


class NightlyFlags(unittest.TestCase):
    """`isolated-capture: nightly`: the schedule records in isolation and is the only run that saves."""

    def test_the_schedule_records_in_isolation_and_saves(self):
        decision = choose("schedule", {"schedule": "0 3 * * *"}, isolated_nightly=True,
                          isolated_capture_forks="4")
        self.assertEqual(decision, ya.Decision(
            "record", [*OFF, "-Pyoriwake.isolatedCapture", "-Pyoriwake.isolatedCaptureForks=4",
                       "--no-build-cache"], True, [], True))

    def test_only_the_nightly_recording_turns_the_build_cache_off(self):
        for event, payload in (("schedule", {}), ("push", push())):
            self.assertNotIn("--no-build-cache", choose(event, payload, isolated_capture=True).flags)
        self.assertNotIn("--no-build-cache", choose("push", push(), isolated_nightly=True).flags)

    def test_a_push_to_the_default_branch_records_as_the_build_is_set_and_saves_nothing(self):
        decision = choose("push", push(), isolated_nightly=True, isolated_capture_forks="4")
        self.assertEqual(decision, ya.Decision("record", OFF, False, []))

    def test_maven_takes_both_as_user_properties(self):
        off = [flag.replace("-P", "-D") for flag in OFF]
        self.assertEqual(choose("schedule", {}, isolated_nightly=True, tool="maven").flags,
                         [*off, "-Dyoriwake.isolatedCapture", "-Dmaven.build.cache.enabled=false"])
        self.assertEqual(choose("push", push(), isolated_nightly=True, tool="maven").flags, off)

    def test_a_run_without_a_map_names_the_schedule_trigger(self):
        for event, payload in (("push", push()), ("pull_request", pull_request()),
                               ("merge_group", merge_group())):
            for nightly in (True, False):
                decision = choose(event, payload, isolated_nightly=nightly, map_restored=False)
                self.assertEqual(any("`on: schedule`" in w for w in decision.warnings), nightly,
                                 (event, decision.warnings))

    def test_a_pull_request_with_a_map_selects_as_without_the_option(self):
        self.assertEqual(choose("pull_request", pull_request(), isolated_nightly=True),
                         choose("pull_request", pull_request()))

    def test_a_matrix_job_without_a_key_still_saves_nothing(self):
        decision = choose("schedule", {}, isolated_nightly=True, job_total=2)
        self.assertEqual((decision.flags, decision.save, decision.nightly), (OFF, False, False))

    def test_a_default_branch_github_runs_no_schedule_on_saves_on_the_push_instead(self):
        pushed = choose("push", push("refs/heads/develop", "main"), isolated_nightly=True,
                        default_branch="develop")
        self.assertEqual((pushed.flags, pushed.save, len(pushed.warnings)), (OFF, True, 1))
        scheduled = choose("schedule", {}, isolated_nightly=True, default_branch="develop",
                           run_branch="main")
        self.assertEqual((scheduled.flags, scheduled.save, scheduled.nightly, len(scheduled.warnings)),
                         (OFF, False, False, 1))
        for decision in (pushed, scheduled):
            self.assertIn("main", decision.warnings[0])
            self.assertIn("develop", decision.warnings[0])
        # Its pushes save, so the schedule is not what a missing map waits for.
        missing = choose("pull_request", {**pull_request(), **push()}, isolated_nightly=True,
                         default_branch="develop", map_restored=False)
        self.assertNotIn("schedule", missing.warnings[0])

    def test_naming_the_repository_s_own_default_branch_changes_nothing(self):
        for event, payload in (("push", push()), ("schedule", {})):
            self.assertEqual(choose(event, payload, isolated_nightly=True, default_branch="main"),
                             choose(event, payload, isolated_nightly=True))


class ChooseMavenFlags(unittest.TestCase):
    """Maven takes the same flags, in the same cases, as user properties."""

    def test_a_push_to_the_default_branch_records_and_saves(self):
        decision = choose("push", push(), tool="maven", isolated_capture=True)
        self.assertEqual((decision.kind, decision.flags, decision.save),
                         ("record", [*MAVEN_OFF, "-Dyoriwake.isolatedCapture"], True))

    def test_a_pull_request_selects_against_its_base(self):
        decision = choose("pull_request", pull_request(labels=["yoriwake:full-run"]), tool="maven")
        self.assertEqual(decision.flags,
                         ["-Dyoriwake.select", "-Dyoriwake.observe=false",
                          "-Dyoriwake.base=origin/main", f"-Dyoriwake.trustedMaps={LIST}",
                          "-Dyoriwake.fullRun"])
        observed = choose("pull_request", pull_request(), tool="maven", observe=True)
        self.assertEqual(observed.flags[:2], ["-Dyoriwake.observe", "-Dyoriwake.select=false"])

    def test_every_case_decides_as_on_gradle_with_user_properties(self):
        cases = [
            ("push", push(), {}),
            ("push", push(), {"isolated_capture": True}),
            ("push", push(), {"isolated_capture": True, "isolated_capture_forks": "4"}),
            ("push", push(), {"isolated_capture": True, "isolated_capture_forks": "two"}),
            ("push", push(ref="refs/heads/feature/x"), {}),
            ("push", {"ref": "refs/heads/main"}, {}),
            ("schedule", {}, {"isolated_capture": True}),
            ("pull_request", pull_request(), {}),
            ("pull_request", pull_request(), {"observe": True}),
            ("pull_request", pull_request(labels=["yoriwake:full-run"]), {}),
            ("pull_request", pull_request(), {"map_restored": False}),
            ("pull_request", pull_request(), {"history_ready": None}),
            ("pull_request", pull_request(), {"trusted_ok": False}),
            ("pull_request", pull_request(), {"trusted_listed": False}),
            ("pull_request", pull_request(), {"trusted_list": "/a b/trusted.tsv"}),
            ("pull_request", {}, {}),
            ("pull_request", pull_request(), {"job_total": 2}),
            ("pull_request", pull_request(), {"gradle_args": "-Pyoriwake.select"}),
            ("workflow_dispatch", push(), {}),
            ("merge_group", merge_group(), {"queued_labels": lambda payload: set()}),
            ("merge_group", merge_group(), {"queued_labels": lambda payload: {"yoriwake:full-run"}}),
            ("merge_group", {}, {}),
        ]
        for event, payload, overrides in cases:
            gradle = choose(event, payload, **overrides)
            maven = choose(event, payload, tool="maven", **overrides)
            self.assertEqual(
                (maven.kind, maven.save, maven.warnings),
                (gradle.kind, gradle.save, gradle.warnings), (event, overrides))
            self.assertEqual(maven.flags, [f"-D{flag[2:]}" for flag in gradle.flags],
                             (event, overrides))

    def test_flags_the_action_owns_in_maven_args_make_the_run_record(self):
        for tasks, maven_args in (
            ("test", "-Dyoriwake.select"),
            ("test", "-D yoriwake.base=x"),
            ("test", "--define yoriwake.trustedMaps=/tmp/mine.tsv"),
            ("test -Dyoriwake.observe=true", ""),
        ):
            decision = choose("pull_request", pull_request(), tool="maven", tasks=tasks,
                              maven_args=maven_args)
            self.assertEqual((decision.kind, decision.flags), ("record", MAVEN_OFF), maven_args)
            self.assertIn("owns", decision.warnings[0])

    def test_owned_flags_in_either_tool_s_input_make_the_run_record(self):
        for tool, gradle_args, maven_args in (("gradle", "", "-Dyoriwake.select"),
                                              ("maven", "-Pyoriwake.select", "")):
            decision = choose("pull_request", pull_request(), tool=tool, gradle_args=gradle_args,
                              maven_args=maven_args)
            self.assertEqual(decision.kind, "record", tool)

    def test_other_properties_in_maven_args_change_nothing(self):
        decision = choose("pull_request", pull_request(), tool="maven",
                          maven_args="--batch-mode -Dyoriwake.version=x -Dyoriwake.isolatedCapture")
        self.assertEqual(decision.kind, "select")


def git(cwd, *args, check=True):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr}")
    return result.stdout.strip()


class Repos:
    """A remote holding a default branch, a pull request's merge ref and an unrelated branch.

    The default branch is longer than the first deepening step, so a clone deepened by it stays
    shallow.
    """

    def __init__(self, root: Path):
        self.root = root
        self.origin = root / "origin"
        work = root / "author"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        git(work, "config", "user.email", "t@example.com")
        git(work, "config", "user.name", "t")
        git(work, "config", "commit.gpgsign", "false")
        self.main = [self.commit(work, f"main {n}") for n in range(60)]
        git(work, "checkout", "-q", "-b", "feature", self.main[55])
        feature = [self.commit(work, f"feature {n}") for n in range(2)]
        git(work, "checkout", "-q", "main")
        git(work, "merge", "-q", "--no-ff", "-m", "merge", "feature")
        self.merge = git(work, "rev-parse", "HEAD")
        git(work, "reset", "-q", "--hard", self.main[-1])
        git(work, "checkout", "-q", "-b", "other", self.main[1])
        self.other = self.commit(work, "other")
        git(work, "checkout", "-q", "main")
        git(root, "clone", "-q", "--bare", str(work), str(self.origin))
        git(self.origin, "update-ref", "refs/pull/1/merge", self.merge)
        self.queue_ref = f"gh-readonly-queue/main/pr-1-{self.main[-1]}"
        git(self.origin, "update-ref", f"refs/heads/{self.queue_ref}", self.merge)
        git(self.origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
        self.feature_tip = feature[-1]

    @staticmethod
    def commit(work, message):
        name = message.replace(" ", "-") + ".txt"
        (work / name).write_text(message + "\n")
        git(work, "add", name)
        git(work, "commit", "-q", "-m", message)
        return git(work, "rev-parse", "HEAD")

    def pull_request_checkout(self, depth=1):
        """What actions/checkout leaves for a pull request: the merge ref only, detached."""
        ws = Path(tempfile.mkdtemp(dir=self.root))
        git(ws, "init", "-q")
        git(ws, "remote", "add", "origin", self.origin.as_uri())
        fetch = ["fetch", "-q", "--no-tags"]
        if depth:
            fetch.append(f"--depth={depth}")
        git(ws, *fetch, "origin", "+refs/pull/1/merge:refs/remotes/pull/1/merge")
        git(ws, "checkout", "-q", "--detach", "refs/remotes/pull/1/merge")
        return ws


    def merge_queue_checkout(self):
        """What actions/checkout leaves for a merge queue run: the entry's branch, tracking its ref."""
        ws = Path(tempfile.mkdtemp(dir=self.root))
        remote = f"refs/remotes/origin/{self.queue_ref}"
        git(ws, "init", "-q")
        git(ws, "remote", "add", "origin", self.origin.as_uri())
        git(ws, "fetch", "-q", "--no-tags", "--depth=1", "origin", f"+{self.merge}:{remote}")
        git(ws, "checkout", "-q", "-B", self.queue_ref, remote)
        return ws


def write_map(ws: Path, stamp: str, task="test-0123abcd"):
    task_dir = ws / ".gradle" / "yoriwake" / task
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "capture-commit").write_text(stamp + "\n")
    return ws / ".gradle" / "yoriwake"


class Deepen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.repos = Repos(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_depth_one_pull_request_checkout_reaches_the_merge_base_in_the_second_step(self):
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, self.repos.main[-3])
        history = ya.deepen("main", maps, ws)
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(history.steps, 2)
        self.assertEqual(git(ws, "rev-parse", "refs/remotes/origin/main"), self.repos.main[-1])
        self.assertEqual(git(ws, "rev-parse", "--is-shallow-repository"), "true")

    def test_a_depth_one_merge_queue_checkout_reaches_the_target_branch(self):
        ws = self.repos.merge_queue_checkout()
        maps = write_map(ws, self.repos.main[-3])
        history = ya.deepen("main", maps, ws)
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(git(ws, "merge-base", "HEAD", "refs/remotes/origin/main"),
                         self.repos.main[-1])

    def test_a_capture_commit_on_no_fetched_branch_unshallows_then_reports_not_ready(self):
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, self.repos.other)
        history = ya.deepen("main", maps, ws)
        self.assertFalse(history.ready)
        self.assertEqual(history.steps, 4)  # 1, 50, 500, then all
        self.assertEqual(git(ws, "rev-parse", "--is-shallow-repository"), "false")
        self.assertTrue(any(self.repos.other[:12] in note for note in history.notes),
                        history.notes)

    def test_every_map_s_capture_commit_must_be_on_the_base(self):
        ws = self.repos.pull_request_checkout()
        write_map(ws, self.repos.main[-3], task="test-0123abcd")
        maps = write_map(ws, self.repos.feature_tip, task="integrationTest-89abcdef")
        self.assertFalse(ya.deepen("main", maps, ws).ready)

    def test_a_capture_stamp_that_is_not_a_commit_is_not_ready(self):
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, "not-a-hash")
        self.assertFalse(ya.deepen("main", maps, ws).ready)

    def test_a_map_without_a_capture_stamp_needs_only_the_merge_base(self):
        ws = self.repos.pull_request_checkout()
        maps = ws / ".gradle" / "yoriwake"
        (maps / "test-0123abcd").mkdir(parents=True)
        history = ya.deepen("main", maps, ws)
        self.assertTrue(history.ready, history.notes)

    def test_a_full_clone_takes_one_step(self):
        ws = self.repos.pull_request_checkout(depth=0)
        maps = write_map(ws, self.repos.main[-3])
        history = ya.deepen("main", maps, ws)
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(history.steps, 1)

    def test_a_base_the_remote_does_not_have_is_not_ready(self):
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, self.repos.main[-3])
        history = ya.deepen("nope", maps, ws)
        self.assertFalse(history.ready)
        self.assertTrue(history.notes)

    def test_a_base_that_is_not_a_branch_name_is_never_fetched(self):
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, self.repos.main[-3])
        for base in ("", "-upload-pack=x", "a..b", "main:refs/heads/x"):
            self.assertFalse(ya.deepen(base, maps, ws).ready, base)
        self.assertEqual(git(ws, "for-each-ref", "refs/remotes/origin"), "")

    def test_a_directory_that_is_not_a_repository_is_not_ready(self):
        plain = Path(tempfile.mkdtemp(dir=self.tmp))
        self.assertFalse(ya.deepen("main", plain / "maps", plain).ready)


class MapAge(unittest.TestCase):
    """What a pull request's summary says of a nightly map's age, over real repositories."""

    DAY = 86400

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.repos = Repos(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def committed(self, commit):
        return int(git(self.repos.origin, "show", "-s", "--format=%ct", commit))

    def age(self, *commits, days=0, scheduled=True, ws=None):
        """The line and the warning, `days` after the first commit the newest of `commits` lacks."""
        if ws is None:
            ws = self.repos.pull_request_checkout()
            self.assertTrue(ya.deepen("main", ws / "no-maps", ws).ready)
        at = max(self.repos.main.index(commit) for commit in commits) + 1
        since = self.committed(self.repos.main[min(at, len(self.repos.main) - 1)])
        return ya.map_age(ws, "main", commits, since + days * self.DAY, scheduled)

    def test_the_line_names_the_commit_and_how_far_the_base_moved_on(self):
        commit = self.repos.main[-4]
        self.assertEqual(self.age(commit), (
            f"The restored map was recorded at commit `{commit[:12]}`; `main` is 3 commits ahead of it.",
            ""))

    def test_it_warns_once_the_first_later_commit_is_over_four_days_old(self):
        commit = self.repos.main[-4]
        self.assertEqual(self.age(commit, days=3)[1], "")
        self.assertIn("no scheduled run has saved one since", self.age(commit, days=5)[1])

    def test_an_old_map_of_a_base_that_did_not_move_is_no_warning(self):
        line, late = self.age(self.repos.main[-1], days=30)
        self.assertIn("is 0 commits ahead", line)
        self.assertEqual(late, "")

    def test_a_base_no_schedule_runs_on_is_never_late(self):
        line, late = self.age(self.repos.main[-4], days=30, scheduled=False)
        self.assertIn("3 commits", line)
        self.assertEqual(late, "")

    def test_of_two_maps_the_line_names_the_older_and_the_newer_decides_the_warning(self):
        older, newer = self.repos.main[-6], self.repos.main[-1]
        line, late = self.age(older, newer, days=30)
        self.assertIn(f"The oldest of the restored maps was recorded at commit `{older[:12]}`", line)
        self.assertIn("5 commits", line)
        self.assertEqual(late, "")

    def test_no_map_with_a_commit_says_nothing(self):
        self.assertEqual(ya.map_age(self.tmp, "main", [], 0, True), ("", ""))

    def test_a_directory_git_cannot_read_says_nothing(self):
        plain = Path(tempfile.mkdtemp(dir=self.tmp))
        self.assertEqual(ya.map_age(plain, "main", [self.repos.main[0]], 0, True), ("", ""))

    def test_a_merged_pull_request_is_one_commit_however_short_the_clone(self):
        """The map's commit is reachable through the merged branch long before the base branch's own
        line reaches it, so the clone can be deep enough to select and too short to count."""
        work, origin = self.tmp / "long", self.tmp / "long-origin"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        for name, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
            git(work, "config", name, value)
        captured = Repos.commit(work, "captured")
        git(work, "checkout", "-q", "-b", "feature")
        Repos.commit(work, "feature")
        git(work, "checkout", "-q", "main")
        for n in range(8):
            Repos.commit(work, f"main {n}")
        git(work, "merge", "-q", "--no-ff", "-m", "merge", "feature")
        git(self.tmp, "clone", "-q", "--bare", str(work), str(origin))
        for depth, said in ((4, "at least 4 commits"), (100, "is 9 commits")):
            ws = Path(tempfile.mkdtemp(dir=self.tmp))
            git(ws, "init", "-q")
            git(ws, "fetch", "-q", f"--depth={depth}", origin.as_uri(), "+main:refs/remotes/origin/main")
            self.assertIn(said, ya.map_age(ws, "main", [captured], 0, True)[0])

    def deepen_step(self, ws, payload=None, **environment):
        state = Path(tempfile.mkdtemp(dir=self.tmp))
        output, event = state / "output", state / "event.json"
        event.write_text(json.dumps({**pull_request(), **push()} if payload is None else payload))
        result = subprocess.run(
            [sys.executable, str(Path(ya.__file__)), "deepen"], cwd=ws, capture_output=True, text=True,
            env={**BASE_ENV, "GITHUB_OUTPUT": str(output), "YORIWAKE_STATE": str(state),
                 "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event),
                 "YORIWAKE_MAP_DIR": ".gradle/yoriwake", **environment})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text(), "history-ready=true\n")
        line = state / "map-age"
        return line.read_text() if line.is_file() else None, result.stdout

    def test_the_deepen_step_leaves_the_line_only_with_the_option(self):
        ws = self.repos.pull_request_checkout()
        write_map(ws, self.repos.main[-4])
        self.assertIn("3 commits ahead", self.deepen_step(ws, YORIWAKE_ISOLATED_CAPTURE="nightly")[0])
        for value in ("true", "false", "", "Nightly"):
            self.assertIsNone(self.deepen_step(ws, YORIWAKE_ISOLATED_CAPTURE=value)[0], value)
        self.assertIsNone(self.deepen_step(ws, YORIWAKE_ISOLATED_CAPTURE="nightly",
                                           YORIWAKE_DEFAULT_BRANCH="develop")[0])

    def test_the_deepen_step_warns_only_of_the_branch_the_schedule_runs_on(self):
        origin = self.tmp / "old-origin"
        work = self.tmp / "old"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        git(work, "config", "commit.gpgsign", "false")
        commits = []
        for days in (11, 10, 9):
            when = f"{int(time.time()) - days * self.DAY} +0000"
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "c"], cwd=work, check=True,
                           env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when,
                                "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
            commits.append(git(work, "rev-parse", "HEAD"))
        git(work, "branch", "release")
        git(self.tmp, "clone", "-q", "--bare", str(work), str(origin))
        git(work, "remote", "add", "origin", origin.as_uri())
        write_map(work, commits[0])
        for base, warned in (("main", True), ("release", False)):
            line, stdout = self.deepen_step(work, {**pull_request(base), **push()},
                                            YORIWAKE_ISOLATED_CAPTURE="nightly")
            self.assertIn("2 commits ahead", line)
            self.assertEqual("::warning" in stdout, warned, stdout)

    def test_an_age_that_cannot_be_worked_out_leaves_the_history_ready(self):
        ws = self.repos.pull_request_checkout()
        write_map(ws, self.repos.main[-4])
        state, output = Path(tempfile.mkdtemp(dir=self.tmp)), self.tmp / "output"
        event = state / "event.json"
        event.write_text(json.dumps({**pull_request(), **push()}))
        with mock.patch.dict(os.environ, {
                "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event),
                "GITHUB_OUTPUT": str(output), "YORIWAKE_STATE": str(state),
                "YORIWAKE_MAP_DIR": str(ws / ".gradle" / "yoriwake"),
                "YORIWAKE_ISOLATED_CAPTURE": "nightly"}), \
                mock.patch.object(ya.os, "getcwd", return_value=str(ws)), \
                mock.patch.object(ya, "map_age", side_effect=RuntimeError("broken")), \
                contextlib.redirect_stdout(io.StringIO()):
            ya.run_deepen()
        self.assertEqual(output.read_text(), "history-ready=true\n")


class RefusedFetch(unittest.TestCase):
    FORBIDDEN = ("fatal: unable to access 'https://github.com/o/r/': "
                 "The requested URL returned error: 403")

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.repos = Repos(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def deepen(self, answers, base="main"):
        """`answers` are git's messages for the first fetches, None for one that goes through."""
        ws = self.repos.pull_request_checkout()
        maps = write_map(ws, self.repos.main[-3])
        real, answers = ya._git, list(answers)
        self.fetches = []

        def fake(cwd, *args):
            if args[0] != "fetch":
                return real(cwd, *args)
            self.fetches.append(args[1:])
            message = answers.pop(0) if answers else None
            return real(cwd, *args) if message is None else (128, message)

        # The script's own `time` only: subprocess also calls time.sleep while it waits for git.
        with mock.patch.object(ya, "_git", fake), mock.patch.object(ya, "time") as clock:
            history = ya.deepen(base, maps, ws)
        self.waits = [call.args[0] for call in clock.sleep.call_args_list]
        return history

    def test_a_fetch_refused_once_is_repeated_and_noted(self):
        history = self.deepen([self.FORBIDDEN])
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(self.waits, [15])
        self.assertEqual(self.fetches[0], self.fetches[1])
        self.assertEqual(len(history.repeats), 1)
        self.assertIn("error: 403", history.repeats[0])
        self.assertEqual([n for n in history.notes if "tried again" in n], list(history.repeats))

    def test_a_fetch_refused_twice_is_not_tried_a_third_time(self):
        history = self.deepen([self.FORBIDDEN, self.FORBIDDEN])
        self.assertFalse(history.ready)
        self.assertEqual(len(self.fetches), 2)
        self.assertEqual(history.notes[-1], f"fetching main from origin failed: {self.FORBIDDEN}")

    def test_the_fetch_of_head_is_repeated_too(self):
        history = self.deepen([None, None, self.FORBIDDEN])
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(self.fetches[2][-1], self.repos.merge)
        self.assertEqual(self.fetches[2], self.fetches[3])
        self.assertIn("fetching HEAD from origin", history.repeats[0])
        self.assertEqual(self.waits, [15])

    def test_a_ref_the_remote_does_not_have_is_fetched_once(self):
        history = self.deepen([], base="nope")
        self.assertFalse(history.ready)
        self.assertEqual((len(self.fetches), self.waits, history.repeats), (1, [], ()))

    def test_which_messages_are_repeated(self):
        url = "fatal: unable to access 'https://github.com/o/r/': "
        for message, repeated in (
                (url + "The requested URL returned error: 429", True),
                (url + "The requested URL returned error: 503", True),
                ("error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502", True),
                (url + "Failed to connect to github.com port 443 after 75001 ms: "
                       "Couldn't connect to server", True),
                (url + "Connection timed out after 300000 milliseconds", True),
                (url + "Recv failure: Connection reset by peer", True),
                (url + "Recv failure: Connection was reset", True),
                ("fetch-pack: unexpected disconnect while reading sideband packet\n"
                 "fatal: early EOF", True),
                ("error: RPC failed; HTTP 500", True),
                (url + "Operation too slow. Less than 1000 bytes/sec transferred", True),
                (url + "Empty reply from server", True),
                ("error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: CANCEL", True),
                (url + "OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com", True),
                (url + "OpenSSL SSL_read: unexpected eof while reading, errno 0", True),
                (url + "GnuTLS recv error (-110): The TLS connection was terminated", True),
                ("fatal: the remote end hung up unexpectedly", True),
                (url + "The requested URL returned error: 401", False),
                ("fatal: couldn't find remote ref refs/heads/fix-503", False),
                ("remote: Repository not found.\n"
                 "fatal: repository 'https://github.com/o/r/' not found\n"
                 "fatal: the remote end hung up unexpectedly", False),
                ("fatal: couldn't find remote ref refs/heads/gone\n"
                 "fatal: the remote end hung up unexpectedly", False),
                ("error: Server does not allow request for unadvertised object abc\n"
                 "fatal: the remote end hung up unexpectedly", False),
                ("fatal: remote error: upload-pack: not our ref abc\n"
                 "fatal: the remote end hung up unexpectedly", False),
                ("Command '['git', 'fetch']' timed out after 1800 seconds", False)):
            with self.subTest(message):
                self.deepen([message, message])
                self.assertEqual(self.waits, [15] if repeated else [])


class GitNeverAsks(unittest.TestCase):
    def test_git_runs_without_a_prompt_or_a_dialog_for_credentials(self):
        code, seen = ya._git(None, "-c", "alias.seen=!echo $GIT_TERMINAL_PROMPT $GCM_INTERACTIVE; cat",
                             "seen")
        self.assertEqual((code, seen), (0, "0 Never"))


class DeepenALongHistory(unittest.TestCase):
    def test_a_capture_commit_beyond_the_last_depth_is_reached_by_unshallowing(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        origin = tmp / "origin"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        stream = "".join(
            f"commit refs/heads/main\nmark :{n}\ncommitter t <t@example.com> {1700000000 + n} +0000\n"
            f"data 2\n{n % 10}\n" + (f"from :{n - 1}\n" if n > 1 else "") + "\n"
            for n in range(1, 601))
        subprocess.run(["git", "fast-import", "--quiet"], cwd=origin,
                       input=stream.encode(), check=True)
        stamp = git(origin, "rev-parse", "main~550")
        ws = tmp / "ws"
        git(tmp, "clone", "-q", "--depth=1", origin.as_uri(), str(ws))
        maps = write_map(ws, stamp)
        history = ya.deepen("main", maps, ws)
        self.assertTrue(history.ready, history.notes)
        self.assertEqual(history.steps, 4)
        self.assertEqual(git(ws, "rev-parse", "--is-shallow-repository"), "false")


def place(map_dir: Path, task: str, files: dict, age_seconds=0):
    """Writes files into a task's map directory: text, a fixture file, or a fixture run's files."""
    task_dir = map_dir / task
    task_dir.mkdir(parents=True, exist_ok=True)
    for name, source in files.items():
        if isinstance(source, Path) and source.is_dir():
            for each in source.iterdir():
                shutil.copyfile(each, task_dir / each.name)
            continue
        target = task_dir / name
        if isinstance(source, Path):
            shutil.copyfile(source, target)
        else:
            target.write_text(source, encoding="utf-8")
    if age_seconds:
        then = time.time() - age_seconds
        for each in task_dir.iterdir():
            os.utime(each, (then, then))
    return task_dir


def row_of(text, label="test"):
    return next(line for line in text.splitlines() if line.startswith(f"| `{label}`"))


class Summary(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.maps = self.tmp / "maps"
        self.stage = self.tmp / "stage"
        self.started = time.time() - 5

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def summarise(self, kind="select", flags="-Pyoriwake.select", warnings=()):
        return ya.summarise(self.maps, self.started, "c0ffee" * 6 + "abcd", kind, flags,
                            list(warnings), self.stage)

    def test_a_narrowed_task_shows_tests_run_and_skipped(self):
        place(self.maps, "test-7f007aca", {"schema-version": "7\n", "run": FIXTURES / "narrowed"})
        text, staged = self.summarise()
        row = row_of(text)
        self.assertIn("narrowed", row)
        self.assertIn("| 3 | 8 |", row)
        self.assertIn("| 7 |", row)
        self.assertIn("c0ffee", text)
        self.assertEqual(staged, [])

    def test_a_maven_execution_is_labelled_by_its_map_directory(self):
        place(self.maps, "dev.demo-demo-maven-surefire-plugin-default-test-1a2b3c4d",
              {"schema-version": "7\n", "run": FIXTURES / "narrowed"})
        row = row_of(self.summarise(flags="-Dyoriwake.select")[0],
                     "dev.demo-demo-maven-surefire-plugin-default-test")
        self.assertIn("narrowed", row)
        self.assertIn("| 3 | 8 |", row)

    def test_two_parts_are_merged(self):
        part = next((FIXTURES / "narrowed").iterdir()).read_text().splitlines()
        head = [line for line in part if line.startswith("#")]
        body = [line for line in part if not line.startswith("#")]
        place(self.maps, "test-7f007aca", {
            "decisions.tsv.100-1.part": "\n".join(head + body[:5]) + "\n",
            "decisions.tsv.200-1.part": "\n".join(head + body[5:]) + "\n",
            "decisions.tsv": "\n".join(head + body[5:]) + "\n",
        })
        self.assertIn("| 3 | 8 |", row_of(self.summarise()[0]))

    def test_a_recording_run_over_several_test_jvms_counts_every_test_once(self):
        place(self.maps, "test-7f007aca", {"schema-version": "7\n", "run": FIXTURES / "record"})
        self.assertGreater(len(list((self.maps / "test-7f007aca").glob("*.part"))), 1)
        row = row_of(self.summarise(kind="record", flags="")[0])
        self.assertIn("recorded", row)
        self.assertIn("| 11 | 0 |", row)

    def test_a_test_any_writer_ran_counts_as_run(self):
        head = "# test\tverdict\treason\n#!outcome\tnarrowed\n"
        place(self.maps, "test-7f007aca", {
            "decisions.tsv.1-1.part": head + "[t:a]\tincluded\tREACHES_CHANGE\n",
            "decisions.tsv.2-1.part": head + "[t:a]\texcluded\tSKIPPED\n[t:b]\texcluded\tSKIPPED\n",
        })
        self.assertIn("| 1 | 1 |", row_of(self.summarise()[0]))

    def test_containers_are_not_counted_as_tests(self):
        head = "# test\tverdict\treason\n#!outcome\tnarrowed\n"
        place(self.maps, "test-7f007aca", {"decisions.tsv.1-1.part": head + "".join(
            f"{test}\t{verdict}\tR\n" for test, verdict in (
                ("[engine:e]", "included"),
                ("[engine:e]/[class:A]", "included"),
                ("[engine:e]/[class:A]/[method:a()]", "included"),
                ("[engine:e]/[class:A]/[method:a2()]", "excluded"),
                ("[engine:e]/[class:B]", "excluded"),
                ("[engine:e]/[class:B]/[method:b()]", "excluded"),
            ))})
        self.assertIn("| 1 | 2 |", row_of(self.summarise()[0]))

    def test_files_older_than_the_run_read_did_not_run(self):
        place(self.maps, "test-7f007aca", {
            "schema-version": "7\n",
            "run": FIXTURES / "observed",
            "decisions.tsv": next((FIXTURES / "observed").glob("*.part")),
        }, age_seconds=3600)
        text, staged = self.summarise()
        self.assertIn("did not run", row_of(text))
        self.assertNotIn("Observed", text)
        self.assertEqual(staged, [])

    def test_a_declined_run_names_the_decline(self):
        place(self.maps, "test-7f007aca", {"schema-version": "7\n", "run": FIXTURES / "declined"})
        row = row_of(self.summarise(flags="-Pyoriwake.select -Pyoriwake.fullRun")[0])
        self.assertIn("full-run-requested", row)
        self.assertIn("| 11 | 0 |", row)

    def test_an_observed_run_shows_the_observation_s_counts_and_stages_it(self):
        place(self.maps, "app-test-89abcdef", {"schema-version": "7\n", "run": FIXTURES / "observed"})
        text, staged = self.summarise(kind="observe", flags="-Pyoriwake.observe")
        row = row_of(text, "app-test")
        self.assertIn("observed: would have narrowed", row)
        self.assertIn("| 11 | 0 |", row)
        self.assertIn("2 failed, 2 of them kept; 0 would-be misses; 8 tests would have been "
                      "skipped, 0.007 s of recorded test time", text)
        self.assertEqual(len(staged), 1)
        self.assertEqual(json.loads(staged[0].read_text())["wouldBeSkipped"], 8)
        self.assertEqual(staged[0].parent.name, "app-test")

    def test_an_observation_with_a_would_be_miss_counts_it(self):
        place(self.maps, "test-7f007aca", {"observation.json": FIXTURES / "observation-miss.json"})
        text, _ = self.summarise(kind="observe")
        self.assertIn("2 failed, 1 of them kept; 1 would-be miss; 2 tests would have been "
                      "skipped, 0.004 s of recorded test time", text)

    def test_the_summary_shows_counts_never_percentages(self):
        place(self.maps, "a-test-11111111", {"run": FIXTURES / "narrowed"})
        place(self.maps, "b-test-22222222", {"run": FIXTURES / "declined"})
        place(self.maps, "c-test-33333333", {"run": FIXTURES / "observed"})
        place(self.maps, "d-test-44444444", {"observation.json": FIXTURES / "observation-miss.json"})
        text, _ = self.summarise(warnings=["a warning"])
        self.assertNotIn("%", text)
        self.assertIn("a warning", text)

    def test_a_missing_or_unparseable_file_is_a_line_never_an_exception(self):
        place(self.maps, "test-7f007aca", {
            "decisions.tsv.1-1.part": "\x00\x01 not a record",
            "observation.json": "{ not json",
            "schema-version": "seven\n",
        })
        place(self.maps, "other-0badf00d", {"observation.json": "[]"})
        (self.maps / "binary-0badf00d").mkdir()
        (self.maps / "binary-0badf00d" / "decisions.tsv.1-1.part").write_bytes(b"#!outcome\t\xff\n")
        text, staged = self.summarise(kind="observe")
        self.assertIn("could not be read", text)
        self.assertIn("`binary`", text)
        self.assertEqual(staged, [])

    def test_no_map_directory_says_so(self):
        text, staged = self.summarise(kind="record", flags="")
        self.assertIn("No map directory", text)
        self.assertIn("/maps`", text)
        self.assertEqual(staged, [])

    def test_text_from_the_files_cannot_break_the_table(self):
        head = "# test\tverdict\treason\n#!outcome\tfull-run\n#!full-run-kind\ta|b`c\n"
        place(self.maps, "test-7f007aca", {"decisions.tsv.1-1.part": head})
        row = row_of(self.summarise()[0])
        self.assertEqual(row.count("|"), 7, row)


class SummaryAge(unittest.TestCase):
    def test_the_line_on_the_map_s_age_follows_the_commit_and_is_all_that_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            facts = (Path(tmp) / "maps", None, "abc", "select", "", [], Path(tmp) / "stage")
            without, _ = ya.summarise(*facts)
            with_age, _ = ya.summarise(*facts, age="The restored map was recorded at commit `abc`.")
        self.assertIn("**select**.\n\nThe restored map was recorded", with_age)
        self.assertEqual(with_age.replace("The restored map was recorded at commit `abc`.\n\n", ""), without)


class CommandLine(unittest.TestCase):
    """The subcommands as the action calls them: facts in the environment, answers in files."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "output"
        self.out.write_text("")
        self.state = self.tmp / "state"
        self.state.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_helper(self, command, env, cwd=None):
        full = {
            **BASE_ENV,
            "GITHUB_OUTPUT": str(self.out),
            "YORIWAKE_STATE": str(self.state),
            **env,
        }
        return subprocess.run(
            [sys.executable, str(Path(ya.__file__)), command],
            env=full, cwd=cwd or self.tmp, capture_output=True, text=True,
        )

    def outputs(self):
        return dict(line.split("=", 1) for line in self.out.read_text().splitlines() if line)

    def payload(self, data, name="event.json"):
        path = self.tmp / name
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        return str(path)

    def test_flags_reads_the_event_from_the_environment(self):
        (self.state / "trusted.tsv").write_text(f"test-7f007aca\t{'ab' * 32}\n")
        result = self.run_helper("flags", {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload(pull_request(labels=["yoriwake:full-run"])),
            "YORIWAKE_MAP_RESTORED": "true",
            "YORIWAKE_HISTORY_READY": "true",
            "YORIWAKE_JOB_TOTAL": "1",
            "YORIWAKE_TASKS": "test",
            "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
            "YORIWAKE_TRUSTED_OUTCOME": "success",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), {
            "kind": "select",
            "flags": "-Pyoriwake.select -Pyoriwake.observe=false -Pyoriwake.base=origin/main "
                     f"-Pyoriwake.trustedMaps={self.state / 'trusted.tsv'} -Pyoriwake.fullRun",
            "save": "false",
        })

    def test_flags_are_chosen_for_a_branch_the_console_s_code_page_cannot_print(self):
        (self.state / "trusted.tsv").write_text(f"test-7f007aca\t{'ab' * 32}\n")
        result = self.run_helper("flags", {
            "PYTHONIOENCODING": "cp1252",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload(pull_request(base="\u6a5f\u80fd")),
            "YORIWAKE_MAP_RESTORED": "true",
            "YORIWAKE_HISTORY_READY": "true",
            "YORIWAKE_TASKS": "test",
            "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
            "YORIWAKE_TRUSTED_OUTCOME": "success",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kind=select\n", self.out.read_text(encoding="utf-8"))

    def test_flags_reads_the_build_tool_from_the_environment(self):
        (self.state / "trusted.tsv").write_text(f"test-7f007aca\t{'ab' * 32}\n")
        for maven_args, kind in (("--batch-mode", "select"), ("-Dyoriwake.select", "record")):
            self.out.write_text("")
            result = self.run_helper("flags", {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": self.payload(pull_request()),
                "YORIWAKE_TOOL": "maven",
                "YORIWAKE_MAVEN_ARGS": maven_args,
                "YORIWAKE_MAP_RESTORED": "true",
                "YORIWAKE_HISTORY_READY": "true",
                "YORIWAKE_TASKS": "verify",
                "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
                "YORIWAKE_TRUSTED_OUTCOME": "success",
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs = self.outputs()
            self.assertEqual(outputs["kind"], kind, maven_args)
            self.assertTrue(outputs["flags"].startswith("-Dyoriwake.select"), outputs)

    def test_flags_passes_the_forks_input_and_reports_one_it_leaves_out(self):
        self.assertIn("        YORIWAKE_ISOLATED_CAPTURE_FORKS: ${{ inputs.isolated-capture-forks }}",
                      action_step("flags"))
        isolated = " ".join([*OFF, "-Pyoriwake.isolatedCapture"])
        for value, flags, warns in ((" 2 ", f"{isolated} -Pyoriwake.isolatedCaptureForks=2", False),
                                    ("", isolated, False), ("  ", isolated, False),
                                    ("two", isolated, True)):
            self.out.write_text("")
            result = self.run_helper("flags", {
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_EVENT_PATH": self.payload(push()),
                "YORIWAKE_ISOLATED_CAPTURE": "true",
                "YORIWAKE_ISOLATED_CAPTURE_FORKS": value,
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.outputs(), {"kind": "record", "flags": flags, "save": "true"})
            self.assertEqual("::warning" in result.stdout, warns, value)

    def nightly_flags(self, event, payload, **env):
        self.out.write_text("")
        result = self.run_helper("flags", {
            "GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": self.payload(payload),
            "GITHUB_REF_NAME": "main", "YORIWAKE_MAP_RESTORED": "true",
            "YORIWAKE_MAP_DIR": str(self.tmp / "maps"), **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.outputs(), result.stdout

    def test_flags_reads_nightly_and_notes_which_restored_maps_are_whole(self):
        place(self.tmp / "maps", "test-7f007aca", {"map-digest": f"sha256 {DIGEST}\n"})
        place(self.tmp / "maps", "it-0badf00d", {"coverage.tsv": ""})
        outputs, _ = self.nightly_flags("schedule", {}, YORIWAKE_ISOLATED_CAPTURE="nightly")
        self.assertEqual(outputs, {"kind": "record", "save": "true", "nightly": "true",
                                   "flags": " ".join([*OFF, "-Pyoriwake.isolatedCapture",
                                                      "--no-build-cache"])})
        self.assertEqual((self.state / "digests-before.tsv").read_text(),
                         f"test-7f007aca\t{DIGEST}\n")
        outputs, _ = self.nightly_flags("push", push(), YORIWAKE_ISOLATED_CAPTURE="nightly")
        self.assertEqual(outputs, {"kind": "record", "save": "false", "flags": " ".join(OFF)})

    def test_flags_warns_of_a_value_it_does_not_know_and_reads_it_as_false(self):
        for value in ("Nightly", "weekly", "TRUE"):
            outputs, stdout = self.nightly_flags("schedule", {}, YORIWAKE_ISOLATED_CAPTURE=value)
            self.assertEqual(outputs, {"kind": "record", "save": "true", "flags": " ".join(OFF)})
            self.assertIn(f"`isolated-capture` input is '{value}'", stdout)
        for value in ("", "true", "false", "nightly"):
            _, stdout = self.nightly_flags("schedule", {}, YORIWAKE_ISOLATED_CAPTURE=value)
            self.assertNotIn("::warning", stdout)

    def test_an_overriding_event_is_read_before_the_runner_s(self):
        result = self.run_helper("flags", {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_EVENT_PATH": self.payload({}),
            "YORIWAKE_EVENT_NAME": "push",
            "YORIWAKE_EVENT_PATH": self.payload(push(), "push.json"),
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["save"], "true")

    def test_an_overriding_event_is_ignored_unless_the_run_was_dispatched(self):
        for real in ("pull_request_target", "issue_comment", "workflow_run", "pull_request", ""):
            self.out.write_text("")
            result = self.run_helper("flags", {
                "GITHUB_EVENT_NAME": real,
                "GITHUB_EVENT_PATH": self.payload(pull_request()),
                "YORIWAKE_EVENT_NAME": "push",
                "YORIWAKE_EVENT_PATH": self.payload(push(), "push.json"),
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.outputs()["save"], "false", real)

    def test_flags_records_when_the_trusted_list_names_no_map(self):
        for text in ("", "garbled line\n"):
            self.out.write_text("")
            (self.state / "trusted.tsv").write_text(text)
            result = self.run_helper("flags", {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": self.payload(pull_request()),
                "YORIWAKE_MAP_RESTORED": "true",
                "YORIWAKE_HISTORY_READY": "true",
                "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
                "YORIWAKE_TRUSTED_OUTCOME": "success",
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.outputs()["kind"], "record", text)
            self.assertEqual(self.outputs()["flags"], " ".join(OFF), text)

    def test_flags_records_unless_the_lookup_step_succeeded(self):
        (self.state / "trusted.tsv").write_text(f"test-7f007aca\t{'ab' * 32}\n")
        for outcome in ("failure", "skipped", ""):
            self.out.write_text("")
            result = self.run_helper("flags", {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": self.payload(pull_request()),
                "YORIWAKE_MAP_RESTORED": "true",
                "YORIWAKE_HISTORY_READY": "true",
                "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
                "YORIWAKE_TRUSTED_OUTCOME": outcome,
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.outputs()["kind"], "record", outcome)

    def test_the_flags_step_reads_the_lookup_step_s_outcome(self):
        self.assertIn("        YORIWAKE_TRUSTED_OUTCOME: ${{ steps.trusted.outcome }}",
                      action_step("flags"))

    def test_an_unreadable_payload_records_and_warns(self):
        result = self.run_helper("flags", {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload("{ not json"),
            "YORIWAKE_MAP_RESTORED": "true",
            "YORIWAKE_HISTORY_READY": "true",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["kind"], "record")
        self.assertEqual(self.outputs()["flags"], " ".join(OFF))
        self.assertIn("::warning", result.stdout)
        self.assertTrue((self.state / "warnings").read_text().strip())

    def test_only_the_word_true_counts_as_established(self):
        for restored, ready in (("True ", "true"), ("true", ""), ("1", "true"), ("", "")):
            self.out.write_text("")
            self.run_helper("flags", {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": self.payload(pull_request()),
                "YORIWAKE_MAP_RESTORED": restored,
                "YORIWAKE_HISTORY_READY": ready,
            })
            self.assertEqual(self.outputs()["kind"], "record", (restored, ready))

    def test_deepen_reports_false_when_it_cannot_tell(self):
        result = self.run_helper("deepen", {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload(pull_request()),
            "YORIWAKE_MAP_DIR": str(self.tmp / "maps"),
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), {"history-ready": "false"})

    def test_deepen_warns_of_a_repeated_fetch_so_the_job_summary_names_it(self):
        history = ya.History(True, 1, ["refused, tried again", "ready"], ("refused, tried again",))
        with mock.patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload(pull_request()),
            "GITHUB_OUTPUT": str(self.out),
            "YORIWAKE_STATE": str(self.state),
        }), mock.patch.object(ya, "deepen", return_value=history), \
                contextlib.redirect_stdout(io.StringIO()):
            ya.run_deepen()
        self.assertEqual((self.state / "warnings").read_text(), "refused, tried again\n")
        self.assertEqual(self.outputs(), {"history-ready": "true"})

    def test_deepen_fetches_the_target_branch_of_a_merge_queue_run(self):
        repos = Repos(self.tmp)
        ws = repos.merge_queue_checkout()
        maps = write_map(ws, repos.main[-3])
        result = self.run_helper("deepen", {
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_EVENT_PATH": self.payload(merge_group()),
            "YORIWAKE_MAP_DIR": str(maps),
        }, cwd=ws)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), {"history-ready": "true"})

    def queued_flags(self, github, payload=None):
        self.out.write_text("")
        (self.state / "trusted.tsv").write_text(f"test-7f007aca\t{'ab' * 32}\n")
        result = self.run_helper("flags", {
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_EVENT_PATH": self.payload(payload or merge_group()),
            "GITHUB_API_URL": f"http://127.0.0.1:{github.port}",
            "GITHUB_REPOSITORY": "o/r",
            "YORIWAKE_TOKEN": "secret-token",
            "YORIWAKE_MAP_RESTORED": "true",
            "YORIWAKE_HISTORY_READY": "true",
            "YORIWAKE_TASKS": "test",
            "YORIWAKE_TRUSTED_LIST": str(self.state / "trusted.tsv"),
            "YORIWAKE_TRUSTED_OUTCOME": "success",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.outputs(), result.stdout

    def test_flags_reads_the_labels_of_the_queued_pull_request(self):
        github = FakeGitHub()
        self.addCleanup(github.close)
        for labels, full_run in (([], False), (["yoriwake:full-run"], True)):
            github.labels = {"12": labels}
            outputs, _ = self.queued_flags(github)
            self.assertEqual(outputs["kind"], "select")
            self.assertIn("-Pyoriwake.base=origin/main", outputs["flags"])
            self.assertEqual("-Pyoriwake.fullRun" in outputs["flags"], full_run)
            self.assertEqual(github.requests[-1], ("/repos/o/r/pulls/12", "Bearer secret-token"))

    def test_flags_records_when_the_queued_pull_request_s_labels_cannot_be_read(self):
        github = FakeGitHub()
        self.addCleanup(github.close)
        path = "/repos/o/r/pulls/12"
        for answer, why in ((403, "pull-requests: read"), (404, "pull-requests: read"),
                            ((403, "API rate limit exceeded", {}), "rate limit"),
                            (500, "HTTP 500"), ((200, "no labels here", {}), "labels")):
            github.status = {path: answer}
            outputs, printed = self.queued_flags(github)
            self.assertEqual((outputs["kind"], outputs["flags"]), ("record", " ".join(OFF)), answer)
            self.assertIn(why, printed)
        nameless = merge_group()
        nameless["merge_group"]["head_ref"] = "refs/heads/elsewhere"
        outputs, printed = self.queued_flags(github, nameless)
        self.assertEqual(outputs["kind"], "record")
        self.assertIn("names no pull request", printed)

    def test_an_answer_cut_short_or_without_a_list_of_labels_leaves_them_unread(self):
        answers = ({"labels": None}, {"labels": [{}]}, http.client.IncompleteRead(b""))
        for answer in answers:
            with mock.patch.object(ya.GitHub, "json", side_effect=[answer]):
                with self.assertRaises(ya.LabelsUnread, msg=str(answer)):
                    ya.read_queued_labels(merge_group())

    def test_the_flags_step_is_given_the_token_the_labels_are_read_with(self):
        self.assertIn("        YORIWAKE_TOKEN: ${{ inputs.github-token }}", action_step("flags"))

    def test_summary_writes_the_step_summary_and_lists_staged_observations(self):
        maps = self.tmp / "maps"
        place(maps, "test-7f007aca", {"run": FIXTURES / "observed"})
        (self.state / "warnings").write_text("the restore step failed\n")
        summary = self.tmp / "summary.md"
        result = self.run_helper("summary", {
            "GITHUB_STEP_SUMMARY": str(summary),
            "YORIWAKE_MAP_DIR": str(maps),
            "YORIWAKE_STARTED": str(int(time.time()) - 60),
            "YORIWAKE_KIND": "observe",
            "YORIWAKE_FLAGS": "-Pyoriwake.observe",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        text = summary.read_text()
        self.assertIn("the restore step failed", text)
        self.assertIn("would-be miss", text)
        self.assertEqual(self.outputs()["observations"], "true")
        self.assertTrue((self.state / "observation" / "test" / "observation.json").is_file())

    def test_summary_shows_the_age_the_deepen_step_left(self):
        (self.state / "map-age").write_text("The restored map was recorded at commit `abc`.\n")
        result = self.run_helper("summary", {"YORIWAKE_MAP_DIR": str(self.tmp / "maps")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\nThe restored map was recorded at commit `abc`.\n", result.stdout)

    def test_flags_are_chosen_when_the_digests_cannot_be_noted(self):
        (self.state / "digests-before.tsv").mkdir()
        outputs, stdout = self.nightly_flags("schedule", {}, YORIWAKE_ISOLATED_CAPTURE="nightly")
        self.assertEqual((outputs["save"], outputs["nightly"]), ("true", "true"))
        self.assertIn("could not be noted", stdout)

    def test_summary_without_a_start_time_reads_nothing_as_this_run_s(self):
        maps = self.tmp / "maps"
        place(maps, "test-7f007aca", {"run": FIXTURES / "narrowed"})
        summary = self.tmp / "summary.md"
        result = self.run_helper("summary", {
            "GITHUB_STEP_SUMMARY": str(summary),
            "YORIWAKE_MAP_DIR": str(maps),
            "YORIWAKE_STARTED": "",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("did not run", summary.read_text())

    @staticmethod
    def tree(root):
        return {path.relative_to(root).as_posix(): path.read_bytes()
                for path in sorted(root.rglob("*")) if path.is_file()}

    def test_the_save_sees_no_raw_records_or_selection_record_and_the_job_gets_them_back(self):
        maps = self.tmp / "maps"
        place(maps, "test-7f007aca", {"coverage.tsv": "map", "selection.tsv": "left out",
                                      "map-digest": "sha256 " + "ab" * 32})
        place(maps, "test-7f007aca/raw", {"r1.tsv": "record", "r2.tsv": "record"})
        # A `raw/` below a task's own directory is part of the map.
        place(maps, "test-7f007aca/loaded/raw", {"kept.tsv": "loaded"})
        place(maps, "functionalTest-0a1b2c3d", {"coverage.tsv": "map"})
        before = self.tree(maps)
        env = {"YORIWAKE_MAP_DIR": str(maps)}

        stashed = self.run_helper("stash", env)
        self.assertEqual(stashed.returncode, 0, stashed.stderr)
        self.assertEqual(sorted(self.tree(maps)), [
            "functionalTest-0a1b2c3d/coverage.tsv",
            "test-7f007aca/coverage.tsv",
            "test-7f007aca/loaded/raw/kept.tsv",
            "test-7f007aca/map-digest",
        ])

        unstashed = self.run_helper("unstash", env)
        self.assertEqual(unstashed.returncode, 0, unstashed.stderr)
        self.assertEqual(self.tree(maps), before)

    def test_stash_and_unstash_move_the_same_files_of_a_maven_execution_s_map(self):
        maps = self.tmp / ".yoriwake" / "yoriwake"
        execution = "dev.demo-demo-maven-surefire-plugin-default-test-1a2b3c4d"
        place(maps, execution, {"coverage.tsv": "map", "selection.tsv": "left out"})
        place(maps, f"{execution}/raw", {"r1.tsv": "record"})
        before = self.tree(maps)
        env = {"YORIWAKE_MAP_DIR": str(maps)}
        self.assertEqual(self.run_helper("stash", env).returncode, 0)
        self.assertEqual(sorted(self.tree(maps)), [f"{execution}/coverage.tsv"])
        self.assertEqual(self.run_helper("unstash", env).returncode, 0)
        self.assertEqual(self.tree(maps), before)

    def test_stash_and_unstash_leave_a_map_without_either_as_it_is(self):
        maps = self.tmp / "maps"
        place(maps, "test-7f007aca", {"coverage.tsv": "map"})
        before = self.tree(maps)
        for command in ("stash", "unstash"):
            result = self.run_helper(command, {"YORIWAKE_MAP_DIR": str(maps)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.tree(maps), before, command)

    def test_stash_and_unstash_without_a_map_directory_do_nothing(self):
        maps = self.tmp / "absent"
        for command in ("stash", "unstash"):
            result = self.run_helper(command, {"YORIWAKE_MAP_DIR": str(maps)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(maps.exists(), command)


REPO_ID = "4242"
DEFAULT_SHA = "d" * 40
KEY_SHA = "c" * 40
KEY = "yoriwake-Linux-ci-test--map7-" + KEY_SHA
NAME = "yoriwake-maps-" + hashlib.sha256(KEY.encode()).hexdigest()[:32]
DIGEST = "ab" * 32


def zipped(text, member="trusted.tsv"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(member, text)
    return buffer.getvalue()


class FakeGitHub:
    """The REST endpoints `trusted` calls, with every request it received recorded.

    An artifact's zip answers with a redirect to a storage URL on the same server, as GitHub
    redirects to pre-signed storage.
    """

    def __init__(self):
        self.artifacts = []
        self.runs = {}
        self.compare = {}  # head_sha -> status, compared against DEFAULT_SHA
        self.zips = {}
        self.labels = {}  # pull request number -> label names
        self.status = {}  # path prefix -> status, or (status, message, headers), to answer instead
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append((self.path, self.headers.get("Authorization")))
                for prefix, answer in fake.status.items():
                    if self.path.startswith(prefix):
                        code, message, headers = (answer if isinstance(answer, tuple)
                                                  else (answer, "no", {}))
                        return self.answer(code, {"message": message}, headers)
                path, _, query = self.path.partition("?")
                parts = path.strip("/").split("/")
                asked = dict(urllib.parse.parse_qsl(query))
                if path == "/repos/o/r/actions/runs":
                    fields = {"branch": "head_branch", "event": "event", "head_sha": "head_sha"}
                    runs = [run for run in fake.runs.values()
                            if all(run[field] == asked[param]
                                   for param, field in fields.items() if param in asked)]
                    return self.answer(200, {"total_count": len(runs), "workflow_runs": runs})
                if path.startswith("/repos/o/r/actions/runs/") and parts[-1] == "artifacts":
                    found = [a for a in fake.artifacts if str(a["workflow_run"]["id"]) == parts[5]
                             and a["name"] == asked.get("name", a["name"])]
                    return self.answer(200, {"total_count": len(found), "artifacts": found})
                if parts[:4] == ["repos", "o", "r", "actions"] and parts[4] == "runs":
                    run = fake.runs.get(parts[5])
                    return self.answer(200 if run else 404, run or {})
                if parts[:4] == ["repos", "o", "r", "pulls"] and parts[4] in fake.labels:
                    return self.answer(200, {"labels": [{"name": n} for n in fake.labels[parts[4]]]})
                if path.startswith("/repos/o/r/git/ref/heads/"):
                    return self.answer(200, {"object": {"sha": DEFAULT_SHA, "type": "commit"}})
                if parts[:4] == ["repos", "o", "r", "compare"]:
                    base, _, head = parts[4].partition("...")
                    status = fake.compare.get(base) if head == DEFAULT_SHA else None
                    return self.answer(200 if status else 404, {"status": status})
                if parts[:4] == ["repos", "o", "r", "actions"] and parts[-1] == "zip":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{fake.port}/storage/{parts[5]}")
                    self.end_headers()
                    return None
                if parts[0] == "storage" and parts[1] in fake.zips:
                    body = fake.zips[parts[1]]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return None
                return self.answer(404, {})

            def answer(self, code, data, headers=None):
                body = json.dumps(data).encode()
                self.send_response(code)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def upload(self, artifact_id, *, event="push", branch="main", repo_id=REPO_ID, sha=None,
               created="2026-10-01T00:00:00Z", text=f"test-7f007aca\t{DIGEST}\n", status=None,
               name=NAME):
        """An artifact of its own run of the given event, branch and repository, at the restored
        key's commit unless `sha` names another; newest added last."""
        sha = sha or KEY_SHA
        run_id = str(9000 + artifact_id)
        self.artifacts.insert(0, {
            "id": artifact_id, "name": name, "expired": False, "created_at": created,
            "workflow_run": {"id": int(run_id), "repository_id": int(REPO_ID),
                             "head_repository_id": int(repo_id), "head_branch": branch,
                             "head_sha": sha},
        })
        self.runs[run_id] = {"id": int(run_id), "event": event, "head_branch": branch,
                             "head_sha": sha, "head_repository_id": int(repo_id),
                             "created_at": created}
        self.compare[sha] = status or "ahead"
        self.zips[str(artifact_id)] = zipped(text) if isinstance(text, str) else text

    def paths(self, fragment):
        return [path for path, _ in self.requests if fragment in path]


class Trusted(unittest.TestCase):
    """The trusted-map list a pull request passes, from GitHub's own record of who uploaded it."""

    def setUp(self):
        self.github = FakeGitHub()
        self.addCleanup(self.github.close)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.list = self.tmp / "trusted.tsv"
        self.list.write_text("left over\tfrom before\n")
        self.out = self.tmp / "output"
        self.out.write_text("")

    def trusted(self, event="pull_request", payload=None, matched_key=KEY, **env):
        events = self.tmp / "event.json"
        events.write_text(json.dumps(payload if payload is not None else {
            "pull_request": {"base": {"ref": "main"}},
            "repository": {"default_branch": "main", "id": int(REPO_ID)},
        }))
        full = {
            **BASE_ENV,
            "GITHUB_OUTPUT": str(self.out),
            "GITHUB_EVENT_NAME": event,
            "GITHUB_EVENT_PATH": str(events),
            "GITHUB_API_URL": f"http://127.0.0.1:{self.github.port}",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REPOSITORY_ID": REPO_ID,
            "GITHUB_RUN_ID": "1",
            "GITHUB_REF_NAME": "refs/pull/7/merge",
            "YORIWAKE_STATE": str(self.tmp),
            "YORIWAKE_TRUSTED_LIST": str(self.list),
            "YORIWAKE_MATCHED_KEY": matched_key,
            "YORIWAKE_TOKEN": "secret-token",
            **env,
        }
        result = subprocess.run([sys.executable, str(Path(ya.__file__)), "trusted"], env=full,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def listed(self):
        return self.list.read_text()

    def test_a_default_branch_push_s_artifact_is_the_list(self):
        self.github.upload(1)
        self.trusted()
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")

    def test_a_pull_request_run_s_artifact_of_the_same_name_is_skipped(self):
        self.github.upload(1, event="pull_request")
        out = self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertIn("::warning", out)
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_fork_s_branch_named_like_the_default_is_filtered_without_asking_for_its_files(self):
        self.github.upload(1, repo_id="777")
        self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.paths("/artifacts"), [])

    def test_a_tag_named_like_the_default_branch_at_a_commit_off_it_is_skipped(self):
        self.github.upload(1, status="diverged")
        self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(len(self.github.paths("/compare/")), 1)

    def test_a_push_at_a_commit_the_default_branch_does_not_contain_is_skipped(self):
        self.github.upload(1, status="behind")
        self.trusted()
        self.assertEqual(self.listed(), "")

    def test_a_commit_the_default_branch_points_at_is_contained(self):
        self.github.upload(1, status="identical")
        self.trusted()
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")

    def test_the_default_branch_is_compared_by_its_commit_never_by_a_name_a_tag_could_share(self):
        self.github.upload(1)
        self.trusted()
        self.assertEqual(self.github.paths("/compare/"),
                         [f"/repos/o/r/compare/{KEY_SHA}...{DEFAULT_SHA}?per_page=1"])

    def test_an_artifact_that_names_another_commit_than_its_run_is_not_downloaded(self):
        self.github.upload(1)
        self.github.artifacts[0]["workflow_run"]["head_sha"] = "e" * 40
        self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_run_at_another_commit_than_the_restored_key_s_is_not_asked_for_its_files(self):
        self.github.upload(1, sha="e" * 40)
        self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.paths("/artifacts"), [])

    def test_the_runs_are_found_by_branch_event_and_the_restored_key_s_commit(self):
        self.github.upload(1)
        self.trusted()
        self.assertEqual(self.github.paths("/actions/runs?"), [
            f"/repos/o/r/actions/runs?branch=main&event={event}&head_sha={KEY_SHA}&per_page=100"
            for event in ("push", "schedule")])

    def test_a_schedule_run_s_artifact_is_the_list(self):
        self.github.upload(1, event="schedule")
        self.trusted()
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")

    def test_an_expired_artifact_is_not_downloaded(self):
        self.github.upload(1)
        self.github.artifacts[0]["expired"] = True
        self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_key_that_names_no_commit_asks_nothing(self):
        self.github.upload(1)
        out = self.trusted(matched_key=KEY[:-40] + "crafted")
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.requests, [])
        self.assertIn("::warning", out)

    def test_a_failing_compare_skips_that_candidate(self):
        self.github.upload(1)
        self.github.status["/repos/o/r/compare/"] = 500
        self.trusted()
        self.assertEqual(self.listed(), "")

    def test_a_dispatched_run_s_artifact_is_skipped_on_a_pull_request(self):
        self.github.upload(1, event="workflow_dispatch")
        self.trusted()
        self.assertEqual(self.listed(), "")

    def test_the_newest_trusted_candidate_wins_over_newer_untrusted_ones(self):
        self.github.upload(1, created="2026-10-01T00:00:00Z", text=f"older\t{DIGEST}\n")
        self.github.upload(2, created="2026-10-02T00:00:00Z", text=f"newest\t{'cd' * 32}\n")
        self.github.upload(3, event="pull_request", created="2026-10-03T00:00:00Z")
        self.github.upload(4, repo_id="777", created="2026-10-04T00:00:00Z")
        self.trusted()
        self.assertEqual(self.listed(), f"newest\t{'cd' * 32}\n")

    def test_uploads_under_the_trusted_name_by_other_runs_cannot_hide_the_trusted_one(self):
        self.github.upload(1, created="2026-09-01T00:00:00Z")
        for n in range(2, 152):
            self.github.upload(n, event="pull_request", repo_id="777",
                               created=f"2026-10-01T00:00:{n % 60:02d}Z")
        self.trusted()
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")
        self.assertEqual(self.github.paths("/artifacts?"),
                         [f"/repos/o/r/actions/runs/9001/artifacts?name={NAME}&per_page=100"])

    def test_runs_without_the_artifact_are_looked_at_up_to_the_cap(self):
        for n in range(1, 9):
            self.github.upload(n, name="something-else", created=f"2026-10-01T00:00:0{n}Z")
        out = self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertEqual(len(self.github.paths("/artifacts?")), ya.LOOKUP_CAP)
        self.assertEqual(len(self.github.paths("/compare/")), 1)
        self.assertIn(f"stopped after {ya.LOOKUP_CAP} of 8", out)
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_nightly_map_s_run_is_asked_for_however_many_ran_at_its_commit_since(self):
        key = f"yoriwake-Linux-ci-test--map7-nightly-9001-{KEY_SHA}"
        name = ya.artifact_name(key)
        self.github.upload(1, event="schedule", name=name)
        for n in range(2, 12):
            self.github.upload(n, event="schedule", name="something-else")
        self.trusted(matched_key=key)
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")
        self.assertEqual(len(self.github.paths("/artifacts?")), 1)

    def test_the_run_a_nightly_key_names_is_trusted_only_as_the_default_branch_s(self):
        key = f"yoriwake-Linux-ci-test--map7-nightly-9001-{KEY_SHA}"
        for field in ({"event": "pull_request"}, {"branch": "feature"}, {"repo_id": "777"},
                      {"sha": "d" * 40}, {"status": "diverged"}):
            self.github.upload(1, **{"event": "schedule", "name": ya.artifact_name(key), **field})
            self.trusted(matched_key=key)
            self.assertEqual(self.listed(), "", field)
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_token_without_actions_read_leaves_the_list_empty_and_names_the_permission(self):
        self.github.upload(1)
        self.github.status["/repos/o/r/actions/runs"] = 403
        out = self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertIn("actions: read", out)

    def test_a_rate_limit_is_named_as_one_not_as_a_missing_permission(self):
        for answer in ((403, "API rate limit exceeded", {"x-ratelimit-remaining": "0"}),
                       (403, "You have exceeded a secondary rate limit.", {}),
                       (429, "Too many requests", {})):
            self.github.status["/repos/o/r/actions/"] = answer
            out = self.trusted()
            self.assertEqual(self.listed(), "", answer)
            self.assertIn("rate limit", out, answer)
            self.assertNotIn("actions: read", out, answer)

    def test_no_artifact_leaves_the_list_empty_and_warns(self):
        out = self.trusted()
        self.assertEqual(self.listed(), "")
        self.assertIn("::warning", out)

    def test_no_matched_key_leaves_the_list_empty_without_a_request(self):
        self.github.upload(1)
        self.trusted(matched_key="")
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.requests, [])

    def test_an_artifact_named_for_another_key_is_not_this_entry_s(self):
        self.github.upload(1)
        self.trusted(matched_key=KEY.replace("-test-", "-other-"))
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.paths("/zip"), [])

    def test_a_malformed_zip_leaves_the_list_empty(self):
        self.github.upload(1, text=b"not a zip at all")
        self.trusted()
        self.assertEqual(self.listed(), "")

    def test_malformed_lines_in_the_artifact_are_dropped(self):
        self.github.upload(1, text=f"good\t{DIGEST}\nbad\tnot-hex\n\tno-name\nextra\t{DIGEST}\tx\n")
        self.trusted()
        self.assertEqual(self.listed(), f"good\t{DIGEST}\n")

    def test_the_token_goes_to_the_api_and_never_to_the_storage_redirect(self):
        self.github.upload(1)
        self.trusted()
        sent = dict(self.github.requests)
        self.assertEqual(sent["/repos/o/r/actions/artifacts/1/zip"], "Bearer secret-token")
        self.assertIsNone(sent["/storage/1"])
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")

    def test_a_merge_queue_run_lists_the_default_branch_s_artifact(self):
        self.github.upload(1)
        self.trusted(event="merge_group", payload=merge_group())
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")

    def test_a_merge_queue_run_s_own_upload_is_never_the_list(self):
        self.github.upload(1, event="merge_group", branch=f"gh-readonly-queue/main/pr-12-{'b' * 40}")
        self.trusted(event="merge_group", payload=merge_group())
        self.assertEqual(self.listed(), "")

    def test_an_event_that_does_not_select_writes_an_empty_list_and_asks_nothing(self):
        self.github.upload(1)
        self.trusted(event="push", payload={"ref": "refs/heads/main"})
        self.assertEqual(self.listed(), "")
        self.assertEqual(self.github.requests, [])

    def test_the_default_branch_input_names_the_trusted_branch(self):
        self.github.upload(1, branch="trunk")
        self.github.upload(2, branch="main", created="2026-10-02T00:00:00Z")
        self.trusted(YORIWAKE_DEFAULT_BRANCH="trunk")
        self.assertEqual(self.listed(), f"test-7f007aca\t{DIGEST}\n")
        self.assertEqual(self.github.paths("/git/ref/"), ["/repos/o/r/git/ref/heads/trunk"])
        self.assertEqual(self.github.paths("/zip"), ["/repos/o/r/actions/artifacts/1/zip"])

    def test_a_dispatched_test_trusts_only_its_own_run_s_upload(self):
        self.github.upload(1, event="workflow_dispatch", created="2026-10-01T00:00:00Z",
                           text=f"own\t{DIGEST}\n")
        self.github.upload(2, event="workflow_dispatch", created="2026-10-02T00:00:00Z")
        self.github.upload(3, event="push", created="2026-10-03T00:00:00Z")
        self.trusted(event="workflow_dispatch", GITHUB_RUN_ID="9001", GITHUB_REF_NAME="main",
                     YORIWAKE_EVENT_NAME="pull_request")
        self.assertEqual(self.listed(), f"own\t{DIGEST}\n")


class Digests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.maps = self.tmp / "maps"
        self.out = self.tmp / "output"
        self.out.write_text("")

    def digests(self, key=KEY):
        result = subprocess.run(
            [sys.executable, str(Path(ya.__file__)), "digests"],
            env={**BASE_ENV, "GITHUB_OUTPUT": str(self.out),
                 "YORIWAKE_STATE": str(self.tmp / "state"), "YORIWAKE_MAP_DIR": str(self.maps),
                 "YORIWAKE_CACHE_KEY": key},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in self.out.read_text().splitlines() if line)

    def test_every_map_s_digest_is_staged_under_the_name_the_key_gives(self):
        place(self.maps, "test-7f007aca", {"map-digest": f"sha256 {DIGEST}\n"})
        place(self.maps, "integrationTest-0badf00d", {"map-digest": f"sha256 {'cd' * 32}\n"})
        place(self.maps, "unfinished-11111111", {"coverage.tsv": ""})
        place(self.maps, "garbled-22222222", {"map-digest": "md5 abc\n"})
        outputs = self.digests()
        self.assertEqual(outputs["artifact-name"], NAME)
        self.assertEqual(outputs["count"], "2")
        self.assertEqual((Path(outputs["path"]) / "trusted.tsv").read_text(),
                         f"integrationTest-0badf00d\t{'cd' * 32}\ntest-7f007aca\t{DIGEST}\n")

    def test_a_maven_execution_s_map_is_listed_by_its_directory(self):
        place(self.maps, "dev.demo-demo-maven-surefire-plugin-default-test-1a2b3c4d",
              {"map-digest": f"sha256 {DIGEST}\n"})
        place(self.maps, "dev.demo-demo-maven-failsafe-plugin-it-5e6f7a8b",
              {"map-digest": f"sha256 {'cd' * 32}\n"})
        outputs = self.digests()
        self.assertEqual((Path(outputs["path"]) / "trusted.tsv").read_text(),
                         f"dev.demo-demo-maven-failsafe-plugin-it-5e6f7a8b\t{'cd' * 32}\n"
                         f"dev.demo-demo-maven-surefire-plugin-default-test-1a2b3c4d\t{DIGEST}\n")

    def test_no_digest_stages_nothing(self):
        place(self.maps, "test-7f007aca", {"coverage.tsv": ""})
        self.assertEqual(self.digests()["count"], "0")

    def test_what_digests_stages_is_what_trusted_reads(self):
        place(self.maps, "test-7f007aca", {"map-digest": f"sha256 {DIGEST}\n"})
        staged = (Path(self.digests()["path"]) / "trusted.tsv").read_text()
        self.assertEqual(ya.parse_trusted_list(staged), [f"test-7f007aca\t{DIGEST}"])


def action_step(step_id):
    """One step of action.yml, as its lines, from `- id: <step_id>` to the next step."""
    lines = (Path(__file__).resolve().parent.parent / "action.yml").read_text().splitlines()
    start = lines.index(f"    - id: {step_id}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("    - ")),
               len(lines))
    return lines[start:end]


class UploadConditions(unittest.TestCase):
    """The digests are uploaded exactly when the save wrote an entry: never on an exact-key hit,
    whose save writes nothing, and also when the tests failed."""

    def condition(self, step_id):
        return next(line for line in action_step(step_id) if line.strip().startswith("if:"))

    def test_the_digests_follow_a_save_that_wrote(self):
        condition = self.condition("digests")
        self.assertIn("!cancelled()", condition)
        self.assertIn("steps.save.outcome == 'success'", condition)
        self.assertIn("steps.restore.outputs.cache-hit != 'true'", condition)
        self.assertNotIn("success()", condition)

    def test_the_save_follows_the_head_check(self):
        self.assertIn("steps.save-check.outputs.save == 'true'", self.condition("save"))

    def test_the_upload_never_overwrites(self):
        upload = action_step("upload-digests")
        self.assertIn("steps.digests.outputs.count", self.condition("upload-digests"))
        self.assertFalse(any("overwrite" in line for line in upload))
        self.assertTrue(any("continue-on-error: true" in line for line in upload))

    def test_the_upload_keeps_the_digests_for_the_retention_days_input(self):
        self.assertIn("        retention-days: ${{ inputs.retention-days }}",
                      action_step("upload-digests"))
        lines = (Path(__file__).resolve().parent.parent / "action.yml").read_text().splitlines()
        at = lines.index("  retention-days:")
        default = next(line for line in lines[at:] if line.strip().startswith("default:"))
        self.assertEqual(default.strip(), "default: '90'")


@unittest.skipUnless(BASH, "bash is not installed")
class SaveCheck(unittest.TestCase):
    """The step before the save, run as the action runs it: a nightly map is saved only when it was
    recorded in isolation and written whole."""

    ISOLATED = " ".join([*OFF, "-Pyoriwake.isolatedCapture"])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.maps, self.state = self.tmp / "maps", self.tmp / "state"
        self.state.mkdir()
        write_script(self.tmp / "step.sh", step_script("save-check"))
        git(self.tmp, "init", "-q")
        git(self.tmp, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
            "commit", "-q", "--allow-empty", "-m", "c")
        self.before()

    def before(self, *tasks):
        ya.write_list(self.state / "digests-before.tsv", [f"{task}\t{DIGEST}" for task in tasks])

    def map(self, task, written=True, commit=None):
        """A map with a digest, one this run wrote unless `written` is false."""
        place(self.maps, task, {"map-digest": f"sha256 {DIGEST}\n",
                                "capture-commit": (commit or git(self.tmp, "rev-parse", "HEAD")) + "\n"})
        if not written:
            os.utime(self.maps / task / "map-digest", (1, 1))

    def saves(self, nightly="true", flags=ISOLATED, **environment):
        out = self.tmp / "output"
        out.write_text("")
        result = subprocess.run(
            [BASH, "-e", str(self.tmp / "step.sh")], cwd=self.tmp, capture_output=True, text=True,
            env={**BASE_ENV, "GITHUB_OUTPUT": str(out), "PYTHON": sys.executable, "NIGHTLY": nightly,
                 "GITHUB_ACTION_PATH": str(Path(ya.__file__).resolve().parent.parent),
                 "GITHUB_SHA": git(self.tmp, "rev-parse", "HEAD"), "YORIWAKE_STATE": str(self.state),
                 "YORIWAKE_MAP_DIR": str(self.maps), "YORIWAKE_FLAGS": flags,
                 "YORIWAKE_STARTED": "1000", **environment})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stdout = result.stdout
        saved = out.read_text() == "save=true\n"
        self.assertEqual("::warning" in result.stdout, not saved)
        return saved

    def test_a_first_recording_with_a_digest_is_saved(self):
        self.map("test-7f007aca")
        self.assertTrue(self.saves())
        self.assertTrue(self.saves(flags=self.ISOLATED.replace("-P", "-D")))

    def test_a_map_that_lost_its_digest_stops_the_save(self):
        self.before("test-7f007aca", "it-0badf00d")
        self.map("test-7f007aca")
        place(self.maps, "it-0badf00d", {"coverage.tsv": ""})
        self.assertFalse(self.saves())
        self.assertIn("the map of it was not written whole", self.stdout)
        shutil.rmtree(self.maps)
        self.assertFalse(self.saves())

    def test_no_map_with_a_digest_is_not_saved(self):
        self.assertFalse(self.saves())
        place(self.maps, "test-7f007aca", {"coverage.tsv": ""})
        self.assertFalse(self.saves())

    def test_restored_maps_this_run_did_not_write_are_not_saved(self):
        self.before("test-7f007aca")
        self.map("test-7f007aca", written=False)
        self.assertFalse(self.saves())
        self.assertIn("no test task recorded a whole map", self.stdout)
        self.map("it-0badf00d")
        self.assertTrue(self.saves())

    def test_a_rewritten_digest_of_an_older_recording_is_not_saved(self):
        self.before("test-7f007aca")
        self.map("test-7f007aca", commit="0" * 40)
        self.assertFalse(self.saves())
        self.assertIn("no test task recorded a whole map", self.stdout)

    def test_a_restored_map_without_a_digest_does_not_stop_the_save(self):
        place(self.maps, "it-0badf00d", {"coverage.tsv": ""})
        self.map("test-7f007aca")
        self.assertTrue(self.saves())

    def test_a_missing_or_unreadable_note_stops_the_save(self):
        self.map("test-7f007aca")
        (self.state / "digests-before.tsv").write_bytes(b"\xff\xfe")
        self.assertFalse(self.saves())
        (self.state / "digests-before.tsv").unlink()
        self.assertFalse(self.saves())
        self.assertFalse(self.saves(YORIWAKE_STATE=""))

    def test_a_build_that_was_not_asked_for_isolation_is_not_saved(self):
        self.map("test-7f007aca")
        self.assertFalse(self.saves(flags=" ".join(OFF)))
        self.assertIn("did not record in isolation", self.stdout)

    def test_another_run_is_saved_whatever_its_maps(self):
        for nightly in ("", "false"):
            self.assertTrue(self.saves(nightly=nightly, flags="", PYTHON="/nowhere/python"))

    def test_another_commit_checked_out_is_not_saved(self):
        self.map("test-7f007aca")
        self.assertFalse(self.saves(GITHUB_SHA="0" * 40))

    def test_the_steps_are_given_what_the_nightly_option_reads(self):
        setup = "${{ steps.setup.outputs.%s }}"
        isolated = "${{ inputs.isolated-capture }}"
        for step, wanted in {
            "setup": {"INPUT_ISOLATED_CAPTURE": isolated},
            "deepen": {"YORIWAKE_ISOLATED_CAPTURE": isolated,
                       "YORIWAKE_DEFAULT_BRANCH": "${{ inputs.default-branch }}"},
            "flags": {"YORIWAKE_ISOLATED_CAPTURE": isolated, "YORIWAKE_MAP_DIR": setup % "map-dir"},
            "save-check": {"PYTHON": setup % "python", "YORIWAKE_STATE": setup % "state",
                           "YORIWAKE_MAP_DIR": setup % "map-dir", "YORIWAKE_STARTED": setup % "started",
                           "NIGHTLY": "${{ steps.flags.outputs.nightly }}",
                           "YORIWAKE_FLAGS": "${{ steps.build.outputs.flags || steps.flags.outputs.flags }}"},
        }.items():
            for name, value in wanted.items():
                self.assertIn(f"        {name}: {value}", action_step(step), step)


class CachedPaths(unittest.TestCase):
    """What the cache holds. `selection.tsv` leaves tests out of a complement run and no digest
    covers it, so it never comes from a cache. Restore and save name the same paths, unchanged,
    or a saved entry is never restored: the path list sets an entry's version."""

    @staticmethod
    def paths(lines):
        start = next(i for i, line in enumerate(lines) if line.strip() == "path: |") + 1
        return [line.strip() for line in lines[start:start + 3]]

    def test_restore_and_save_keep_the_path_list_every_entry_was_saved_under(self):
        restore = self.paths(action_step("restore"))
        self.assertEqual(restore, [
            "${{ steps.setup.outputs.map-dir }}",
            "!${{ steps.setup.outputs.map-dir }}/*/raw",
            "!${{ steps.setup.outputs.map-dir }}/*/selection.tsv",
        ])
        self.assertEqual(self.paths(action_step("save")), restore)

    def test_the_save_runs_between_moving_both_aside_and_back(self):
        lines = (Path(__file__).resolve().parent.parent / "action.yml").read_text().splitlines()
        order = [line.strip()[len("- id: "):] for line in lines
                 if line.strip().startswith("- id: ")]
        at = order.index("save")
        self.assertEqual(order[at - 2:at + 2], ["save-check", "stash", "save", "unstash"])
        condition = UploadConditions().condition
        save_if = condition("save")
        self.assertEqual(condition("stash"), save_if)
        self.assertNotIn("stash", save_if)
        unstash_if = condition("unstash")
        self.assertIn("always() && steps.stash.outcome != 'skipped'", unstash_if)
        for step in ("stash", "unstash"):
            self.assertIn("      continue-on-error: true", action_step(step))

    def test_a_restored_selection_record_is_removed_before_the_run(self):
        # The path list does not filter what a restore extracts, so an entry can still carry one.
        step = action_step("clear")
        at = next(i for i, line in enumerate(step) if line.strip().startswith("rm -f"))
        end = next(i for i in range(at, len(step)) if not step[i].endswith("\\"))
        self.assertIn('"$MAP_DIR"/*/selection.tsv', " ".join(step[at:end + 1]))

    def test_the_test_workflow_plants_and_reads_entries_under_the_action_s_paths(self):
        lines = (Path(__file__).resolve().parent.parent / ".github" / "workflows"
                 / "test.yml").read_text().splitlines()
        steps = [i for i, line in enumerate(lines)
                 if "actions/cache/save@" in line or "actions/cache/restore@" in line]
        self.assertTrue(steps)
        for at in steps:
            self.assertIn(self.paths(lines[at:]), [
                [maps, f"!{maps}/*/raw", f"!{maps}/*/selection.tsv"]
                for maps in ("fixture/.gradle/yoriwake", "fixture/.yoriwake/yoriwake")
            ])


class CentralMirror(unittest.TestCase):
    """The test workflow's builds ask a mirror of Maven Central; the action users run does not."""

    ROOT = Path(__file__).resolve().parent.parent

    def test_every_job_that_builds_installs_the_mirror_before_its_first_build(self):
        text = (self.ROOT / ".github" / "workflows" / "test.yml").read_text()
        jobs = re.split(r"^  (?=[\w-]+:$)", text[text.index("\njobs:"):], flags=re.M)[1:]
        building = [job for job in jobs if "actions/setup-java@" in job]
        self.assertEqual(len(building), 6)
        for job in building:
            steps = re.split(r"^      - ", job, flags=re.M)[1:]
            mirror = next(i for i, step in enumerate(steps)
                          if "selftest.py mirror" in step or "ci.py central-mirror" in step)
            first = next(i for i, step in enumerate(steps)
                         if re.search(r"uses: \./|\./gradlew", step))
            self.assertLess(mirror, first, job.splitlines()[0])

    def test_the_action_does_not_name_the_mirror(self):
        for name in ("action.yml", "scripts/yoriwake_action.py"):
            self.assertNotIn("storage-download", (self.ROOT / name).read_text())

    def test_the_gradle_script_and_the_maven_settings_name_one_url(self):
        spec = importlib.util.spec_from_file_location("selftest", self.ROOT / ".github" / "selftest.py")
        selftest = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(selftest)
        with tempfile.TemporaryDirectory() as home:
            selftest.install_mirror(f"{home}/g", f"{home}/m", answers=lambda: False)
            self.assertEqual(list(Path(home).iterdir()), [])
            selftest.install_mirror(f"{home}/g", f"{home}/m", answers=lambda: True)
            for name in ("g/init.d/central-mirror.init.gradle", "m/settings.xml"):
                self.assertIn(selftest.MIRROR, Path(home, name).read_text())
            self.assertEqual(Path(home, "m/yoriwake-filters/groupId-yoriwake-from-central.txt").read_text(),
                             "io.github.zeuspizza\n")


def write_script(path, text):
    """An executable script with the line endings a shell reads on every platform."""
    path.write_bytes(text.encode())
    path.chmod(0o755)


def step_script(step_id):
    """The `run` block of one of action.yml's steps, as bash receives it."""
    lines = (Path(__file__).resolve().parent.parent / "action.yml").read_text().splitlines()
    start = lines.index(f"    - id: {step_id}")
    body_at = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |") + 1
    body = []
    for line in lines[body_at:]:
        if line.strip() and not line.startswith("        "):
            break
        body.append(line[8:])
    return "\n".join(body) + "\n"


@unittest.skipUnless(BASH, "bash is not installed")
class GradleStepDropsOwnedFlags(unittest.TestCase):
    """Only the build step's bash keeps the user's yoriwake flags off the real Gradle command,
    and it must drop exactly what `owned_flags` names, or a run that records could select."""

    CHOSEN = "-Pyoriwake.select -Pyoriwake.observe=false -Pyoriwake.base=origin/main"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        gradlew = self.tmp / "gradlew"
        write_script(gradlew, '#!/bin/sh\nfor arg in "$@"; do echo "$arg"; done > argv\n')
        self.script = self.tmp / "build-step.sh"
        write_script(self.script, step_script("build"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gradle_argv(self, tasks, gradle_args, outcome="success", **environment):
        self.output = self.tmp / "output"
        self.output.write_text("")
        result = subprocess.run(
            [BASH, "-e", str(self.script)],
            env={**BASE_ENV, "STATE": "", "TASKS": tasks,
                 "GITHUB_OUTPUT": str(self.output), "GRADLE_ARGS": gradle_args,
                 "FLAGS_OUTCOME": outcome, "FLAGS": self.CHOSEN, **environment},
            cwd=self.tmp, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stdout = result.stdout
        return (self.tmp / "argv").read_text().splitlines()

    def test_owned_flags_never_reach_gradle_and_the_run_records(self):
        for tasks, gradle_args in (
            ("test", "-Pyoriwake.select"),
            ("test", "--info -Pyoriwake.base=origin/x"),
            ("test", "-P yoriwake.observe"),
            ("test", "--project-prop yoriwake.complement=true"),
            ("test", "--project-prop=yoriwake.fullRun"),
            ("test -Pyoriwake.complement", ""),
            ("test", "-Dorg.gradle.project.yoriwake.select=true"),
            ("test", "-Pyoriwake.trustedMaps=/tmp/mine.tsv"),
            ("test", "--project-prop yoriwake.trustedMaps=/tmp/mine.tsv"),
        ):
            owned = ya.owned_flags(tasks, gradle_args)
            self.assertTrue(owned, gradle_args)
            kept = [arg for arg in f"{tasks} {gradle_args}".split()
                    if arg not in owned and arg not in ("-P", "--project-prop")]
            self.assertEqual(self.gradle_argv(tasks, gradle_args), [*kept, *OFF], gradle_args)

    def test_flags_that_could_not_be_chosen_turn_selection_off(self):
        for outcome in ("failure", "skipped", ""):
            self.assertEqual(self.gradle_argv("test", "--info", outcome),
                             ["test", "--info", *OFF], outcome)
            self.assertEqual(self.output.read_text(), f"kind=record\nflags={' '.join(OFF)}\n")

    def test_the_chosen_flags_leave_the_outputs_to_the_flag_step(self):
        self.gradle_argv("test", "")
        self.assertEqual(self.output.read_text(), "")

    def test_maven_args_and_maven_s_configuration_do_not_reach_gradle(self):
        (self.tmp / ".mvn").mkdir()
        (self.tmp / ".mvn" / "maven.config").write_text("-Dyoriwake.select\n")
        argv = self.gradle_argv("test", "", INPUT_MAVEN_ARGS="-Dyoriwake.select --batch-mode",
                                MAVEN_ARGS="-Dyoriwake.select")
        self.assertEqual(argv, ["test", *self.CHOSEN.split()])
        self.assertIn("the maven-args input is ignored on gradle", self.stdout)

    def test_near_misses_reach_gradle_with_the_chosen_flags(self):
        for gradle_args in ("-Pyoriwake.selectX", "-Pyoriwake.isolatedCapture",
                            "-Pyoriwake.alwaysRun=a.B", "-P yoriwake.baseline=1"):
            self.assertEqual(ya.owned_flags("test", gradle_args), [], gradle_args)
            self.assertEqual(self.gradle_argv("test", gradle_args),
                             ["test", *gradle_args.split(), *self.CHOSEN.split()], gradle_args)



@unittest.skipUnless(BASH, "bash is not installed")
class MavenBuildStep(unittest.TestCase):
    """On Maven the build step runs the wrapper or `mvn` with user properties, and no yoriwake
    flag the action did not choose reaches Maven from the inputs, MAVEN_ARGS or maven.config."""

    CHOSEN = "-Dyoriwake.select -Dyoriwake.observe=false -Dyoriwake.base=origin/main"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "repo" / "service"
        self.project.mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        recorder = ('#!/bin/sh\necho "$0" > ran\necho "${MAVEN_ARGS-unset}" > maven-args\n'
                    'for arg in "$@"; do echo "$arg"; done > argv\n')
        for path in (self.bin / "mvn", self.project / "mvnw"):
            write_script(path, recorder)
        self.script = self.tmp / "build-step.sh"
        write_script(self.script, step_script("build"))
        self.state = self.tmp / "state"
        self.state.mkdir()

    def build(self, tasks="verify", maven_args="", gradle_args="", outcome="success",
              environment=None):
        self.output = self.tmp / "output"
        self.output.write_text("")
        result = subprocess.run(
            [BASH, "-e", str(self.script)],
            env={**BASE_ENV, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "STATE": str(self.state),
                 "GITHUB_OUTPUT": str(self.output), "TOOL": "maven", "TASKS": tasks, "GRADLE_ARGS": gradle_args,
                 "INPUT_MAVEN_ARGS": maven_args, "FLAGS_OUTCOME": outcome, "FLAGS": self.CHOSEN,
                 **(environment or {})},
            cwd=self.project, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        warnings = self.state / "warnings"
        return ((self.project / "argv").read_text().splitlines(),
                warnings.read_text() if warnings.exists() else "")

    def ran(self):
        return Path((self.project / "ran").read_text().strip()).name

    def test_the_wrapper_runs_with_the_inputs_and_the_chosen_flags(self):
        argv, warnings = self.build(maven_args="--batch-mode -Dyoriwake.version=x")
        self.assertEqual(self.ran(), "mvnw")
        self.assertEqual(argv, ["verify", "--batch-mode", "-Dyoriwake.version=x",
                                *self.CHOSEN.split()])
        self.assertEqual(warnings, "")

    def test_without_a_wrapper_mvn_runs(self):
        (self.project / "mvnw").unlink()
        self.build()
        self.assertEqual(self.ran(), "mvn")

    def test_owned_flags_never_reach_maven_and_the_run_records(self):
        for tasks, maven_args in (
            ("verify", "-Dyoriwake.select"),
            ("verify", "-D yoriwake.base=origin/x"),
            ("verify", "--define yoriwake.trustedMaps=/tmp/mine.tsv"),
            ("verify", "--define=yoriwake.fullRun"),
            ("verify -Dyoriwake.observe=true", ""),
        ):
            owned = ya.owned_flags(tasks, "", maven_args)
            self.assertTrue(owned, maven_args)
            kept = [arg for arg in f"{tasks} {maven_args}".split()
                    if arg not in owned and arg not in ("-D", "--define")]
            argv, warnings = self.build(tasks, maven_args)
            self.assertEqual(argv, [*kept, *MAVEN_OFF], maven_args)
            self.assertIn("records every test", warnings)

    def test_flags_that_could_not_be_chosen_turn_selection_off(self):
        self.assertEqual(self.build(outcome="failure")[0], ["verify", *MAVEN_OFF])

    def test_gradle_args_are_ignored_with_a_warning(self):
        argv, warnings = self.build(gradle_args="--info")
        self.assertEqual(argv, ["verify", *self.CHOSEN.split()])
        self.assertIn("gradle-args input is ignored on maven", warnings)

    def test_an_owned_flag_in_maven_args_the_variable_makes_the_run_record(self):
        argv, warnings = self.build(
            environment={"MAVEN_ARGS": "-B -Dyoriwake.select=true -D yoriwake.observe -T 2"})
        self.assertEqual(argv, ["verify", *MAVEN_OFF])
        self.assertIn("-Dyoriwake.select=true (MAVEN_ARGS)", warnings)
        # Whichever of MAVEN_ARGS and the command line Maven lets win, neither selects.
        self.assertEqual((self.project / "maven-args").read_text().strip(), "-B -T 2")
        self.assertEqual(self.output.read_text(),
                         f"kind=record\nflags={' '.join(MAVEN_OFF)}\n")

    def test_maven_args_without_an_owned_flag_reach_maven_unchanged(self):
        self.build(environment={"MAVEN_ARGS": "-B -Dyoriwake.version=x"})
        self.assertEqual((self.project / "maven-args").read_text().strip(),
                         "-B -Dyoriwake.version=x")
        self.assertEqual(self.output.read_text(), "")

    def test_an_owned_flag_in_the_nearest_maven_config_makes_the_run_record(self):
        mvn = self.tmp / "repo" / ".mvn"
        mvn.mkdir()
        for ending in ("\n", "\r\n"):
            (mvn / "maven.config").write_bytes(f"-B{ending}-Dyoriwake.select{ending}".encode())
            (self.state / "warnings").unlink(missing_ok=True)
            argv, warnings = self.build()
            self.assertEqual(argv, ["verify", *MAVEN_OFF], repr(ending))
            self.assertIn("-Dyoriwake.select (", warnings)
            self.assertIn("maven.config", warnings)

    def test_a_maven_config_beyond_the_nearest_mvn_directory_is_not_read(self):
        (self.tmp / "repo" / ".mvn").mkdir()
        (self.tmp / "repo" / ".mvn" / "maven.config").write_text("-Dyoriwake.select\n")
        (self.project / ".mvn").mkdir()
        self.assertEqual(self.build()[0], ["verify", *self.CHOSEN.split()])

    def test_other_properties_in_the_configuration_change_nothing(self):
        (self.project / ".mvn").mkdir()
        (self.project / ".mvn" / "maven.config").write_text("-Dyoriwake.version=x -T 4\n")
        argv, warnings = self.build(environment={"MAVEN_ARGS": "-Dyoriwake.isolatedCapture"})
        self.assertEqual(argv, ["verify", *self.CHOSEN.split()])
        self.assertEqual(warnings, "")


@unittest.skipUnless(BASH, "bash is not installed")
class ToolStep(unittest.TestCase):
    """The build tool, decided once before every other step."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = self.tmp / "tool-step.sh"
        write_script(self.script, step_script("tool"))

    def tool(self, value, *files):
        project = Path(tempfile.mkdtemp(dir=self.tmp))
        for name in files:
            (project / name).write_text("")
        out = project / "output"
        out.write_text("")
        result = subprocess.run(
            [BASH, "-e", str(self.script)],
            env={**BASE_ENV, "GITHUB_OUTPUT": str(out),
                 "INPUT_BUILD_TOOL": value, "INPUT_WORKING_DIRECTORY": project.name},
            cwd=self.tmp, capture_output=True, text=True,
        )
        return result, out.read_text().strip()

    def test_auto_prefers_gradle_then_maven_then_gradle(self):
        for files, expected in ((("gradlew", "pom.xml"), "gradle"), (("pom.xml",), "maven"),
                                ((), "gradle"), (("mvnw", "pom.xml"), "maven")):
            result, output = self.tool("auto", *files)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output, f"tool={expected}", files)

    def test_a_named_tool_wins_over_the_files(self):
        self.assertEqual(self.tool("maven", "gradlew")[1], "tool=maven")
        self.assertEqual(self.tool("gradle", "pom.xml")[1], "tool=gradle")

    def test_an_unknown_tool_fails_and_names_the_input(self):
        result, output = self.tool("ant", "pom.xml")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("build-tool", result.stdout)
        self.assertEqual(output, "")



@unittest.skipUnless(BASH, "bash is not installed")
class SetupMapDirectory(unittest.TestCase):
    """The map directory the cache steps act on: where the build tool writes its maps."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = self.tmp / "setup-step.sh"
        write_script(self.script, step_script("setup"))
        self.workspace = self.tmp / "workspace"
        (self.workspace / "repo" / "service").mkdir(parents=True)
        (self.tmp / "bin").mkdir()

    def map_dir(self, tool, working_directory, map_dir="", **environment):
        out = self.tmp / "output"
        out.write_text("")
        result = subprocess.run(
            [BASH, "-e", str(self.script)],
            env={**BASE_ENV, "GITHUB_OUTPUT": str(out),
                 "RUNNER_TEMP": str(self.tmp), "GITHUB_ACTION": "yoriwake", "TOOL": tool,
                 "INPUT_KEY": "", "INPUT_MAP_DIR": map_dir,
                 "INPUT_WORKING_DIRECTORY": working_directory, "MAP_FORMAT": "7",
                 "WORKFLOW": "w", "JOB": "j", "OS": "Linux", "SHA": "c0ffee",
                 **environment},
            cwd=self.workspace, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        self.assertEqual(outputs["trusted-list"], f"{outputs['state']}/trusted.tsv")
        self.state = outputs["state"]
        return outputs["map-dir"]

    def test_gradle_keeps_its_maps_under_the_working_directory(self):
        (self.workspace / "repo" / ".mvn").mkdir()
        self.assertEqual(self.map_dir("gradle", "repo/service"), "repo/service/.gradle/yoriwake")
        self.assertEqual(self.map_dir("gradle", "."), ".gradle/yoriwake")

    def test_maven_s_maps_sit_under_the_nearest_mvn_directory(self):
        self.assertEqual(self.map_dir("maven", "repo/service"), "repo/service/.yoriwake/yoriwake")
        self.assertEqual(self.map_dir("maven", "."), ".yoriwake/yoriwake")
        (self.workspace / "repo" / ".mvn").mkdir()
        self.assertEqual(self.map_dir("maven", "repo/service"), "repo/.yoriwake/yoriwake")
        (self.workspace / "repo" / "service" / ".mvn").mkdir()
        self.assertEqual(self.map_dir("maven", "repo/service/"), "repo/service/.yoriwake/yoriwake")

    def test_an_absolute_working_directory_ends_the_search_at_the_file_system_s_root(self):
        service = str(self.workspace / "repo" / "service")
        self.assertEqual(Path(self.map_dir("maven", service)), Path(service, ".yoriwake/yoriwake"))
        (self.workspace / "repo" / ".mvn").mkdir()
        self.assertEqual(Path(self.map_dir("maven", service)),
                         self.workspace / "repo" / ".yoriwake" / "yoriwake")

    def test_the_search_ends_at_a_drive_s_root(self):
        """`D:/` is its own parent for the `dirname` of Git Bash, which the one here stands in for."""
        write_script(self.tmp / "bin" / "dirname",
                     '#!/bin/sh\ncase "$1" in D:/*/*) echo "${1%/*}" ;; *) echo D:/ ;; esac\n')
        self.assertEqual(
            self.map_dir("maven", "D:/a/service",
                         PATH=f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}"),
            "D:/a/service/.yoriwake/yoriwake")

    def test_the_state_s_path_has_forward_slashes_for_the_summary(self):
        self.map_dir("gradle", ".", RUNNER_TEMP="runner\\temp")
        self.assertEqual(self.state, "runner/temp/yoriwake-action/yoriwake")

    def test_the_map_dir_input_wins(self):
        (self.workspace / "repo" / ".mvn").mkdir()
        self.assertEqual(self.map_dir("maven", "repo/service", "elsewhere"), "elsewhere")


@unittest.skipUnless(BASH, "bash is not installed")
class NightlyChain(unittest.TestCase):
    """Runs after one another over one cache: the keys the `setup` step makes, the runs that save,
    and the entry a pull request restores, the newest whose key starts with the restore prefix."""

    A, B = "a" * 40, "b" * 40

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        write_script(self.tmp / "setup-step.sh", step_script("setup"))
        self.entries = []
        self.run_number = 100

    def keys(self, commit, value):
        out = self.tmp / "output"
        out.write_text("")
        subprocess.run(
            [BASH, "-e", str(self.tmp / "setup-step.sh")], cwd=self.tmp, check=True, capture_output=True,
            env={**BASE_ENV, "GITHUB_OUTPUT": str(out), "RUNNER_TEMP": str(self.tmp),
                 "GITHUB_ACTION": "yoriwake", "TOOL": "gradle", "INPUT_KEY": "jdk21", "INPUT_MAP_DIR": "",
                 "INPUT_WORKING_DIRECTORY": ".", "INPUT_ISOLATED_CAPTURE": value, "MAP_FORMAT": "7",
                 "WORKFLOW": "w", "JOB": "j", "OS": "Linux", "SHA": commit,
                 "GITHUB_RUN_ID": str(self.run_number)})
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        return outputs["key"], outputs["restore-prefix"]

    def run_event(self, event, commit, value):
        """The key restored, after saving as the run would."""
        self.run_number += 1
        key, prefix = self.keys(commit, value)
        restored = key if key in self.entries else next(
            (entry for entry in reversed(self.entries) if entry.startswith(prefix)), None)
        payload = {"push": push(), "schedule": {}, "pull_request": pull_request()}[event]
        decision = choose(event, payload, isolated_capture=value == "true",
                          isolated_nightly=value == "nightly", map_restored=restored is not None)
        if decision.save and key not in self.entries:
            self.entries.append(key)
        return restored

    def test_a_pull_request_after_a_merge_restores_the_nightly_map(self):
        self.run_event("schedule", self.A, "nightly")
        self.run_event("push", self.B, "nightly")
        restored = self.run_event("pull_request", "c" * 40, "nightly")
        self.assertEqual(restored, f"yoriwake-Linux-w-j-jdk21-map7-nightly-101-{self.A}")
        self.assertEqual(ya.nightly_run(restored), "101")
        self.assertEqual(ya.key_commit(restored), self.A)

    def test_a_nightly_run_saves_at_a_commit_a_push_saved_before_the_option(self):
        self.run_event("push", self.A, "false")
        self.run_event("schedule", self.A, "nightly")
        self.assertEqual(self.entries, [f"yoriwake-Linux-w-j-jdk21-map7-{self.A}",
                                        f"yoriwake-Linux-w-j-jdk21-map7-nightly-102-{self.A}"])
        restored = self.run_event("pull_request", "c" * 40, "nightly")
        self.assertEqual(restored, self.entries[1])
        self.assertEqual(ya.key_commit(restored), self.A)

    def test_a_night_without_a_merge_saves_the_map_it_recorded_too(self):
        for _ in range(2):
            self.run_event("schedule", self.A, "nightly")
        self.assertEqual(self.run_event("pull_request", "c" * 40, "nightly"),
                         f"yoriwake-Linux-w-j-jdk21-map7-nightly-102-{self.A}")

    def test_every_other_value_keeps_the_key(self):
        for value in ("true", "false", "", "Nightly"):
            self.assertEqual(self.keys(self.A, value), (f"yoriwake-Linux-w-j-jdk21-map7-{self.A}",
                                                        "yoriwake-Linux-w-j-jdk21-map7-"))


JUPITER = "[engine:junit-jupiter]"
ROUTER = {"name": "dev.demo.Router", "file": "app/src/main/java/dev/demo/Router.java"}
BASES = {"name": "dev.demo.Base", "file": "app/src/main/java/dev/demo/Base.java"}
DIGEST = "ab" * 32


def jupiter_id(cls, method="works()"):
    return f"{JUPITER}/[class:dev.demo.{cls}]/[method:{method}]"


def failure(test, link="none", before="SUCCESSFUL", own=(), of_class=None, **more):
    """One entry of `failures`, as the plugin writes it."""
    of_class = list(own) if of_class is None else list(of_class)
    return {"id": test, "type": "test", "outcome": "FAILED", "passedOnRetry": False,
            "throwable": "java.lang.AssertionError", "inMap": link != "not-in-map",
            "outcomeAtCapture": before, "link": link, "linkUnjudged": None, "changedClasses": list(own),
            "changedClassCount": len(own), "classChangedClasses": of_class,
            "classChangedClassCount": len(of_class), "rules": [], **more}


def last_run(*failures, **more):
    return {"version": 1, "task": ":test", "kind": "select", "commit": "1" * 40,
            "mapCommit": "2" * 40, "mapDigest": f"sha256 {DIGEST}",
            "run": {"outcome": "narrowed", "fullRunKind": None, "refusalKind": None,
                    "declines": None, "mode": None},
            "map": True, "changeSet": True, "complete": True, "incomplete": [],
            "counts": {"executed": 9, "passed": 9 - len(failures), "failed": len(failures),
                       "aborted": 0, "passedOnRetry": 0},
            "alsoChangedUnlinked": [], "failures": list(failures), **more}


class FailingTests(unittest.TestCase):
    """The summary's section on the failing tests of a pull request."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def section(self, *runs, elsewhere=(), vouched=True, passed=False, recorded="abc1234" + "0" * 33):
        read = []
        for index, data in enumerate(runs):
            path = self.tmp / f"{index}.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            read.append((ya.read_last_run(path), vouched))
        return "\n".join(ya.failures_section(
            read, elsewhere=lambda run: elsewhere if elsewhere is None else set(elsewhere),
            base="`main`", default_branch="`main`", recorded=recorded, passed=passed))

    def assertPlaced(self, group, note, text):
        """The one failure of `text` stands under `group`, its line ending in `note`."""
        titles = [line for line in text.splitlines() if line.startswith("**")]
        self.assertEqual(len(titles), 1, text)
        self.assertIn(f"**{group} (1)**", titles[0])
        self.assertEqual([line for line in text.splitlines() if line.startswith("- ")],
                         [f"- `ATest.works()`{note}"])

    def test_the_whole_section(self):
        text = self.section(last_run(
            failure(jupiter_id("RouterTest", "routesHome()"), "coverage", own=[ROUTER]),
            failure(jupiter_id("ClockTest", "ticks()"), before="FAILED"),
            failure(jupiter_id("MailTest", "sends()"), "shared-jvm"),
            failure(jupiter_id("NewTest"), "not-in-map", None),
            alsoChangedUnlinked=["app/src/main/resources/application.yml"]))
        self.assertEqual(text, """\
#### 4 tests failed

**Linked to this pull request (1)**

- `RouterTest.routesHome()` ran `dev.demo.Router`

**Failing before (1)**, in the map `main` saved at `abc1234`

Also changed, and yoriwake cannot link it to tests: `app/src/main/resources/application.yml`.

- `ClockTest.ticks()`

**No link found (1)**

- `MailTest.sends()`: it ran in a test JVM after something that changed was loaded or read

This can be a flaky test, or a link yoriwake cannot see: this pull request can still be the cause. \
Measured on yoriwake 0.14.0 over open source projects, 60 of 4,054 failures that an edit of one \
class caused had no link. That is not the \
chance that a failure listed here is unrelated.

**Not placed (1)**

- `NewTest.works()`: new, or renamed
""")

    def test_an_earlier_outcome_that_is_no_failure_places_nothing_before(self):
        for before in ("SUCCESSFUL", "SKIPPED", "ABORTED", "UNKNOWN", None):
            self.assertPlaced("No link found", "",
                              self.section(last_run(failure(jupiter_id("ATest"), before=before))))

    def test_flaky_at_the_recording_is_failing_before(self):
        self.assertPlaced("Failing before", ": flaky then",
                          self.section(last_run(failure(jupiter_id("ATest"), before="FLAKY"))))

    def test_a_linked_test_that_failed_before_is_linked_with_its_earlier_state(self):
        text = self.section(last_run(failure(jupiter_id("ATest"), "coverage", "FAILED", [ROUTER])))
        self.assertPlaced("Linked to this pull request", " ran `dev.demo.Router`; it already failed "
                          "when the map was recorded", text)

    def test_another_test_of_the_class_links_it(self):
        text = self.section(last_run(failure(jupiter_id("ATest"), "class", of_class=[ROUTER])))
        self.assertPlaced("Linked to this pull request",
                          ": another test of its class ran `dev.demo.Router`", text)

    def test_a_class_only_the_base_branch_changed_is_no_link(self):
        run = last_run(failure(jupiter_id("ATest"), "coverage", own=[BASES]))
        self.assertPlaced("No link found", ": it ran `dev.demo.Base`, whose file `main` changed and this pull request did not",
                          self.section(run, elsewhere=[BASES["file"]]))
        both = last_run(failure(jupiter_id("ATest"), "coverage", own=[BASES], of_class=[BASES, ROUTER]))
        self.assertPlaced("Linked to this pull request",
                          ": another test of its class ran `dev.demo.Router`",
                          self.section(both, elsewhere=[BASES["file"]]))

    def test_a_class_whose_file_or_whose_diff_is_unknown_counts_as_the_pull_requests(self):
        no_file = last_run(failure(jupiter_id("ATest"), "coverage", own=[{**BASES, "file": None}]))
        self.assertPlaced("Linked to this pull request", " ran `dev.demo.Base`",
                          self.section(no_file, elsewhere=[BASES["file"]]))
        text = self.section(last_run(failure(jupiter_id("ATest"), "coverage", own=[BASES])),
                            elsewhere=None)
        self.assertPlaced("Linked to this pull request", " ran `dev.demo.Base`", text)
        self.assertIn("Changes only `main` made may be among these", text)

    def test_a_cut_list_of_classes_never_clears_the_pull_request(self):
        run = last_run(failure(jupiter_id("ATest"), "coverage", own=[BASES], changedClassCount=60))
        self.assertPlaced("Linked to this pull request", " ran 60 changed classes, too many to tell "
                          "this pull request's from the others",
                          self.section(run, elsewhere=[BASES["file"]]))
        self.assertPlaced("Linked to this pull request", " ran `dev.demo.Base` and others",
                          self.section(run))

    def test_a_declared_dependency_links_it(self):
        run = last_run(failure(jupiter_id("ATest"), "declares", rules=["declares-changed-path"]))
        self.assertPlaced("Linked to this pull request",
                          ": its class declares a dependency on a changed file", self.section(run))

    def test_a_link_the_plugin_could_not_judge_never_reads_as_no_link(self):
        base = [BASES["file"]]
        tell = "yoriwake cannot tell whether this change reaches it"
        why = "the map cannot say which tests one of the changed classes reaches"
        beside = failure(jupiter_id("ATest"), "class", of_class=[BASES], linkUnjudged="class-not-named")
        self.assertPlaced("Not placed", ": another test of its class ran `dev.demo.Base`, whose file `main` changed "
                          f"and this pull request did not; {tell} too: a changed class reaches it, and which "
                          "one could not be told", self.section(last_run(beside), elsewhere=base))
        for link, own, note in (
                ("shared-jvm", [], f": {tell}: {why}"), ("unknown", [], f": {tell}: {why}"),
                ("coverage", [BASES], ": it ran `dev.demo.Base`, whose file `main` changed and this pull request "
                                      f"did not; {tell} too: {why}")):
            one = failure(jupiter_id("ATest"), link, own=own, linkUnjudged="changed-class-not-recorded")
            self.assertPlaced("Not placed", note, self.section(last_run(one), elsewhere=base))
            self.assertPlaced("Failing before", f": whether this change reaches it could not be checked: {why}",
                              self.section(last_run({**one, "outcomeAtCapture": "FAILED"}), elsewhere=base))
        for token in ("a-reason-of-a-later-release", 3, "", "`<b>"):
            self.assertPlaced("Not placed", f": {tell}", self.section(
                last_run(failure(jupiter_id("ATest"), linkUnjudged=token))))
        silent = failure(jupiter_id("ATest"), "shared-jvm")
        del silent["linkUnjudged"]
        self.assertPlaced("Not placed", f": {tell}", self.section(last_run(silent)))
        linked = failure(jupiter_id("ATest"), "coverage", own=[ROUTER], linkUnjudged="change-incomplete")
        self.assertPlaced("Linked to this pull request", " ran `dev.demo.Router`", self.section(last_run(linked)))

    def test_a_run_of_every_test_that_judged_every_change_says_what_the_base_branch_changed(self):
        run = {**last_run()["run"], "outcome": "full-run", "fullRunKind": "unmappable-paths"}
        one = failure(jupiter_id("ATest"), "coverage", own=[BASES], linkUnjudged=None)
        self.assertPlaced("No link found", ": it ran `dev.demo.Base`, whose file `main` changed and this pull "
                          "request did not", self.section(last_run(one, run=run), elsewhere=[BASES["file"]]))

    def test_files_no_test_can_be_linked_to_are_named_once_with_what_failed_before_too(self):
        run = last_run(failure(jupiter_id("ATest"), before="FLAKY"), failure(jupiter_id("BTest")),
                       alsoChangedUnlinked=["application.yml"])
        text = self.section(run)
        self.assertEqual(text.count("`application.yml`"), 1)
        self.assertLess(text.index("`application.yml`"), text.index("ATest"))
        new, linked = failure(jupiter_id("NewTest"), "not-in-map", None), failure(
            jupiter_id("LTest"), "coverage", own=[ROUTER])
        files = {"alsoChangedUnlinked": ["application.yml"]}
        for listed, times in (((*run["failures"], new), 1), ((run["failures"][0], new), 1),
                              ((run["failures"][1], new), 1), ((new,), 1), ((linked,), 0)):
            with self.subTest(len(listed)):
                self.assertEqual(self.section(last_run(*listed, **files)).count("`application.yml`"), times)
        # The other task's failures say nothing of a file only this one's names.
        self.assertNotIn("application.yml", self.section(
            last_run(linked, **files), last_run(run["failures"][1], task=":other")))

    def test_a_file_only_the_base_branch_changed_is_not_named_as_also_changed(self):
        run = last_run(failure(jupiter_id("ATest")), alsoChangedUnlinked=["application.yml", "a.sql"])
        self.assertIn("link it to tests: `a.sql`.", self.section(run, elsewhere=["application.yml"]))

    def test_without_a_change_set_only_what_failed_before_is_placed(self):
        # As on a run the full-run label forced.
        self.assertPlaced("Failing before", ": this run checked neither where the map comes from nor "
                          "whether this change reaches it",
                          self.section(last_run(failure(jupiter_id("ATest"), "no-change-set", "FAILED"))))
        self.assertPlaced("Not placed", ": this run did not work out what changed",
                          self.section(last_run(failure(jupiter_id("ATest"), "no-change-set"))))
        for link in ("unknown", "a-link-of-a-later-release"):
            self.assertPlaced("Not placed", ": yoriwake cannot tell whether this change reaches it",
                              self.section(last_run(failure(jupiter_id("ATest"), link))))

    def test_a_map_nobody_vouched_for_places_nothing(self):
        # A second run in the job reads the map the first one left: this pull request's failures.
        run = last_run(failure(jupiter_id("ATest"), "coverage", "FAILED", [ROUTER]),
                       alsoChangedUnlinked=["application.yml"])
        self.assertNotIn("application.yml", self.section(run, vouched=False))
        self.assertPlaced("Not placed", ": this run's map is not known to be one the default branch "
                          "recorded", self.section(run, vouched=False))
        self.assertPlaced("Not placed", ": this run had no map to compare with", self.section(
            last_run(failure(jupiter_id("ATest"), "not-in-map", None), map=False, mapDigest=None)))

    def test_a_pass_on_a_retry_is_counted_and_not_listed(self):
        retried = failure(jupiter_id("FlakyTest"), passedOnRetry=True)
        text = self.section(last_run(retried, failure(jupiter_id("ATest"))))
        self.assertIn("#### 1 test failed\n", text)
        self.assertNotIn("FlakyTest", text)
        self.assertIn("1 more test failed, then passed on a retry.", text)
        self.assertEqual(self.section(last_run(retried), passed=True),
                         "1 test failed, then passed on a retry.\n")

    def test_an_incomplete_list_says_so_first_and_still_sorts(self):
        run = last_run(failure(jupiter_id("ATest"), "coverage", own=[ROUTER], outcome="DID_NOT_FINISH"),
                       complete=False, incomplete=[
                           {"kind": "jvm-did-not-finish", "detail": None},
                           {"kind": "reported-class-missing", "detail": "dev.demo.LostTest"},
                           {"kind": "<b>new</b>", "detail": "x"}])
        lines = self.section(run).splitlines()
        self.assertEqual(lines[0], "#### At least 1 test failed")
        self.assertEqual(lines[2], "This list may be incomplete: a test JVM ended before its tests did; "
                         "the build tool's report names failed classes that are not listed here "
                         "(`dev.demo.LostTest`); for a reason this action does not know.")
        self.assertIn("- `ATest.works()`, which did not finish, ran `dev.demo.Router`", lines)

    def test_an_empty_incomplete_list_is_told_where_it_can_hide_a_failure(self):
        plain = last_run(complete=False, incomplete=[{"kind": "runner-not-journaled", "detail": "JUnit4"}])
        self.assertIn("#### No failing test is listed", self.section(plain))
        self.assertEqual(self.section(plain, passed=True), "")
        lost = last_run(complete=False, incomplete=[{"kind": "jvm-did-not-finish", "detail": None}])
        self.assertIn("may be incomplete", self.section(lost, passed=True))
        self.assertIn("no reason is given", self.section(last_run(complete=False)))

    def test_nothing_failed_nothing_said(self):
        self.assertEqual(self.section(last_run()), "")

    def test_invocations_of_one_test_are_one_line(self):
        template = f"{JUPITER}/[class:dev.demo.ATest]/[test-template:doubles(int, java.lang.String)]"
        text = self.section(last_run(*(
            failure(f"{template}/[test-template-invocation:#{n}]") for n in range(1, 301))))
        self.assertIn("#### 300 tests failed", text)
        self.assertEqual([line for line in text.splitlines() if line.startswith("- ")],
                         ["- `ATest.doubles(int, java.lang.String)` (300 failures)"])

    def test_a_failed_set_up_is_named_by_its_class(self):
        text = self.section(last_run(failure(f"{JUPITER}/[class:dev.demo.ATest]", "coverage",
                                             own=[ROUTER], type="container")))
        self.assertIn("#### 1 failure\n", text)
        self.assertIn("- `ATest` (its set-up, or the class as a whole) ran `dev.demo.Router`", text)

    def test_names_of_every_engine(self):
        for given, shown in (
                (f"{JUPITER}/[class:dev.demo.ATest]/[nested-class:Inner]/[method:a%5B%5D()]", "ATest.Inner.a[]()"),
                ("[engine:junit-vintage]/[runner:dev.demo.SumTest]/[test:adds(dev.demo.SumTest)]", "SumTest.adds"),
                ("[engine:spock]/[spec:dev.demo.MailSpec]/[feature:$spock_feature_0_0]/[iteration:1]",
                 "MailSpec.$spock_feature_0_0"),
                ("[engine:junit-platform-suite]/[suite:dev.All]/[engine:junit-jupiter]/[class:dev.demo.ATest]"
                 "/[method:a()]", "ATest.a()"),
                ("[engine:cucumber]/[feature:classpath%3Aa.feature]/[scenario:3]", "classpath:a.feature > 3"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:adds]", "SumTest.adds"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:adds[0]]", "SumTest.adds"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:adds[1: x=2]]", "SumTest.adds"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:adds[[a:b]/[c:d] 100%25]]",
                 "SumTest.adds"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:100%25 sums]", "SumTest.100%25 sums"),
                ("[engine:junit4]/[class:dev.demo.SumTest]/[method:[0]]", "SumTest.[0]"),
                ("[engine:testng]/[class:dev.demo.SumTest]/[method:adds]", "SumTest.adds"),
                ("[engine:testng]/[class:dev.demo.SumTest]", "SumTest"),
                ("[engine:testng]/[class:dev.demo.SumTest]/[method:adds(int)]", "SumTest.adds(int)"),
                ("[engine:testng]/[class:dev.demo.SumTest]/[method:adds(int)]/[invoc:0]", "SumTest.adds(int)"),
                ("[engine:testng]/[class:dev.demo.SumTest$Inner]/[method:adds(int)]/[invoc:12]",
                 "SumTest$Inner.adds(int)"),
                ("[engine:testng]/[class:dev.demo.SumTest]/[method:adds %5B1%5D(int)]/[invoc:0]",
                 "SumTest.adds [1](int)"),
                ("[engine:junit4]/[class:dev.demo.SumTest$Inner]/[method:adds[0]]", "SumTest$Inner.adds"),
                ("no id at all", "no id at all"), ("", "?")):
            text = self.section(last_run(failure(given)))
            self.assertIn(f"- `{shown}`", text.splitlines())

    def test_the_rows_of_a_plain_junit_4_method_are_one_line_and_two_methods_are_two(self):
        plain = "[engine:junit4]/[class:dev.demo.SumTest]/[method:"
        text = self.section(last_run(failure(plain + "adds[0]]"), failure(plain + "adds[1: x=2]]"),
                                     failure(plain + "doubles[0]]")))
        self.assertIn("- `SumTest.adds` (2 failures)\n- `SumTest.doubles`", text)

    def test_the_rows_of_a_testng_data_provider_are_one_line(self):
        method = "[engine:testng]/[class:dev.demo.SumTest]/[method:adds(int)]"
        text = self.section(last_run(failure(method + "/[invoc:0]"), failure(method + "/[invoc:1]")))
        self.assertIn("- `SumTest.adds(int)` (2 failures)", text)

    def test_classes_of_one_simple_name_are_told_apart(self):
        text = self.section(last_run(failure(jupiter_id("ATest")),
                                     failure(jupiter_id("ATest").replace("dev.demo", "dev.other"))))
        self.assertIn("- `dev.demo.ATest.works()`\n- `dev.other.ATest.works()`", text)

    def test_two_tasks_are_named_and_one_is_not(self):
        text = self.section(last_run(failure(jupiter_id("ATest"))),
                            last_run(failure(jupiter_id("ATest")), task=":app:check"))
        self.assertIn("#### 2 tests failed", text)
        self.assertIn("- `ATest.works()` in `:test`\n- `ATest.works()` in `:app:check`", text)

    HOSTILE = (
        "a`b", "``` x", "</code><img src=x>", "[a](https://evil.example)", "@someone", "#1",
        "https://evil.example", "a\n# Heading", "a\r\n\r\n<script>", "a\u2028# b", "a\u0085# b",
        "a\u202egnp.exe", "a\u200bb", "x\x1b[31m", "::error::x", "$`x`$", "|", "\\", " ", "`" * 500,
        "\ud800", "</details>", "<!--", "%60%0A# x",
    )

    def test_nothing_a_file_holds_leaves_its_code_span(self):
        """Every place a pull request's text reaches: once the spans are taken out, the section is
        the one a harmless text gives."""
        def section(text):
            quoted = urllib.parse.quote(text.encode("utf-8", "surrogatepass"))
            changed = {"name": text, "file": None}
            runs = [last_run(
                failure(f"{JUPITER}/[class:{text}]/[method:{quoted}]", "coverage", own=[changed], throwable=text),
                failure(text), failure(text + "z", "class", of_class=[changed] * 5, before="FAILED"),
                task=task, complete=False, alsoChangedUnlinked=[text],
                incomplete=[{"kind": "reported-class-missing", "detail": text}, {"kind": text, "detail": text}])
                for task in (text, "other")]
            out = self.section(*runs)
            self.assertEqual(out.count("`") % 2, 0)
            self.assertTrue(all(line.count("`") % 2 == 0 for line in out.split("\n")))
            self.assertNotRegex(out, "[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e]")
            return [re.sub("`[^`\n]+`", "SPAN", line) for line in out.split("\n")]

        for text in self.HOSTILE:
            with self.subTest(text):
                self.assertEqual(section(text), section("harmless"))

    def test_other_scripts_are_printed_as_they_are(self):
        self.assertIn("- `ATest.加算する()`", self.section(last_run(failure(jupiter_id("ATest", "加算する()")))))
        self.assertIn("- `ATest.party🎉()`", self.section(last_run(failure(jupiter_id("ATest", "party🎉()")))))

    def test_a_long_name_is_cut(self):
        text = self.section(last_run(failure(jupiter_id("ATest", "x" * 10_000))))
        self.assertLess(max(map(len, text.splitlines())), 500)

    def test_eight_thousand_long_failures_fit_and_are_counted(self):
        kinds = (("coverage", "SUCCESSFUL", [{"name": "界" * 300, "file": None}] * 3), ("none", "FAILED", []),
                 ("none", "SUCCESSFUL", []), ("not-in-map", None, []))
        text = self.section(last_run(*(
            failure(jupiter_id("ATest", "界" * 180 + str(n)), link, before, own)
            for link, before, own in kinds for n in range(2_000))))
        self.assertLess(len(text.encode("utf-8")), 700 << 10)
        self.assertIn("#### 8000 tests failed", text)
        self.assertEqual(text.count("(2000)**"), 4)
        self.assertEqual(text.count("more failures not shown: this summary has a size limit."), 4)
        self.assertEqual(text.count("<details>"), text.count("</details>"))
        for shown in re.findall(r"<summary>(\d+) more lines</summary>\n\n((?:- .*\n)+)\n</details>", text):
            self.assertEqual(int(shown[0]), shown[1].count("\n"))

    def test_many_failures_over_many_changed_files_are_sorted_in_no_time(self):
        started = time.monotonic()
        self.section(last_run(*(failure(jupiter_id("ATest", f"t{n}()")) for n in range(20_000)),
                              alsoChangedUnlinked=[f"{n}.yml" for n in range(20_000)]))
        self.assertLess(time.monotonic() - started, 30)

    def test_ten_lines_are_open_and_the_rest_folded(self):
        def folded(count):
            return self.section(last_run(*(failure(jupiter_id("ATest", f"t{n}()")) for n in range(count))))
        self.assertNotIn("<details>", folded(10))
        text = folded(12)
        self.assertIn("- `ATest.t9()`\n\n<details><summary>2 more lines</summary>\n\n- `ATest.t10()`\n"
                      "- `ATest.t11()`\n\n</details>\n", text)

    def test_a_file_that_is_not_the_plugins_is_an_error_that_quotes_nothing(self):
        path = self.tmp / "last-run.json"
        for content in ("{ not `json`", "[]", "{}", json.dumps(last_run(version=2)), json.dumps(last_run("x")),
                        json.dumps(last_run({"id": 3})), b"\xff\xfe"):
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
            with self.assertRaises(ValueError) as raised:
                ya.read_last_run(path)
            self.assertRegex(str(raised.exception), r"^[a-zA-Z ]+$")

    def test_a_file_too_large_to_read_is_an_error(self):
        path = self.tmp / "last-run.json"
        path.write_text(json.dumps(last_run()))
        limit, ya.MAX_LAST_RUN_BYTES = ya.MAX_LAST_RUN_BYTES, 10
        try:
            with self.assertRaisesRegex(ValueError, "too large"):
                ya.read_last_run(path)
        finally:
            ya.MAX_LAST_RUN_BYTES = limit

    def test_fields_of_another_type_are_read_as_absent(self):
        odd = {"id": jupiter_id("ATest"), "changedClasses": [3, {"name": 4}], "classChangedClasses": "x",
               "changedClassCount": True, "rules": [1], "link": [], "outcomeAtCapture": {}}
        text = self.section(last_run(odd, incomplete=[1, {}], alsoChangedUnlinked=[None], task=None, run=3))
        self.assertPlaced("Linked to this pull request", " ran `?`", text)


class FailingTestsStep(unittest.TestCase):
    """The summary step over a pull request's checkout, with files the plugin wrote."""

    run_helper, payload, outputs = CommandLine.run_helper, CommandLine.payload, CommandLine.outputs
    setUp, tearDown = CommandLine.setUp, CommandLine.tearDown

    MAP = "test-7f007aca"

    def checkout(self):
        """main recorded at its first commit, then moved on; the pull request branches from there.
        The files have the paths the fixture's build changed them under."""
        repo = self.tmp / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.com")

        def commit(**files):
            for name, text in files.items():
                path = repo / "fixture" / "src" / "main" / "java" / "dev" / "demo" / f"{name}.java"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "c")
            return git(repo, "rev-parse", "HEAD")

        self.recorded = commit(Alpha="1", Beta="1", Delta="1")
        commit(Beta="2", Delta="2")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        commit(Alpha="2", Delta="3")
        return repo

    def summary(self, data, repo=None, trusted=DIGEST, task_dir=MAP, **env):
        maps = self.tmp / "maps"
        shutil.rmtree(maps, ignore_errors=True)
        place(maps, self.MAP, {})
        if data is not None:
            place(maps, f"{self.MAP}/raw",
                  {"last-run.json": data if isinstance(data, str) else json.dumps(data)})
        trusted_list = self.state / "trusted.tsv"
        trusted_list.write_text(f"{task_dir}\t{trusted}\n" if trusted else "")
        out = self.tmp / "summary.md"
        out.write_text("")
        result = self.run_helper("summary", {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.payload({**pull_request(), "repository": {"default_branch": "main"}}),
            "GITHUB_STEP_SUMMARY": str(out),
            "YORIWAKE_MAP_DIR": str(maps),
            "YORIWAKE_STARTED": str(int(time.time()) - 60),
            "YORIWAKE_TRUSTED_LIST": str(trusted_list),
            "YORIWAKE_MATCHED_KEY": f"yoriwake-Linux-ci-test--map7-{'c' * 40}",
            "YORIWAKE_BUILD_OUTCOME": "failure",
            "YORIWAKE_KIND": "select",
            "YORIWAKE_FLAGS": f"-Pyoriwake.select -Pyoriwake.trustedMaps={trusted_list}",
            **env,
        }, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "summary.md").read_text(encoding="utf-8"),
                         out.read_text(encoding="utf-8"))
        self.assertEqual(result.stdout, "")
        return out.read_text(encoding="utf-8")

    def classes(self, *names):
        return [{"name": f"dev.demo.{name}", "file": f"fixture/src/main/java/dev/demo/{name}.java"}
                for name in names]

    def test_a_merge_queue_run_lists_no_failing_tests(self):
        repo = self.checkout()
        data = last_run(failure(jupiter_id("AlphaTest"), "coverage", own=self.classes("Alpha")),
                        mapCommit=self.recorded)
        self.assertIn("1 test failed", self.summary(data, repo))
        self.assertNotIn("AlphaTest", self.summary(
            data, repo, GITHUB_EVENT_NAME="merge_group",
            GITHUB_EVENT_PATH=self.payload(merge_group(), "queue.json")))

    def test_the_pull_request_s_changes_are_told_from_the_base_branch_s(self):
        repo = self.checkout()
        text = self.summary(last_run(
            failure(jupiter_id("AlphaTest"), "coverage", own=self.classes("Alpha")),
            failure(jupiter_id("BetaTest"), "coverage", own=self.classes("Beta")),
            failure(jupiter_id("DeltaTest"), "coverage", own=self.classes("Delta")),
            mapCommit=self.recorded), repo)
        self.assertTrue(text.startswith("### yoriwake\n\n#### 3 tests failed\n"), text)
        self.assertIn("**Linked to this pull request (2)**\n\n- `AlphaTest.works()` ran `dev.demo.Alpha`\n"
                      "- `DeltaTest.works()` ran `dev.demo.Delta`\n", text)
        self.assertIn("- `BetaTest.works()`: it ran `dev.demo.Beta`, whose file `main` changed and this pull request did not", text)
        self.assertNotIn("git did not tell", text)
        self.assertIn("| Task |", text)

    def test_what_the_plugin_wrote_on_gradle_and_on_maven_reads_the_same(self):
        """Real runs of the fixture: main broke Beta after its map, the pull request breaks Alpha."""
        repo = self.checkout()
        texts = []
        for tool in ("gradle", "maven"):
            data = json.loads((FIXTURES / "last-run" / f"{tool}.json").read_text(encoding="utf-8"))
            digest = data["mapDigest"].split()[1]
            texts.append(self.summary({**data, "mapCommit": self.recorded}, repo, trusted=digest))
        self.assertEqual(texts[0], texts[1])
        self.assertIn("""\
#### 4 tests failed

**Linked to this pull request (2)**

- `AlphaTest.doubles()` ran `dev.demo.Alpha`
- `AlphaTest.doublesAgain()` ran `dev.demo.Alpha`

**No link found (2)**

Also changed, and yoriwake cannot link it to tests: `fixture/src/main/resources/application.yml`.

- `BetaTest.doubles()`: it ran `dev.demo.Beta`, whose file `main` changed and this pull request did not; \
it ran in a test JVM after something that changed was loaded or read
""", texts[0])

    def test_a_file_the_job_itself_changed_is_not_said_to_be_the_base_branch_s(self):
        repo = self.checkout()
        text = self.summary(last_run(failure(jupiter_id("GammaTest"), "coverage", own=self.classes("Gamma")),
                                     mapCommit=self.recorded), repo)
        self.assertIn("**Linked to this pull request (1)**", text)

    def test_a_commit_git_does_not_know_or_that_reads_as_an_option_blames_the_pull_request(self):
        repo = self.checkout()
        for commit in ("d" * 40, "--output=owned", None):
            text = self.summary(last_run(failure(jupiter_id("BetaTest"), "coverage", own=self.classes("Beta")),
                                         mapCommit=commit), repo)
            self.assertIn("**Linked to this pull request (1)**", text)
            self.assertIn("git did not tell them apart", text)
        self.assertEqual(list(repo.rglob("owned")), [])

    def test_only_a_map_the_plugin_held_against_the_list_says_what_failed_before(self):
        data = last_run(failure(jupiter_id("ATest"), before="FAILED"))
        said = "**Failing before (1)**, in the map `main` saved at `ccccccc`"
        self.assertIn(said, self.summary(data))
        self.assertIn(said, self.summary(data, YORIWAKE_FLAGS="-Dyoriwake.observe -Dyoriwake.trustedMaps=x"))
        notes = data["run"]
        for changed, env in (
                ({}, {"trusted": "cd" * 32}), ({}, {"trusted": ""}), ({}, {"task_dir": "other-7f007aca"}),
                ({"mapDigest": None}, {}), ({"mapDigest": DIGEST}, {}),
                # A recording run is passed no list, so its map's digest is that file's own word.
                ({}, {"YORIWAKE_FLAGS": "-Pyoriwake.select=false -Pyoriwake.observe=false"}),
                ({"run": {**notes, "refusalKind": "map-untrusted"}}, {}),
                # As the plugin leaves it once it has cleared such a map.
                ({"run": {**notes, "refusalKind": "map-untrusted"}, "map": False, "mapDigest": None}, {}),
                ({"run": {**notes, "refusalKind": "map-unverified"}}, {}),
                # Refused before the plugin came to check the map.
                ({"changeSet": False}, {})):
            text = self.summary({**data, **changed}, **env)
            self.assertIn("- `ATest.works()`: this run's map is not known", text, (changed, env))
            self.assertNotIn("Failing before", text)

    def test_a_run_the_label_forced_says_what_failed_before_and_what_it_did_not_check(self):
        text = self.summary(
            last_run(failure(jupiter_id("ATest"), "no-change-set", "FAILED"), changeSet=False),
            YORIWAKE_FLAGS="-Pyoriwake.select -Pyoriwake.trustedMaps=x -Pyoriwake.fullRun")
        self.assertIn("**Failing before (1)**", text)
        self.assertIn("checked neither where the map comes from nor whether this change reaches it", text)

    def test_a_pull_request_behind_the_map_is_not_blamed_for_what_the_base_branch_changed(self):
        repo = self.checkout()
        newest = git(repo, "rev-parse", "origin/main")
        git(repo, "checkout", "-q", "-b", "behind", self.recorded)
        text = self.summary(last_run(failure(jupiter_id("BetaTest"), "coverage", own=self.classes("Beta")),
                                     mapCommit=newest), repo)
        self.assertIn("- `BetaTest.works()`: it ran `dev.demo.Beta`, whose file `main` changed and this pull "
                      "request did not", text)

    def test_a_merge_commit_in_a_shallow_clone_is_read_as_the_pull_request(self):
        origin = self.checkout()
        git(origin, "checkout", "-q", "-b", "pr")
        git(origin, "checkout", "-q", "-B", "main", "origin/main")
        git(origin, "merge", "-q", "--no-ff", "-m", "merge", "pr")
        git(origin, "update-ref", "refs/pull/1/merge", "HEAD")
        git(origin, "reset", "-q", "--keep", "HEAD~1")
        ws = self.tmp / "ws"
        ws.mkdir()
        git(ws, "init", "-q")
        git(ws, "remote", "add", "origin", origin.as_uri())
        git(ws, "fetch", "-q", "--depth=1", "origin", "refs/pull/1/merge")
        git(ws, "checkout", "-q", "FETCH_HEAD")
        history = ya.deepen("main", write_map(ws, self.recorded), ws)
        self.assertTrue(history.ready, history.notes)
        text = self.summary(last_run(
            failure(jupiter_id("AlphaTest"), "coverage", own=self.classes("Alpha")),
            failure(jupiter_id("BetaTest"), "coverage", own=self.classes("Beta")),
            mapCommit=self.recorded), ws)
        self.assertIn("**Linked to this pull request (1)**\n\n- `AlphaTest.works()` ran `dev.demo.Alpha`", text)
        self.assertIn("**No link found (1)**\n\n- `BetaTest.works()`", text)

    def test_only_a_pull_request_s_summary_has_the_section(self):
        data = last_run(failure(jupiter_id("ATest")))
        self.assertIn("ATest", self.summary(data))
        for name in ("push", "schedule", "pull_request_target"):
            self.assertNotIn("ATest", self.summary(data, GITHUB_EVENT_NAME=name))

    def test_a_run_without_the_file_or_without_a_failure_reads_as_before(self):
        plain = self.summary(None, GITHUB_EVENT_NAME="push")
        self.assertIn("| `test` |", plain)
        self.assertEqual(self.summary(None), plain)
        self.assertEqual(self.summary(last_run()), plain)

    def test_a_section_larger_than_a_summary_can_hold_is_one_line(self):
        big = last_run(complete=False, task="x", incomplete=[
            {"kind": "reported-class-missing", "detail": "\U0001f389" * 300}] * 5)
        maps = self.tmp / "many"
        for n in range(300):
            place(maps, f"t{n}-7f007aca/raw", {"last-run.json": json.dumps({**big, "task": f":t{n}"})})
        text = self.summary(None, YORIWAKE_MAP_DIR=str(maps))
        self.assertIn("The failing tests are not listed: they take more than a summary can hold.", text)
        self.assertLess(len(text.encode("utf-8")), 100_000)
        self.assertIn("| `t0` |", text)

    def test_a_copy_that_cannot_be_kept_loses_neither_the_summary_nor_the_outputs(self):
        out = self.tmp / "out.md"
        result = self.run_helper("summary", {
            "GITHUB_STEP_SUMMARY": str(out), "YORIWAKE_STATE": str(self.tmp / "gone"),
            "YORIWAKE_MAP_DIR": str(self.tmp / "maps")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("### yoriwake", out.read_text())
        self.assertEqual(self.outputs()["observations"], "false")

    def test_an_error_while_sorting_leaves_the_rest_of_the_summary(self):
        # A repository whose default branch is no text stops the section, not the table.
        text = self.summary(last_run(failure(jupiter_id("ATest"))),
                            GITHUB_EVENT_PATH=self.payload({**pull_request(), "repository": 3}, "odd.json"))
        self.assertIn("The failing tests could not be sorted (AttributeError).", text)
        self.assertIn("| Task |", text)

    def test_a_file_of_an_earlier_run_is_not_read(self):
        text = self.summary(last_run(failure(jupiter_id("ATest"))), YORIWAKE_STARTED=str(int(time.time()) + 60))
        self.assertNotIn("ATest", text)

    def test_an_unreadable_file_is_one_line_and_the_table_stays(self):
        for content in ("{ not json", "[" * 200_000):
            text = self.summary(content)
            self.assertIn("The failing tests of `test` could not be read:", text)
            self.assertIn("| Task |", text)

    def test_no_message_and_no_token_reaches_the_summary(self):
        text = self.summary(last_run(failure(jupiter_id("ATest"), message="hunter2", throwable="hunter2")),
                            YORIWAKE_TOKEN="hunter2")
        self.assertNotIn("hunter2", text)
        self.assertNotIn("TOKEN", "\n".join(action_step("summary")))

    def test_the_step_takes_the_list_only_from_a_lookup_that_finished(self):
        self.assertIn("        YORIWAKE_TRUSTED_LIST: ${{ steps.trusted.outcome == 'success' "
                      "&& steps.setup.outputs.trusted-list || '' }}", action_step("summary"))

    def test_the_clear_step_removes_an_earlier_run_s_file(self):
        if not BASH:
            self.skipTest("bash is not installed")
        maps = self.tmp / "maps"
        place(maps, f"{self.MAP}/raw", {"last-run.json": "{}", "r1.tsv": "kept"})
        subprocess.run([BASH, "-e", "-c", step_script("clear")], check=True,
                       env={**BASE_ENV, "MAP_DIR": maps.as_posix(), "MAP_RESTORED": "true"})
        self.assertEqual([path.name for path in (maps / self.MAP / "raw").iterdir()], ["r1.tsv"])


if __name__ == "__main__":
    unittest.main()
