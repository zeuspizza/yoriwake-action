"""The steps of the action's own test workflow that are not the action itself.

    python3 .github/selftest.py mirror
    python3 .github/selftest.py payload push <branch> <file>
    python3 .github/selftest.py payload pull_request <base> <file> [label ...]
    python3 .github/selftest.py payload merge_group <target> <file>
    python3 .github/selftest.py payload schedule - <file>
    python3 .github/selftest.py reset
    python3 .github/selftest.py mutate
    python3 .github/selftest.py craft <honest map directory>
    python3 .github/selftest.py cache-key <prefix> <key input> <suffix>
    python3 .github/selftest.py recorded-jdk <prefix> <matched key>
    python3 .github/selftest.py entry --raw present|absent
    python3 .github/selftest.py check --outcome failure --kind select --ran selected ...
    python3 .github/selftest.py check ... --warning "actions: read"
    python3 .github/selftest.py check ... --linked

The fixture builds with Gradle, or with Maven when SELFTEST_TOOL is `maven`: the same sources and
tests, read from that tool's test results and map directory.

`mirror` points a CI job's Gradle and Maven at Google's mirror of Maven Central, which refuses a
runner pool's shared address with 429 under load. The mirror copies a new release late, so on Maven
Central itself stays for yoriwake's own files and nothing else. The action does none of this.
`payload` writes an event payload for the action to read through YORIWAKE_EVENT_PATH, so one
dispatched job can play every event. `reset` puts the fixture back between two runs of the action
in one job: the source unchanged, and no test results or map, so what the next run reads comes
from the cache. `craft` writes into the fixture a copy of a recorded map edited so that the tests
the mutation breaks seem to execute none of `Alpha`: selected from it without a check, the run
skips them and passes. `cache-key` prints the key the action restores under for a `key` input.
`recorded-jdk` prints the JDK a matched key names between `prefix` and its map format, so a pull
request runs on the JDK main's entry was recorded on; another map format exits 3.
`entry` asserts over the map directory: after the action, a task's `raw/` records are still there
for the job's later steps; restored from the entry the action saved, none are, and the maps are.
`check` asserts over what the fixture's tests did, from the test results and the plugin's
decision records: log lines say what the build believed, these files say what it did. With
`--linked` it also prints and reads the job summary, which must link both broken tests to `Alpha`;
on a plugin release before 0.13.0, which writes no `last-run.json`, it must name no failing test.
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

FIXTURE = "fixture"

# central-mirror.init.gradle names the same URL.
MIRROR = "https://maven-central.storage-download.googleapis.com/maven2/"
MIRROR_PROBE = "org/apache/maven/apache-maven/3.9.0/apache-maven-3.9.0.pom"
MIRROR_INIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "central-mirror.init.gradle")
# The group filter keeps every other artifact away from the Central left beside the mirror; without
# the last property Maven would first ask that Central for the list of prefixes it serves.
MAVEN_SETTINGS = """<settings>
  <mirrors>
    <mirror>
      <id>central-mirror</id>
      <mirrorOf>central</mirrorOf>
      <url>{mirror}</url>
    </mirror>
  </mirrors>
  <profiles>
    <profile>
      <id>yoriwake-from-central</id>
      <properties>
        <aether.remoteRepositoryFilter.groupId>true</aether.remoteRepositoryFilter.groupId>
        <aether.remoteRepositoryFilter.groupId.basedir>{filters}</aether.remoteRepositoryFilter.groupId.basedir>
        <aether.remoteRepositoryFilter.prefixes.yoriwake-from-central>false</aether.remoteRepositoryFilter.prefixes.yoriwake-from-central>
      </properties>
      <pluginRepositories>
        <pluginRepository>
          <id>yoriwake-from-central</id>
          <url>https://repo.maven.apache.org/maven2/</url>
          <snapshots><enabled>false</enabled></snapshots>
        </pluginRepository>
      </pluginRepositories>
    </profile>
  </profiles>
  <activeProfiles>
    <activeProfile>yoriwake-from-central</activeProfile>
  </activeProfiles>
