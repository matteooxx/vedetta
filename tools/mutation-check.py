"""Run the mutant table and say, per mutant, whether a test caught it.

    python tools/mutation-check.py [--table tests/mutations/sitemap_fetch.toml] [--only ID ...]

What it does, and why each part is there:

1. Copies the repository (`git ls-files`: tracked files plus untracked ones that are
   not ignored) into a temporary directory. Nothing in the working tree is touched.
2. Runs the table's test paths there, unmutated, as `python -m pytest`. That baseline
   must be entirely green; otherwise a "kill" would only be a test that was red anyway.
   The sitemap table's paths include `tests/mutations/check_anchors.py` (H6), which a
   plain `pytest` does not collect: every stale anchor in the table makes the baseline
   red, and the tool stops naming all of them, before any mutant is applied. That
   check runs from here and nowhere else, so editing a line an anchor names is not a
   red test in the ordinary suite.
3. For each mutant: checks its `old` text occurs EXACTLY ONCE in its file (a stale
   anchor stops the tool; it is never counted as a survivor), applies it, runs the
   same paths, restores the file.
4. A mutant is KILLED only if every node it names failed in its CALL phase and at
   least one other test passed. "pytest exited 1" is not used: a teardown error exits
   1 too, and so does a mutant that broke an import.
5. Every run must have imported `vedetta` and `fakesite` from INSIDE the copy. The
   editable install of this package points at whichever checkout installed it, so
   without this check a run can silently measure a different tree.

The per-phase results and the two `__file__` paths are collected by a small pytest
plugin written to the temporary directory (outside the copy) and loaded with `-p`.

Exit status: 0 if the baseline passed and every mutant was killed, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_TABLE = os.path.join("tests", "mutations", "sitemap_fetch.toml")
RUN_TIMEOUT = 600

PLUGIN = '''
import json, os, sys

_OUT = os.environ["MUTATION_CHECK_OUT"]
_reports = []


def pytest_runtest_logreport(report):
    why = ""
    if report.failed:
        text = report.longreprtext.splitlines()
        lines = [line[1:].strip() for line in text if line.startswith("E ")]
        lines = [line for line in lines if line] or [line.strip() for line in text[-1:]]
        why = " | ".join(lines[:2])[:300]
    _reports.append({"nodeid": report.nodeid, "when": report.when,
                     "outcome": report.outcome, "why": why})


def pytest_sessionfinish(session, exitstatus):
    files = {}
    for name in ("vedetta", "fakesite"):
        module = sys.modules.get(name)
        files[name] = getattr(module, "__file__", None) if module else None
    with open(_OUT, "w", encoding="utf-8") as handle:
        json.dump({"reports": _reports, "files": files, "exitstatus": int(exitstatus)},
                  handle)
'''


class Abort(Exception):
    """A condition under which no verdict can be trusted."""


def _inside(path: str | None, folder: str) -> bool:
    if not path:
        return False
    path = os.path.normcase(os.path.realpath(path))
    folder = os.path.normcase(os.path.realpath(folder))
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:  # different drives on Windows
        return False


def _copy_repository(dest: str) -> None:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, capture_output=True, check=True)
    for rel in filter(None, listed.stdout.decode("utf-8").split("\0")):
        source = os.path.join(ROOT, rel)
        if not os.path.isfile(source):  # listed but deleted in the working tree
            continue
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)


def _run(copy: str, scratch: str, paths: list[str], label: str) -> dict:
    out = os.path.join(scratch, f"result-{label}.json")
    if os.path.exists(out):
        os.remove(out)
    env = dict(os.environ)
    env["MUTATION_CHECK_OUT"] = out
    env["PYTHONPATH"] = scratch  # only the plugin lives there
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # no stale bytecode between mutants
    command = [sys.executable, "-m", "pytest", "-q", "-p", "mutation_check_plugin",
               "-p", "no:cacheprovider", "-o", "addopts=", *paths]
    try:
        done = subprocess.run(command, cwd=copy, env=env, capture_output=True,
                              text=True, timeout=RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Abort(f"{label}: pytest ran past {RUN_TIMEOUT}s")
    if not os.path.exists(out):
        raise Abort(f"{label}: pytest wrote no results (exit {done.returncode}):\n"
                    f"{done.stdout[-2000:]}\n{done.stderr[-2000:]}")
    with open(out, encoding="utf-8") as handle:
        result = json.load(handle)
    for name, path in result["files"].items():
        if path is None:
            raise Abort(f"{label}: {name} was never imported, so nothing shows which "
                        f"tree this run measured (a collection error?) - "
                        f"{(done.stdout.strip().splitlines() or ['(no output)'])[-1]}")
        if not _inside(path, copy):
            raise Abort(f"{label}: {name} was imported from {path!r}, not from the "
                        f"copy {copy!r} - this run measured another tree")
    result["summary"] = (done.stdout.strip().splitlines() or ["(no output)"])[-1]
    return result


def _phases(result: dict) -> dict[str, dict[str, str]]:
    table: dict[str, dict[str, str]] = {}
    for report in result["reports"]:
        table.setdefault(report["nodeid"], {})[report["when"]] = report["outcome"]
    return table


def _call_failure(result: dict, node: str) -> str:
    for report in result["reports"]:
        if report["nodeid"] == node and report["when"] == "call":
            return report.get("why", "")
    return ""


def _remove_readonly(func, path, _info):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--table", default=DEFAULT_TABLE)
    parser.add_argument("--only", nargs="*", default=None, help="mutant ids to run")
    args = parser.parse_args(argv)

    with open(os.path.join(ROOT, args.table), "rb") as handle:
        table = tomllib.load(handle)
    paths = table["settings"]["paths"]
    mutants = table["mutant"]
    if args.only:
        unknown = set(args.only) - {m["id"] for m in mutants}
        if unknown:
            print(f"ABORT: unknown mutant ids {sorted(unknown)}")
            return 1
        mutants = [m for m in mutants if m["id"] in args.only]

    scratch = tempfile.mkdtemp(prefix="mutation-check-")
    copy = os.path.join(scratch, "repo")
    killed_all = True
    try:
        with open(os.path.join(scratch, "mutation_check_plugin.py"), "w",
                  encoding="utf-8") as handle:
            handle.write(PLUGIN)
        _copy_repository(copy)
        print(f"copy: {copy}")
        print(f"paths: {' '.join(paths)}")

        baseline = _run(copy, scratch, paths, "baseline")
        base_phases = _phases(baseline)
        bad = {node: phases for node, phases in base_phases.items()
               if any(outcome == "failed" for outcome in phases.values())}
        passed = {node for node, phases in base_phases.items()
                  if phases.get("call") == "passed"}
        print(f"baseline: {baseline['summary']}")
        print(f"  vedetta  from {baseline['files']['vedetta']}")
        print(f"  fakesite from {baseline['files']['fakesite']}")
        if bad or baseline["exitstatus"] != 0 or not passed:
            raise Abort(f"baseline is not green (exit {baseline['exitstatus']}): {bad}")
        print("baseline PASSED")

        for mutant in mutants:
            mid = mutant["id"]
            missing = [node for node in mutant["kills"] if node not in passed]
            if missing:
                raise Abort(f"{mid}: named nodes did not pass in the baseline: {missing}")
            target = os.path.join(copy, mutant["file"])
            with open(target, encoding="utf-8", newline="") as handle:
                original = handle.read()
            count = original.count(mutant["old"])
            if count != 1:
                raise Abort(f"{mid}: anchor occurs {count} times in {mutant['file']}, "
                            f"must be exactly once: {mutant['old']!r}")
            with open(target, "w", encoding="utf-8", newline="") as handle:
                handle.write(original.replace(mutant["old"], mutant["new"], 1))
            try:
                result = _run(copy, scratch, paths, mid)
            finally:
                with open(target, "w", encoding="utf-8", newline="") as handle:
                    handle.write(original)
            phases = _phases(result)
            verdicts = []
            for node in mutant["kills"]:
                got = phases.get(node, {})
                verdicts.append((node, got.get("call") == "failed", got))
            others = sorted(node for node, got in phases.items()
                            if node not in mutant["kills"] and got.get("call") == "passed")
            killed = all(ok for _, ok, _ in verdicts) and bool(others)
            killed_all &= killed
            print(f"{'KILLED  ' if killed else 'SURVIVED'} {mid}: {mutant['why']}")
            for node, ok, got in verdicts:
                shown = ", ".join(f"{k}={v}" for k, v in got.items()) or "not run"
                print(f"    {'call failed' if ok else 'NOT KILLED '}  {node}  [{shown}]")
                if ok:
                    print(f"        because: {_call_failure(result, node)}")
            print(f"    other tests passed in call phase: {len(others)}; "
                  f"run: {result['summary']}")
    except Abort as problem:
        print(f"ABORT: {problem}")
        return 1
    finally:
        shutil.rmtree(scratch, onerror=_remove_readonly)

    print("ALL MUTANTS KILLED" if killed_all else "SOME MUTANTS SURVIVED")
    return 0 if killed_all else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
