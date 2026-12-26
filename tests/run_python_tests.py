#!/usr/bin/env python3
"""Stdlib-only parallel Python unittest runner for dotfiles."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
DEFAULT_IGNORED = (
    "tests/test_pi_team_mailbox.py",
    "tests/test_pi_team_run.py",
)
SHARD_SIZE_THRESHOLD = 80 * 1024
_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_SKIPPED_RE = re.compile(r"\bskipped=(\d+)\b")


@dataclass(frozen=True)
class WorkUnit:
    target: str
    weight: int


@dataclass(frozen=True)
class UnitResult:
    target: str
    returncode: int
    duration_s: float
    tests_run: int
    skipped: int
    stdout: str
    stderr: str
    timed_out: bool = False


def _normalize_rel_or_name(path_str: str) -> str:
    return path_str.replace("\\", "/").removeprefix("./")


def _matches_ignore(path: Path, ignore_patterns: set[str], repo_root: Path) -> bool:
    rel = path.relative_to(repo_root).as_posix()
    return rel in ignore_patterns or path.name in ignore_patterns


def _file_has_load_tests(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return True
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "load_tests"
        for node in tree.body
    )


def _iter_test_cases(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def _path_to_module(path: Path, repo_root: Path) -> str:
    rel = path.relative_to(repo_root).with_suffix("")
    return ".".join(rel.parts)


def _target_to_dotted(raw_target: str, repo_root: Path) -> tuple[str, Path | None]:
    candidate = Path(raw_target)
    if candidate.suffix == ".py" or os.sep in raw_target or "/" in raw_target:
        resolved = candidate if candidate.is_absolute() else (repo_root / candidate)
        resolved = resolved.resolve()
        try:
            rel = resolved.relative_to(repo_root.resolve())
        except ValueError:
            return raw_target, resolved if resolved.is_file() else None
        if rel.suffix == ".py":
            return ".".join(rel.with_suffix("").parts), resolved if resolved.is_file() else None
    return raw_target, None


def _shard_module(mod_name: str, file_path: Path | None, repo_root: Path) -> list[WorkUnit]:
    file_size = file_path.stat().st_size if file_path is not None and file_path.is_file() else 0
    if file_path is None or file_size < SHARD_SIZE_THRESHOLD or _file_has_load_tests(file_path):
        return [WorkUnit(target=mod_name, weight=max(file_size, 1))]

    root_str = str(repo_root)
    added_path = False
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_path = True
    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(mod_name)
        mod = sys.modules.get(mod_name)
        if mod is None or hasattr(mod, "load_tests"):
            return [WorkUnit(target=mod_name, weight=max(file_size, 1))]
        counts: Counter[str] = Counter()
        for case in _iter_test_cases(suite):
            cls = case.__class__
            if cls.__module__ == "unittest.loader" and cls.__name__ == "_FailedTest":
                return [WorkUnit(target=mod_name, weight=max(file_size, 1))]
            if getattr(mod, cls.__name__, None) is not cls:
                return [WorkUnit(target=mod_name, weight=max(file_size, 1))]
            counts[cls.__name__] += 1
        if len(counts) <= 1:
            return [WorkUnit(target=mod_name, weight=max(file_size, 1))]
        avg_weight = max(file_size // max(sum(counts.values()), 1), 1)
        return [
            WorkUnit(target=f"{mod_name}.{cls_name}", weight=count * avg_weight)
            for cls_name, count in counts.items()
        ]
    except BaseException:
        return [WorkUnit(target=mod_name, weight=max(file_size, 1))]
    finally:
        if added_path:
            try:
                sys.path.remove(root_str)
            except ValueError:
                pass


def build_work_units(
    *,
    targets: list[str],
    ignores: list[str],
    include_ignored: bool,
    repo_root: Path = REPO_ROOT,
    tests_dir: Path | None = None,
    shard: bool = True,
) -> list[WorkUnit]:
    tdir = tests_dir or (repo_root / "tests")
    units: list[WorkUnit] = []
    if targets:
        for raw in targets:
            dotted, fpath = _target_to_dotted(raw, repo_root)
            if shard and fpath is not None:
                units.extend(_shard_module(dotted, fpath, repo_root))
            elif shard and "." in dotted and dotted.count(".") == 1:
                guess = repo_root / Path(*dotted.split(".")).with_suffix(".py")
                units.extend(_shard_module(dotted, guess if guess.is_file() else None, repo_root))
            else:
                weight = fpath.stat().st_size if fpath is not None and fpath.is_file() else 1
                units.append(WorkUnit(target=dotted, weight=max(weight, 1)))
    else:
        ignore_set: set[str] = set()
        if not include_ignored:
            ignore_set.update(_normalize_rel_or_name(p) for p in DEFAULT_IGNORED)
        ignore_set.update(_normalize_rel_or_name(p) for p in ignores)
        for path in sorted(tdir.glob("test_*.py")):
            if _matches_ignore(path, ignore_set, repo_root):
                continue
            mod_name = _path_to_module(path, repo_root)
            if shard:
                units.extend(_shard_module(mod_name, path, repo_root))
            else:
                units.append(WorkUnit(target=mod_name, weight=max(path.stat().st_size, 1)))
    units.sort(key=lambda u: (-u.weight, u.target))
    return units


def build_worker_env(
    base_env: dict[str, str] | None = None,
    *,
    include_integration: bool = False,
    repo_root: Path = REPO_ROOT,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env.setdefault("FACTORY_SQLITE_SYNCHRONOUS", "OFF")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    root_str = str(repo_root)
    existing_pp = env.get("PYTHONPATH", "")
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if root_str not in parts:
            env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}"
    else:
        env["PYTHONPATH"] = root_str
    if include_integration:
        env["PI_TEAM_DISPATCH_INTEGRATION"] = "1"
    return env


def parse_unittest_counts(stderr: str) -> tuple[int, int]:
    tests_run = 0
    ran_matches = _RAN_RE.findall(stderr)
    if ran_matches:
        tests_run = sum(int(m) for m in ran_matches)
    skipped = 0
    skip_matches = _SKIPPED_RE.findall(stderr)
    if skip_matches:
        skipped = int(skip_matches[-1])
    return tests_run, skipped


def run_unit(
    unit: WorkUnit,
    *,
    env: dict[str, str],
    timeout: float,
    repo_root: Path = REPO_ROOT,
    verbosity_args: tuple[str, ...] = (),
) -> UnitResult:
    cmd = [sys.executable, "-m", "unittest", *verbosity_args, unit.target]
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = "", ""
        rc = 124
    duration_s = time.monotonic() - t0
    tests_run, skipped = parse_unittest_counts(stderr)
    return UnitResult(
        target=unit.target,
        returncode=rc,
        duration_s=duration_s,
        tests_run=tests_run,
        skipped=skipped,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help="Optional test file paths or dotted unittest targets")
    parser.add_argument("-j", "--jobs", type=int, default=min(os.cpu_count() or 4, 8))
    parser.add_argument("--serial", action="store_true", help="Alias for --jobs 1")
    parser.add_argument("--ignore", action="append", default=[], help="Ignore relative path or basename (repeatable)")
    parser.add_argument("--include-ignored", action="store_true", help="Do not skip default ignored test files")
    parser.add_argument(
        "--include-integration",
        action="store_true",
        help="Set PI_TEAM_DISPATCH_INTEGRATION=1 for worker processes",
    )
    parser.add_argument("--durations", type=int, default=0, help="Print N slowest work units")
    parser.add_argument("--timeout", type=float, default=180.0, help="Per-unit timeout in seconds")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
    tests_dir: Path | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    jobs = 1 if args.serial else max(1, int(args.jobs))
    verbosity_args: tuple[str, ...] = ()
    if args.verbose:
        verbosity_args = ("-v",)
    elif args.quiet:
        verbosity_args = ("-q",)

    env = build_worker_env(include_integration=args.include_integration, repo_root=repo_root)
    t_start = time.monotonic()
    units = build_work_units(
        targets=args.targets,
        ignores=args.ignore,
        include_ignored=args.include_ignored,
        repo_root=repo_root,
        tests_dir=tests_dir,
    )
    if not units:
        print("No test units discovered.", file=sys.stderr)
        return 1

    results: list[UnitResult] = []
    if jobs == 1 or len(units) == 1:
        for unit in units:
            results.append(
                run_unit(
                    unit,
                    env=env,
                    timeout=args.timeout,
                    repo_root=repo_root,
                    verbosity_args=verbosity_args,
                )
            )
    else:
        with ThreadPoolExecutor(max_workers=min(jobs, len(units))) as pool:
            futures = {
                pool.submit(
                    run_unit,
                    unit,
                    env=env,
                    timeout=args.timeout,
                    repo_root=repo_root,
                    verbosity_args=verbosity_args,
                ): unit
                for unit in units
            }
            for fut in as_completed(futures):
                results.append(fut.result())

    elapsed = time.monotonic() - t_start
    total_tests = sum(r.tests_run for r in results)
    total_skipped = sum(r.skipped for r in results)
    failures = [r for r in results if r.returncode != 0 or r.timed_out]

    if args.verbose:
        for res in sorted(results, key=lambda r: r.target):
            status = "TIMEOUT" if res.timed_out else ("OK" if res.returncode == 0 else f"FAIL({res.returncode})")
            print(f"{res.target}: {status} ({res.tests_run} tests, {res.skipped} skipped, {res.duration_s:.2f}s)")

    for res in sorted(failures, key=lambda r: r.target):
        header = f"TIMEOUT after {args.timeout:.1f}s" if res.timed_out else f"FAILED (rc={res.returncode})"
        print(f"\n=== {header}: {res.target} ({res.duration_s:.2f}s) ===", file=sys.stderr)
        if res.stdout:
            print(res.stdout, end="" if res.stdout.endswith("\n") else "\n", file=sys.stderr)
        if res.stderr:
            print(res.stderr, end="" if res.stderr.endswith("\n") else "\n", file=sys.stderr)

    if args.durations > 0:
        print(f"\nSlowest {min(args.durations, len(results))} units:")
        for res in sorted(results, key=lambda r: -r.duration_s)[: args.durations]:
            print(f"  {res.duration_s:6.2f}s  {res.target} ({res.tests_run} tests, {res.skipped} skipped)")

    summary = f"Ran {total_tests} tests ({total_skipped} skipped) across {len(results)} units in {elapsed:.2f}s"
    if failures:
        print(f"{summary} — {len(failures)} failed", file=sys.stderr)
        return 1
    if total_tests == 0:
        print(f"{summary} — no tests ran", file=sys.stderr)
        return 1
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