</settings>
"""
TOOL_RESULTS = {
    "gradle": f"{FIXTURE}/build/test-results/test",
    "maven": f"{FIXTURE}/target/surefire-reports",
}
TOOL_MAPS = {"gradle": f"{FIXTURE}/.gradle/yoriwake", "maven": f"{FIXTURE}/.yoriwake/yoriwake"}
TOOL = os.environ.get("SELFTEST_TOOL") or "gradle"
RESULTS = f"{TOOL_RESULTS[TOOL]}/*.xml"
MAPS = TOOL_MAPS[TOOL]

# Alpha.twice doubles, so tripling breaks exactly the two tests that assert on it.
ALPHA = f"{FIXTURE}/src/main/java/dev/demo/Alpha.java"
MUTATION = ("return n * 2;", "return n * 3;")
BROKEN = {"dev.demo.AlphaTest.doubles", "dev.demo.AlphaTest.doublesAgain"}
UNREACHABLE = ("dev.demo.BetaTest.", "dev.demo.GammaTest.")
EVERY = {
    *(f"dev.demo.{cls}.{m}" for cls in ("AlphaTest", "BetaTest", "GammaTest")
      for m in ("doubles", "doublesAgain", "hasALabel")),
    "dev.demo.DeltaShapeTest.exposesExactlyTheMethodsItsContractPromises",
    "dev.demo.EpsilonRegistryTest.everyRegisteredTypeExposesTheMethodsTheRegistryPromises",
}


def payload(event, base, path, labels):
    if event == "push":
        data = {"ref": f"refs/heads/{base}", "repository": {"default_branch": base}}
    elif event == "schedule":
        data = {"schedule": "0 3 * * *"}
    elif event == "merge_group":
        # The action reads the labels of the pull request the entry's branch names: this
        # repository's first, merged and without one.
        data = {
            "action": "checks_requested",
            "merge_group": {
                "base_ref": f"refs/heads/{base}",
                "head_ref": f"refs/heads/gh-readonly-queue/{base}/pr-1-{'0' * 40}",
            },
        }
    else:
        data = {
            "action": "synchronize",
            "pull_request": {
                "base": {"ref": base},
                "labels": [{"name": label} for label in labels],
            },
        }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    print(f"{event}: {json.dumps(data)}")


def reset():
    subprocess.run(["git", "checkout", "--", f"{FIXTURE}/src"], check=True)
    for path in (f"{FIXTURE}/build/test-results", TOOL_RESULTS["maven"], *TOOL_MAPS.values()):
        shutil.rmtree(path, ignore_errors=True)


def mutate():
    with open(ALPHA, encoding="utf-8") as handle:
        before = handle.read()
    if MUTATION[0] not in before:
        raise SystemExit(f"refusing: {ALPHA} does not contain {MUTATION[0]!r}")
    with open(ALPHA, "w", encoding="utf-8") as handle:
        handle.write(before.replace(*MUTATION, 1))


def craft(honest):
    """The honest map with Alpha credited to BetaTest instead of AlphaTest, in every file that
    says which test executed or first loaded a class. Lines end as the plugin ends them, on
    every platform."""
    shutil.rmtree(MAPS, ignore_errors=True)
    shutil.copytree(honest, MAPS)
    for task in glob.glob(f"{MAPS}/*/"):
        for path in glob.glob(f"{task}decisions.tsv*"):
            os.remove(path)
        coverage = f"{task}coverage.tsv"
        with open(coverage, encoding="utf-8") as handle:
            text = handle.read()
        edited = text.replace("dev.demo.Alpha,dev.demo.AlphaTest", "dev.demo.AlphaTest").replace(
            "dev.demo.Beta,dev.demo.BetaTest", "dev.demo.Alpha,dev.demo.Beta,dev.demo.BetaTest")
        if edited.count("dev.demo.Alpha,") != text.count("dev.demo.Beta,dev.demo.BetaTest"):
            raise SystemExit(f"refusing: {coverage} is not the shape this edit expects")
        with open(coverage, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(edited)
        for name in ("first-touch.tsv", "named-touch.tsv"):
            path = f"{task}{name}"
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
            alpha = [line for line in lines if line.endswith("\tdev.demo.Alpha")]
            beta = [line for line in lines if line.endswith("\tdev.demo.Beta")]
            if len(alpha) != 1 or len(beta) != 1:
                raise SystemExit(f"refusing: {path} does not name Alpha and Beta once each")
            jvm = beta[0].split("\t")[0]
            lines = [line for line in lines if line not in alpha]
            lines.append(jvm + "\t" + alpha[0].split("\t", 1)[1])
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(sorted(lines)) + "\n")
    print(f"crafted {MAPS} from {honest}")


def cache_key(prefix, key, suffix):
    """The action's cache key for a `key` input, with `suffix` where the commit goes."""
    print(f"{prefix}{key}-map{map_format()}-{suffix}")


OTHER_FORMAT = 3


def map_format():
    with open("action.yml", encoding="utf-8") as handle:
        return re.search(r"MAP_FORMAT: '(\d+)'", handle.read()).group(1)


def recorded_jdk(prefix, matched):
    """The JDK in a key saved under `<prefix><version>-map<format>-<commit>`."""
    found = re.fullmatch(r"(.*)-map(\d+)-[^-]+", matched[len(prefix):])
    if not matched.startswith(prefix) or not found:
        print(f"FAIL: {matched!r} is not a key under {prefix!r}", file=sys.stderr)
        return 1
    version, fmt = found.groups()
    if not version:
        print(f"FAIL: {matched!r} names no JDK", file=sys.stderr)
        return 1
    if fmt != map_format():
        print(f"{matched!r} is of map format {fmt}, not {map_format()}", file=sys.stderr)
        return OTHER_FORMAT
    print(version)
    return 0


