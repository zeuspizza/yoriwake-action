# yoriwake-action

**Stop running every test on every pull request.** One step for Gradle and Maven builds that use
[yoriwake](https://github.com/zeuspizza/yoriwake): your main branch records which code each test
runs, and a pull request runs only the tests its change can affect. If yoriwake cannot tell, it runs
the whole suite and says why.

With the default settings, most changes still run every test. With the opt-in
[`isolated-capture`](#inputs), the median of 13 generated edits in Spring Boot's core module skipped
87% of its 3,834 tests; over all 36 projects measured it was about half
([every project](https://github.com/zeuspizza/yoriwake/blob/main/docs/results.md)). Recording
that way took 3.5 times as long (median, up to 4 test JVMs at once; one at a time takes longer), on
every push to the main branch or [once a night](#when-to-record-in-isolation).

The step restores the coverage map from the cache, fetches the history selection needs, picks
yoriwake's flags from the event, runs Gradle or Maven, and writes a job summary of what ran and
what was skipped. Pushes to the default branch run every test and save the map (with
`isolated-capture: nightly`, scheduled runs save it instead); pull requests
and [merge queue runs](#in-a-merge-queue) restore it and select.

Nothing it does can skip a test on its own: it only passes flags, and the plugin decides. Every
step of its own that fails, or cannot tell, leaves a run that records every test. A pull request or
merge queue run narrows only from a map a run of the default branch recorded.

## Usage

The build must apply the plugin (`io.github.zeuspizza.yoriwake` on Gradle,
`io.github.zeuspizza:yoriwake-maven-plugin` with `<extensions>true</extensions>` on Maven), and the
runner needs Python 3.8 or later and, on Windows, Git Bash (every GitHub-hosted runner has them). It
is tested on Linux, macOS and Windows runners.

```yaml
on:
  push:
    branches: [main]
  pull_request:
    types: [opened, synchronize, reopened, labeled]

permissions:
  contents: read
  actions: read # to read the map digests the default branch's runs uploaded

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - uses: actions/setup-java@de7274f081f381c8f8158605e0321c36c376e2e6 # v6.0.1
        with:
          distribution: temurin
          java-version: '21'
      - uses: zeuspizza/yoriwake-action@v0.14.0
```

On Maven the same job runs `./mvnw` when the working directory holds it, else `mvn`; the action
picks Maven when the working directory has a `pom.xml` and no `gradlew`:

```yaml
      - uses: actions/setup-java@de7274f081f381c8f8158605e0321c36c376e2e6 # v6.0.1
        with:
          distribution: temurin
          java-version: '21'
          cache: maven
      - uses: zeuspizza/yoriwake-action@v0.14.0
        with:
          tasks: verify
          maven-args: --batch-mode
```

The default checkout is enough: on a pull request or merge queue run the action fetches the
base branch and deepens a shallow clone as far as it needs.

Use the newest action release whose minor version is the plugin release your build applies: `v0.14.0`
for plugin `0.14.0`. The cache key carries the map format of that plugin release, so an upgrade of both starts
from a cache miss rather than from a map the plugin would refuse. Releases are immutable, so a
release's tag always names the code that was released; pin its commit SHA instead if your policy
asks for one.

## What it does, by event

| Event | Flags | Saves the map |
|---|---|---|
| `push` to the default branch, `schedule` | selection off: the run records every test (`-Pyoriwake.isolatedCapture` with `isolated-capture: true`, `-Pyoriwake.isolatedCaptureForks=<N>` added with `isolated-capture-forks`) | yes, when HEAD is the commit the run was started for |
| the same two with `isolated-capture: nightly` | selection off; on `schedule` only, `-Pyoriwake.isolatedCapture`, the forks, and `--no-build-cache` (Maven: `-Dmaven.build.cache.enabled=false`), since a push's cached test result would stand for the recording | `schedule` only, when also every map was written whole |
| `pull_request` | `-Pyoriwake.select -Pyoriwake.base=origin/<base> -Pyoriwake.trustedMaps=<list>`, or `-Pyoriwake.observe` in place of `select` with `observe: true`; `-Pyoriwake.fullRun` added when the pull request carries the `yoriwake:full-run` label | never |
| `merge_group` | as on `pull_request`, with `-Pyoriwake.base=origin/<the queue's target branch>` and the label of the queued pull request | never |
| any other (`pull_request_target`, `issue_comment`, `workflow_dispatch`, pushes to other branches) | selection off: the run records every test | never, and a warning names the event |

On Maven the flags are the same, as user properties: `-Dyoriwake.select` for `-Pyoriwake.select`,
and so on.

The action always states every mode flag on the command line (`-Pyoriwake.select=false
-Pyoriwake.observe=false` when it records, the other one `=false` when it selects or observes), so
a `yoriwake.select` in `gradle.properties` or the environment never turns its recording run into a
selecting one. On Maven, a flag the action sets, named in `MAVEN_ARGS` or the nearest
`.mvn/maven.config`, makes the run record every test, with a warning, and is taken out of
`MAVEN_ARGS` for the run.

A pull request or merge queue run selects only when a map was restored and the history is ready: the
merge base with the base branch resolves, and every restored map's capture commit is on the base branch. Otherwise
it records every test.

Events that run with the default branch's permissions but can check out pull request code
(`pull_request_target`, `issue_comment`, `workflow_run`) never save, so a pull request cannot put
its own map into the cache the default branch's runs read.

The label applies to the run it is present for. It must be on the pull request before the run
starts, so subscribe to `labeled` as above; a re-run reuses the old event, so push again after
adding it.

## When to record in isolation

Not in every build, and not on pull requests: the runs that save the map record in isolation, and
pull requests and merge queue runs use their map. Recording took 3.48 times as long (median of 36
Gradle projects, 2 or 4 test JVMs at a time; one at a time takes longer).

- **On each push to the default branch**, `isolated-capture: true`, when that time is acceptable there.
  Pull requests then use the newest map there can be.
- **Once a night**, `isolated-capture: nightly`, when it is not. Scheduled runs record in isolation and save;
  pushes to the default branch run every test at their usual speed and save no map, so pull
  requests use the nightly one until the next. The more was merged since, the more tests a pull request may run.

`nightly` needs a schedule in the same workflow, and the input in the job that also runs on pull
requests: a map is restored only by the workflow, job and `key` that saved it.

```yaml
on:
  push:
    branches: [main]
  pull_request:
    types: [opened, synchronize, reopened, labeled]
  schedule:
    - cron: '17 2 * * *' # GitHub runs it on the default branch, in UTC

# permissions and the job's other steps as in Usage
      - uses: zeuspizza/yoriwake-action@<release>
        with:
          isolated-capture: nightly
```

- **The first nightly map** comes with the next scheduled run. Until then pull requests use the map the
  last push saved, or run every test if there is none.
- **Every scheduled run counts**, whatever its time: a weekly one of the same job records in isolation too.
- **A night that fails** before its maps are written whole saves nothing, with a warning, and pull
  requests keep the last map. Tests that fail do not stop the save. Re-run the failed run from the
  Actions page to record before the next night.
- **A night that is cancelled or times out** saves nothing either, without a warning of yoriwake's. Let
  `timeout-minutes` allow for the longer recording, and keep a push from cancelling it: with `concurrency`, set
  `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`.
- **The job summary** of a pull request or merge queue run names the commit the map was recorded at and how many
  commits its base branch is ahead. On one into the default branch it warns when that branch moved on from the map more
  than four days ago, since a scheduled run should have recorded by then. GitHub disables the schedules
  of a public repository after 60 days without activity.
- **A test that broke on the default branch since the last night** is not listed as "Failing before" on
  a pull request until the next one.
- **With `default-branch` set to another branch than the repository's default**, `nightly` does nothing
  but warn: GitHub runs schedules on the repository's default branch only. Pushes save as with `false`.

## In a merge queue

With `merge_group` among the workflow's events, a queue entry's run selects like a pull request's.
Its change set reaches back to the commit the map was recorded at, so it holds the changes of every
entry ahead of it too.

```yaml
on:
  push:
    branches: [main]
  pull_request:
    types: [opened, synchronize, reopened, labeled]
  merge_group:

permissions:
  contents: read
  actions: read
  pull-requests: read # on a private repository: the queued pull request's labels
```

- **Selecting there or running everything.** Selecting saves the queue's CI time. A test that
  selection wrongly leaves out then fails on the default branch, after the merge, instead of
  stopping it. To keep the queue as a gate that runs every test, and still select on pull requests,
  list its branches in the build: `yoriwake { fullRunBranches.add("gh-readonly-queue/*") }`, or on
  Maven `<fullRunBranches><branch>gh-readonly-queue/*</branch></fullRunBranches>`. It needs the
  queue's branch checked out, which `actions/checkout` does unless its `ref` names a commit; the job
  summary then says `full-run-branch`.
- **The `yoriwake:full-run` label** is read from the pull request the entry adds, when its run
  starts. The labels of the entries ahead count in their own runs only: with the queue's "Only
  merge non-failing pull requests" off, a later entry's run can merge them although theirs failed.
- **A queue for another branch than the default one** records every test, unless that branch holds
  the commit the map was recorded at, as with a pull request to it.

## Which maps a pull request trusts

A merge queue's run trusts the same maps, by the same lookup.

A pull request's run can save a cache entry that its later runs restore before the default
branch's, through a workflow or build edit it pushes and then reverts, which the final diff no
longer shows. A crafted map can make a run skip almost every test. So:

- A push to the default branch or a schedule that saves the map (the schedule only, with
  `isolated-capture: nightly`) also uploads each map's digest
  (the `map-digest` file the plugin writes) as an artifact named after the cache key,
  `yoriwake-maps-<hash of the key>`. An exact-key hit saves nothing and uploads nothing.
- A pull request takes the commit from the key of the entry it restored, asks GitHub for the
  `push` and `schedule` runs of the default branch (`default-branch` when set) at that commit, or for
  the one run a nightly map's key names, and
  keeps the artifact one of them uploaded for that key only when GitHub's record of the run says:
  in this repository, at a commit the default branch contains. It asks five runs at most.
  Artifacts other runs upload under the same name cannot hide that one.
- With no artifact qualifying, the list names no map and the run records every test, with a
  warning saying why: a plugin release that predates the list would ignore an empty one.
  Otherwise it passes the list as `-Pyoriwake.trustedMaps`. The plugin narrows only from a map
  whose digest the list names, and runs every test as `map-unverified` (not listed) or
  `map-untrusted` (listed with another digest); the job summary names which.

On a private repository this needs `actions: read` on the job's token, as in the example; a
public repository's runs and artifacts are readable without it. A fork's pull request gets what its
workflow grants, read-only. Without a readable lookup the run records every test.

What it cannot cover:

- **Code in a cache entry a pull request wrote.** A restore extracts whatever the entry holds,
  wherever the runner can write, not only the map: an init script, a jar, the action's own
  scripts. That code runs outside any diff and can change the map after the check. Only that pull
  request's runs restore such an entry.
- **Persistent self-hosted runners** that run pull requests: code an earlier job left behind runs
  in later ones, the default branch's included. Run pull requests on ephemeral runners.
- **A tag named like the default branch.** GitHub records a tag push's run with the tag's name
  as its branch, so a run started by pushing a tag `main` looks like a push to `main`. The commit
  check stops a tag on a commit `main` does not contain. It does not stop one on a commit a merge
  commit brought into `main`, such as a reverted commit of a merged pull request that added an
  upload step: that run uploads digests for a crafted map, and the same person's pull request
  narrows from it. It takes write access to push the tag. Block such tags with a tag ruleset:
  Settings > Rules > Rulesets > New ruleset > New tag ruleset, Enforcement status Active, no
  bypass list, Target tags "Include by pattern" with your default branch's name (`main`), and
  "Restrict creations", "Restrict updates" and "Restrict deletions" checked. Or, from a shell:

  ```bash
  gh api repos/<owner>/<repo>/rulesets -X POST --input - <<'JSON'
  {"name": "No tag named like the default branch", "target": "tag", "enforcement": "active",
   "conditions": {"ref_name": {"include": ["refs/tags/main"], "exclude": []}},
   "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}]}
  JSON
  ```

  Repositories that merge pull requests only by squash or rebase have no such commit in `main`.
- **A plugin release older than the action's, with a non-empty list.** A build applying a plugin
  without `-Pyoriwake.trustedMaps` ignores the list and selects from any map restored. Such a
  plugin writes no `map-digest`, so its default branch uploads nothing and the list stays empty;
  only a default branch on a newer plugin than its pull requests could fill it.

A pull request whose own entry is restored runs every test on each push until that entry expires,
after seven days unused, or is deleted: `gh cache list --ref refs/pull/<number>/merge`, then
`gh cache delete <key>`. The plugin reference's
[Who can write the map you restore](https://github.com/zeuspizza/yoriwake/blob/main/docs/reference.md#who-can-write-the-map-you-restore)
has the threat model.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `build-tool` | `auto` | `gradle`, `maven` or `auto`: Gradle when the working directory holds `gradlew`, else Maven when it holds `pom.xml`, else Gradle. Any other value fails the job. |
| `tasks` | `test` | The Gradle tasks, or the Maven goals and phases, to run, separated by spaces. |
| `gradle-args` | | More arguments for Gradle, separated by spaces, without quoting; ignored on Maven, with a warning. Naming yoriwake's `select`, `observe`, `complement`, `fullRun`, `base` or `trustedMaps` here makes the run record every test: the action sets those. |
| `maven-args` | | More arguments for Maven, such as `--batch-mode`, as `gradle-args` is for Gradle; ignored on Gradle, with a warning. |
| `observe` | `false` | On pull requests and merge queue runs, run every test and report what selection would have left out, instead of selecting. Each task's `observation.json` is uploaded as an artifact named after the commit and job. |
| `isolated-capture` | `false` | Record the map with a fresh test JVM per test class on the runs that save it. Narrower to select, but `true` makes every push to the default branch, and every schedule, slower. `nightly` records this way on the workflow's scheduled runs only, and pushes save no map: [when to record in isolation](#when-to-record-in-isolation). Any other value counts as `false`, with a warning. |
| `isolated-capture-forks` | | With `isolated-capture: true` or `nightly`, how many of those test JVMs may run at the same time: a count, or `cores` for the runner's processors. It shortens the recording and never lowers the build's own setting; other runs keep that setting. Off by default, since tests that share a database or a port can fail when they run at once. On Gradle a count above the runner's processors also needs `--max-workers=<N>` in `gradle-args`. See [Recording each test class in its own JVM](https://github.com/zeuspizza/yoriwake/blob/main/docs/reference.md#recording-each-test-class-in-its-own-jvm). |
| `key` | | Added to the cache key. Required in a matrix (`strategy.job-total` above 1): without it a matrix job records every test and saves no map, since its legs would share one map. |
| `working-directory` | `.` | The directory holding `gradlew`, or `pom.xml` and `mvnw` for Maven. |
| `map-dir` | `<working-directory>/.gradle/yoriwake`; on Maven `<reactor root>/.yoriwake/yoriwake`, the reactor root being the nearest directory at or above the working directory that holds `.mvn`, else the working directory | The map directory to cache. Set it when the build uses `--project-cache-dir`, or `-f` names a POM elsewhere. |
| `default-branch` | the repository's | The branch whose pushes record and save the map, and whose uploaded digests pull requests and merge queue runs trust. |
| `retention-days` | `90` | How many days the uploaded digests stay readable. A pull request or merge queue run restoring an entry whose digests expired records every test. The repository's retention limit caps it. |
| `github-token` | `github.token` | Reads the uploaded digests on pull requests and merge queue runs. Needs `actions: read`, and in a private repository's merge queue `pull-requests: read`. |

The cache key is made of the runner OS, the workflow, the job, `key`, the map format and the
commit, with `nightly-<run id>-` before the commit with `isolated-capture: nightly`; a restore falls back to the newest entry with the same prefix. Each job keeps its own maps.
The undecoded `raw/` records are never cached, nor `selection.tsv`: it decides what a complement run
leaves out, no map digest covers it, so it comes only from the run that wrote it.

## Outputs

| Output | Meaning |
|---|---|
| `run-kind` | `select`, `observe` or `record`: what the action asked the build for. |
| `flags` | The yoriwake flags it passed. |
| `map-restored` | `true` when a map was restored from the cache. |
| `history-ready` | On a pull request or merge queue run with a restored map, `true` when selection has its base; otherwise empty. |

## The job summary

Per test task (on Maven, per Surefire or Failsafe execution): the map's format version, what kind
of run it was (recorded, narrowed, ran everything, or observed), what forced a full run or declined
selection, and how many tests ran and were skipped. Observing runs add the observation's counts:
failures, how many of them selection would have kept, would-be misses, and the tests and recorded
test time selection would have skipped. It shows counts only, never percentages or speedups, and it
reads only the files this run wrote: a task with none reads "did not run".

### The failing tests of a pull request

With a plugin release from 0.13.0 on, the summary of a pull request whose tests failed opens with
the failing tests, each under one of these:

| Group | Meaning |
|---|---|
| Linked to this pull request | The test, or another test of its class, ran code this pull request changed, or its class declares a dependency on a changed file. The changed classes are named. |
| Failing before | It has no such link, or none could be checked (its line then says so), and it failed or was flaky in the default branch's map, which a run at the commit named saved. |
| No link found | Neither. The test may be flaky, or the link is one yoriwake cannot see, such as through a configuration file: **the pull request can still be the cause**. Where every changed class it, or another test of its class, ran is in a file only the base branch changed, the line says so. |
| Not placed | It cannot be told, and the line says why: the test is new or renamed, the run could not link every change to tests, or its map is not known to be one the default branch recorded. |

A merge queue run lists none: its changes can be those of several pull requests.

It changes nothing about the run: a red job stays red, and nothing is run again.

- When the list may miss a failure, as after a test JVM that crashed, it says so first.
- What cannot be told apart counts as the pull request's own change.
- The pull request's own code runs before the list is read and can change it. Read it as a hint of
  where to look first, not as proof.
- With the `yoriwake:full-run` label nothing is compared, so only "Failing before" can be told, and
  the line says that the map's origin was not checked.
- "60 of 4,054 failures had no link" was measured on yoriwake 0.14.0 over open source projects: one
  class edited at a time, and the tests that then failed. It says how often a real cause goes unseen when code
  was edited, not how likely it is that a failure without a link is unrelated.
- The names of failing tests, changed classes and changed files appear in the summary, as code. What a
  test failed with is not shown, since a message can hold a secret: the log has it.
- It needs no permission beyond those above, on a fork's pull request too, and writes no comment.

## When it runs everything

The action never fails a job for a step of its own, besides an unknown `build-tool` value; only
the build does, as without it. Each of these
leaves a run that records every test, and prints a warning that the job summary repeats:

| Warning | Cause |
|---|---|
| no Python 3.8 or later on this runner | The runner has no `python3` or `python` of that version. Nothing but the build runs. |
| no map was restored (a cache miss, or the restore failed) | The first run of a job, a new `key`, a new map format, an evicted entry, or a cache-service failure. Any directory left at `map-dir` is deleted before the build. The next push to the default branch saves a map; with `isolated-capture: nightly` the next scheduled run does, and a push that restored none warns too. |
| the history is not ready | No merge base with `origin/<base>`, even after deepening to the full history, or a restored map was captured at a commit that is not on the base branch (the base was rebased or force-pushed). Deepening goes 50 commits, then 500, then the whole history; `fetch-depth: 0` on checkout skips it. A fetch GitHub refuses (403, 429, 5xx) or that loses its connection is tried once more after 15 seconds, with a warning of its own. |
| the pull request's base branch could not be read from the event | The event payload has no base branch, or not one git accepts. |
| the merge queue's target branch could not be read from the event | The same, on a `merge_group` event. |
| the labels of the queued pull request could not be read | On a merge queue run, the token lacks `pull-requests: read` on a private repository, or GitHub's API failed or refused. The run records rather than miss a requested full run. |
| the event payload could not be read | The runner's event file is missing or not JSON. |
| this job is one of N in a matrix and the `key` input is empty | Set `key` to something that tells the legs apart, such as `${{ matrix.java }}`. |
| the inputs name `<flag>`; the action owns those flags | `tasks`, `gradle-args` or `maven-args` sets one of yoriwake's run flags. |
| left out of the build command: `<flag>` | The same, as the build is started: those arguments are removed. |
| the build's configuration names `<flag>` (`<source>`) | On Maven, `MAVEN_ARGS` or the nearest `.mvn/maven.config` sets one of yoriwake's run flags. |
| the flags could not be chosen | The step choosing them failed. |
| the event `<name>` neither selects nor saves a map | The workflow runs on an event other than `push`, `schedule`, `pull_request` or `merge_group`. |
| a push to `<ref>`: ... is not the default branch | A push to another branch. Set `default-branch` if the repository's default is not the branch that should save. |
| HEAD is ..., not the commit this run was started for | A step before the action checked out another commit, so the map is not saved under this commit. |
| the `isolated-capture-forks` input is '`<value>`' | It is neither a count of 1 or more nor `cores`. The run records in isolation with the build's own number of test JVMs and saves the map. |
| the `isolated-capture` input is '`<value>`' | It is none of `true`, `false` and `nightly`, and counts as `false`. What the run does is otherwise unchanged. |
| GitHub runs schedules on `<branch>` only | `isolated-capture: nightly` with a `default-branch` that is not the repository's. A push to it saves the map as with `false`; the schedule saves none. |
| ..., so this run saves no map and pull requests keep the last one saved | A scheduled run with `isolated-capture: nightly` whose build did not record in isolation, recorded no whole map, or left one half written, as after running out of memory. Shown on the run, not in its job summary. |
| `<base>` moved on from the newest restored map more than 4 days ago | With `isolated-capture: nightly`: the schedule is disabled, or its runs fail or save no map. The pull request still selects. |
| the trusted-map lookup did not finish | The step that looks up the default branch's digests failed or was skipped, so the list may not be its own. |
| the trusted-map list has no file | The action's first step could not create it. |
| the trusted-map list names no map: no run of the default branch vouched for the restored maps | Printed after one of the warnings below, which says why. |
| the trusted-map list's path holds whitespace: `<path>` | The runner's temp directory has a space or another blank in it, which a self-hosted runner's work directory can. |

Each of these leaves the trusted-map list empty, so the run records every test:

| Warning | Cause |
|---|---|
| the token cannot read this repository's artifacts | The job's token lacks `actions: read`. |
| the restored cache entry's key names no commit | The restored entry was not saved by this action. |
| no run of `<branch>` uploaded the digests of the restored cache entry | The restored entry is not one a push to the default branch or a schedule saved (a pull request's own, or one an older action release saved), its artifact expired, or the upload failed. The next push to the default branch uploads them, or with `isolated-capture: nightly` the next scheduled run. |
| looking up the default branch's digests failed | An API error or rate limit, or an artifact that could not be read. |
| the default branch or the repository id is unknown | The event has no default branch and `default-branch` is empty. |

The plugin can still run everything on a run the action asked to select, for its own reasons (no
usable map, a change it cannot see through, a requested full run); the summary's "Forced or
declined" column names them, and `./gradlew yoriwakeExplainTest` (on Maven,
`mvn test-compile yoriwake:explain`) explains them. One of them is a
test JDK other than the one the map was recorded on, as after a runner image update: pull
requests and merge queue runs run every test until the next push to the default branch, or with
`isolated-capture: nightly` the next scheduled run, records on the new JDK.

## What it never does

- It never passes a selection flag on an event other than `pull_request` and `merge_group`, without
  a restored map and a ready history, or without a trusted-map list that names a map.
- It never saves the map from a pull request or a merge queue run, or from an event that can run
  pull request code with the default branch's permissions.
- It never decides which tests run.
- It never fails the job for a step of its own, besides an unknown `build-tool` value: running the
  other tool would hide the typo.

## Its own tests

`.github/workflows/test.yml` takes a `plugin-ref` when dispatched: a full commit SHA, a branch or a
tag, since `actions/checkout` reads a short SHA as a branch name.

On a push to `main` and on every pull request it also runs the action on the real events: the push
records and uploads the digests, and each pull request then narrows from `main`'s entry on the JDK
that entry was recorded on, which its key names, runs everything when it restores a crafted entry it
planted under `main`'s key, and records every test when its token lacks `actions: read` (with the
permission warning on a private repository). A pull request before `main` has an entry warns and
proves nothing. These jobs, and a dispatched run without `plugin-ref`, apply the plugin release
`fixture/settings.gradle.kts` names.

On Linux a dispatched run also plays a night: a push without the option, a schedule with `isolated-capture: nightly` at the
same commit, a push with it, and a pull request that selects from the nightly map.

The narrowing and the crafted entry are also checked on `merge_group`, the queue's real event,
whenever `main` has a merge queue. A dispatched run plays that event as well.

When a run of `test.yml` fails because a job got no runner, `.github/workflows/repeat.yml` re-runs
its failed jobs, up to the sixth attempt. It first names every job that failed for another
cause, and leaves alone a pull request that has moved on or is closed.

The fixture also builds with Maven (`fixture/pom.xml`, the same sources and tests). A pull request
runs the action on Maven under the real event on Linux and Windows, and a dispatched run's
`events-maven` job records and saves on a push, checks the saved entry, and narrows a pull request,
on the plugin release the pom names or the one `plugin-ref` builds.

Maintainer's one-time check, which no workflow can open for itself: a pull request from a fork.
Its run gets a fork's read-only token and runs the same jobs; they should end as on a pull request
from a branch: `honest` narrows (the read-only token reads the digests), `shadow` runs every test
as `map-untrusted`, and `no-actions-read` records every test.