def entry(raw):
    tasks = glob.glob(f"{MAPS}/*/")
    with_raw = sorted(t for t in tasks if glob.glob(f"{t}raw/*"))
    digests = glob.glob(f"{MAPS}/*/map-digest")
    print(f"{len(tasks)} task directories, {len(digests)} with a map-digest, "
          f"{len(with_raw)} with raw/ records")
    if raw == "present" and not with_raw:
        print("FAIL: no task directory holds raw/ records after the action", file=sys.stderr)
        return 1
    if raw == "absent":
        problems = [f"{t} holds raw/" for t in tasks if os.path.exists(f"{t}raw")]
        if not digests:
            problems.append("no map-digest was restored")
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1 if problems else 0
    return 0


def results():
    ran, failed = set(), set()
    for path in glob.glob(RESULTS):
        for case in ET.parse(path).getroot().iter("testcase"):
            if case.find("skipped") is not None:
                continue
            name = f"{case.get('classname')}.{(case.get('name') or '').removesuffix('()')}"
            ran.add(name)
            if case.find("failure") is not None or case.find("error") is not None:
                failed.add(name)
    return ran, failed


def decision_notes():
    """Every note of every decision record part, as {key: {values}}."""
    notes = {}
    for path in glob.glob(f"{MAPS}/*/decisions.tsv.*.part"):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("#!"):
                    key, _, value = line[2:].rstrip("\n").partition("\t")
                    notes.setdefault(key, set()).add(value)
    return notes


def applied_plugin():
    """The plugin release the fixture names, or None for one the workflow built from source."""
    if os.environ.get("BUILT_PLUGIN") == "true":
        return None
    path, version = {"gradle": ("settings.gradle.kts", r'getOrElse\("(\d+)\.(\d+)\.'),
                     "maven": ("pom.xml", r"<yoriwake\.version>(\d+)\.(\d+)\.")}[TOOL]
    with open(f"{FIXTURE}/{path}", encoding="utf-8") as handle:
        return tuple(int(part) for part in re.search(version, handle.read()).groups())


def linked():
    """What the newest job summary fails to say of the two broken tests, or says with a plugin
    release that left nothing to say it from."""
    paths = glob.glob(os.path.join(os.environ.get("RUNNER_TEMP", ""), "yoriwake-action", "*", "summary.md"))
    if not paths:
        return ["the action kept no copy of a job summary"]
    with open(max(paths, key=os.path.getmtime), encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    print("the job summary:", *(f"  | {line}" for line in lines), sep="\n")
    if not glob.glob(f"{MAPS}/*/raw/last-run.json"):
        plugin = applied_plugin()
        if plugin is None or plugin >= (0, 13):
            return ["the plugin wrote no last-run.json"]
        print("a plugin release before 0.13.0: the summary names no failing test")
        return [f"the job summary says {line!r}" for line in lines
                if line.startswith("####") or "Test." in line]
    wanted = ["**Linked to this pull request (2)**", *(
        f"- `{test.partition('dev.demo.')[2]}()` ran `dev.demo.Alpha`" for test in sorted(BROKEN))]
    return [f"the job summary has no line {line!r}" for line in wanted if line not in lines]


def check(args):
    problems = []

    def expect(name, actual, wanted):
        if wanted is not None and actual != wanted:
            problems.append(f"{name} is {actual!r}, expected {wanted!r}")

    expect("the action step's outcome", os.environ.get("ACTION_OUTCOME"), args.outcome)
    expect("run-kind", os.environ.get("RUN_KIND"), args.kind)
    expect("map-restored", os.environ.get("MAP_RESTORED"), args.map_restored)
    expect("history-ready", os.environ.get("HISTORY_READY"), args.history_ready)

    ran, failed = results()
    if not ran:
        problems.append("no test ran at all")
    if args.ran == "all":
        missing = sorted(EVERY - ran)
        if missing:
            problems.append(f"every test should have run; these did not: {missing}")
    elif args.ran == "selected":
        leaked = sorted(t for t in ran if t.startswith(UNREACHABLE))
        if leaked:
            problems.append(f"tests the change cannot reach ran: {leaked}")
        notes = decision_notes()
        if "narrowed" not in notes.get("outcome", set()):
            problems.append(f"the decision record does not say narrowed: {notes.get('outcome')}")
    for test in sorted(BROKEN):
        if not args.broken:
            break
        if test not in ran:
            problems.append(f"{test} was skipped, but the change breaks it")
        elif test not in failed:
            problems.append(f"{test} ran but did not fail, so the mutation did not take")
    if not args.broken and failed:
        problems.append(f"tests failed on an unchanged tree: {sorted(failed)}")

    if args.decline:
        notes = decision_notes()
        named = notes.get("refusal-kind", set()) | {
            token for value in notes.get("declines", set()) for token in value.split(",")}
        if args.decline not in named:
            problems.append(f"no decision record names {args.decline}: {notes}")

    if args.observed:
        found = glob.glob(f"{MAPS}/*/observation.json")
        if not found:
            problems.append("no observation.json was written")
        for path in found:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            print(f"{path}: {json.dumps({k: v for k, v in data.items() if k != 'caveats'})}")
            if args.broken and data.get("failuresKept") != len(BROKEN):
                problems.append(f"{path}: selection should have kept both broken tests")
            if not data.get("wouldBeSkipped"):
                problems.append(f"{path}: selection would have skipped nothing")

    if args.warning:
        # The warnings file each run of the action writes into its state directory.
        pattern = os.path.join(os.environ.get("RUNNER_TEMP", ""), "yoriwake-action", "*", "warnings")
        written = ""
        for path in glob.glob(pattern):
            with open(path, encoding="utf-8") as handle:
                written += handle.read()
        if args.warning not in written:
            problems.append(f"no warning of the action says {args.warning!r}: {written!r}")

    if args.linked:
        problems += linked()

    print(f"ran {len(ran)}, failed {sorted(failed)}")
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    return 1 if problems else 0


def mirror_answers():
    request = urllib.request.Request(MIRROR + MIRROR_PROBE, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status == 200
    except OSError:
        return False


def install_mirror(gradle_home, maven_home, answers=mirror_answers):
    """Replaces the settings.xml setup-java wrote, whose server credentials no job here uses."""
    if not answers():
        print(f"{MIRROR} did not answer, so the builds ask Maven Central")
        return
    init_dir = os.path.join(gradle_home, "init.d")
    filters = os.path.join(maven_home, "yoriwake-filters")
    os.makedirs(init_dir, exist_ok=True)
    os.makedirs(filters, exist_ok=True)
    shutil.copy(MIRROR_INIT, init_dir)
    with open(os.path.join(filters, "groupId-yoriwake-from-central.txt"), "w", encoding="utf-8") as handle:
        handle.write("io.github.zeuspizza\n")
    with open(os.path.join(maven_home, "settings.xml"), "w", encoding="utf-8") as handle:
        handle.write(MAVEN_SETTINGS.format(mirror=MIRROR, filters=filters))
    print(f"the builds ask {MIRROR} before Maven Central")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mirror")
    write = commands.add_parser("payload")
    write.add_argument("event")
    write.add_argument("base")
    write.add_argument("file")
    write.add_argument("labels", nargs="*")
    commands.add_parser("reset")
    commands.add_parser("mutate")
    crafting = commands.add_parser("craft")
    crafting.add_argument("honest")
    keying = commands.add_parser("cache-key")
    keying.add_argument("prefix")
    keying.add_argument("key")
    keying.add_argument("suffix")
    recorded = commands.add_parser("recorded-jdk")
    recorded.add_argument("prefix")
    recorded.add_argument("matched")
    holding = commands.add_parser("entry")
    holding.add_argument("--raw", choices=("present", "absent"), required=True)
    assertion = commands.add_parser("check")
    assertion.add_argument("--outcome")
    assertion.add_argument("--kind")
    assertion.add_argument("--map-restored")
    assertion.add_argument("--history-ready")
    assertion.add_argument("--ran", choices=("all", "selected"), required=True)
    assertion.add_argument("--broken", action="store_true")
    assertion.add_argument("--decline")
    assertion.add_argument("--observed", action="store_true")
    assertion.add_argument("--warning")
    assertion.add_argument("--linked", action="store_true")
    args = parser.parse_args()
    if args.command == "mirror":
        home = os.path.expanduser("~")
        install_mirror(os.environ.get("GRADLE_USER_HOME") or os.path.join(home, ".gradle"),
                       os.path.join(home, ".m2"))
        return 0
    if args.command == "payload":
        payload(args.event, args.base, args.file, args.labels)
        return 0
    if args.command == "reset":
        reset()
        return 0
    if args.command == "mutate":
        mutate()
        return 0
    if args.command == "craft":
        craft(args.honest)
        return 0
    if args.command == "cache-key":
        cache_key(args.prefix, args.key, args.suffix)
        return 0
    if args.command == "recorded-jdk":
        return recorded_jdk(args.prefix, args.matched)
    if args.command == "entry":
        return entry(args.raw)
    return check(args)


if __name__ == "__main__":
    sys.exit(main())
