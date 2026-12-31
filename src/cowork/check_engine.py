from __future__ import annotations

import contextlib
import io
import json
import math
import os
import site
import subprocess
import sys
import sysconfig
import tempfile
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, quota, swift_cache

_DEFAULTS = {"tests/test_pill.py": 30.0, "tests/test_cowork_mcp.py": 16.5,
             "tests/test_project_verification.py": 16.0}
_COUNTS = ("ran", "failures", "errors", "skipped", "unexpected_successes")


def _cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _cases(test)
        else:
            yield test


def freeze(suite, root):
    groups = {}
    for test in _cases(suite):
        module = sys.modules[type(test).__module__]
        path = str(Path(module.__file__).resolve().relative_to(root))
        groups.setdefault(path, []).append(test.id())
    ids = _ids(groups)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("empty or duplicate test IDs")
    return groups


def _ids(groups):
    return [name for names in groups.values() for name in names]


def shards(groups, workers, history):
    buckets = [{} for _ in range(min(workers, len(groups)))]
    totals = [0.0] * len(buckets)

    def weight(path):
        value = history.get(path)
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return value
        return _DEFAULTS.get(path, 1.0)

    for path in sorted(groups, key=weight, reverse=True):
        i = totals.index(min(totals))
        buckets[i][path] = groups[path]
        totals[i] += weight(path)
    return buckets


class _Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed_ids = []
        self.durations = {}

    def startTest(self, test):
        self.executed_ids.append(test.id())
        self.started = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        self.durations[test.id()] = time.perf_counter() - self.started
        super().stopTest(test)


def _empty():
    return dict.fromkeys(_COUNTS, 0) | dict(executed_ids=[], file_durations={}, output="", stderr="",
                                         returncode=1, swift_cache=swift_cache.stats())


def run_suite(suite, groups):
    start = time.perf_counter()
    output, stderr = io.StringIO(), io.StringIO()
    with swift_cache.proxy() as stats, contextlib.redirect_stdout(output), contextlib.redirect_stderr(stderr):
        result = unittest.TextTestRunner(stream=stderr, verbosity=2, resultclass=_Result).run(suite)
    if not result.testsRun:
        stderr.write("unittest discovery ran 0 tests\n")
    if result.skipped:
        stderr.write("skipped tests are forbidden in check\n")
    ok = result.testsRun and result.wasSuccessful() and not result.skipped
    durations = getattr(result, "durations", {})
    return dict(ran=result.testsRun, skipped=len(result.skipped), failures=len(result.failures),
                errors=len(result.errors), unexpected_successes=len(result.unexpectedSuccesses),
                returncode=0 if ok else 1, executed_ids=getattr(result, "executed_ids", []),
                file_durations={p: sum(durations.get(i, 0) for i in ids) for p, ids in groups.items()},
                output=output.getvalue(), stderr=stderr.getvalue(), swift_cache=stats,
                duration_ms=round((time.perf_counter() - start) * 1000, 1))


def _write_user_site_pth(root, base):
    user_site = site.getusersitepackages()
    if not user_site:
        return
    packages = Path(user_site).resolve()
    if (not packages.is_dir() or packages.is_relative_to(root.resolve())
            or any(c in str(packages) for c in (os.pathsep, "\n", "\r"))):
        return
    if hasattr(sysconfig, "get_preferred_scheme"):
        scheme = sysconfig.get_preferred_scheme("user")
    elif os.name == "nt":
        scheme = "nt_user"
    elif sys.platform == "darwin" and getattr(sys, "_framework", None):
        scheme = "osx_framework_user"
    else:
        scheme = "posix_user"
    local = Path(sysconfig.get_path("purelib", scheme, vars={"userbase": str(base)})).resolve()
    if local.is_relative_to(base.resolve()):
        local.mkdir(mode=0o700, parents=True, exist_ok=True)
        (local / "cowork.pth").write_text(str(packages) + "\n", encoding="utf-8")


def _worker(root, groups, folder):
    env = os.environ.copy()
    for name in ("ACTIVE_PM", "SESSIONS_FILE", "TASK_SESSIONS_FILE", "USAGE_FILE", "MONITOR_DIR",
                 "PROVIDER_QUOTA_CACHE", "JOB_ATTEMPT_ID"):
        env.pop("COWORK_" + name, None)
    for name in ("home", "tmp", "state"):
        (folder / name).mkdir(mode=0o700)
    base = folder / "home" / ".local"
    env["PYTHONUSERBASE"] = str(base)
    if site.ENABLE_USER_SITE:
        with contextlib.suppress(AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _write_user_site_pth(root, base)
    env.update(HOME=str(folder / "home"), TMPDIR=str(folder / "tmp"),
               COWORK_STATE_DIR=str(folder / "state"), COWORK_QUOTA_FILE=str(folder / "state/quota.json"),
               COWORK_MCP_PID_FILE=str(folder / "state/mcp.pid"), COWORK_CHECK_WORKERS="1", COWORK_IN_CHECK_WORKER="1",
               COWORK_NO_VERIFY_REUSE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONSAFEPATH="1",
               PYTHONPATH=os.pathsep.join(str(root / d) for d in (".", "src", "tests", "tools")))
    if not env.get("COWORK_SWIFT_CACHE_DIR"):
        store = Path(env.get("COWORK_VERIFICATION_DIR") or Path.home() / ".cowork-verification-v1")
        env["COWORK_SWIFT_CACHE_DIR"] = str((store / "swift-cache").absolute())
    manifest = folder / "manifest.json"
    result = folder / "result.json"
    manifest.write_text(json.dumps(dict(test_ids=_ids(groups), groups=groups)))
    proc = subprocess.run([sys.executable, "-B", "-m", "cowork.check_engine", str(manifest), str(result)],
                          cwd=root, env=env, capture_output=True, text=True, errors="replace")
    row = json.loads(result.read_text()) if result.is_file() else _empty()
    row["stderr"] += proc.stderr
    row["output"] += proc.stdout
    if proc.returncode or not result.is_file():
        row["returncode"] = 1
        row["stderr"] += f"worker exit {proc.returncode}\n"
    return row


def merge(groups, buckets, rows):
    result = _empty()
    expected = _ids(groups)
    ok = bool(expected) and len(expected) == len(set(expected)) and len(rows) == len(buckets)
    for bucket, row in zip(buckets, rows):
        for name in _COUNTS:
            if type(row[name]) is not int or row[name] < 0:
                raise ValueError(f"invalid worker {name}")
            result[name] += row[name]
        if (type(row["returncode"]) is not int or row["returncode"] != 0 or row["executed_ids"] != _ids(bucket)
                or row["ran"] != len(_ids(bucket)) or any(row[k] for k in _COUNTS[1:])):
            ok = False
        result["executed_ids"].extend(row["executed_ids"])
        result["file_durations"].update(row["file_durations"])
        for name in ("stderr", "output"):
            result[name] += row[name]
        for metric in ("hits", "misses"):
            result["swift_cache"][metric] += row["swift_cache"][metric]
            for mode, values in row["swift_cache"]["modes"].items():
                dest = result["swift_cache"]["modes"].setdefault(mode, dict(hits=0, misses=0))
                dest[metric] += values[metric]
    actual = result["executed_ids"]
    if ok and result["ran"] == len(actual) == len(expected) and set(actual) == set(expected):
        result["returncode"] = 0
    else:
        result["stderr"] += "worker failure or test ID/count mismatch\n"
    return result


def execute(root, files, workers, original_discover, green):
    count = int(os.getenv("COWORK_CHECK_WORKERS") or min(4, os.cpu_count() or 1)) if workers is None else workers
    if type(count) is not int or count < 1:
        raise ValueError("workers must be a positive integer")
    patched = unittest.TestLoader.discover is not original_discover
    parallel = (count > 1 and len(files) > 1 and root == config.ROOT and not patched
                and os.getenv("COWORK_IN_CHECK_WORKER") != "1")
    rows = []
    try:
        loader = unittest.TestLoader()
        suite = unittest.TestSuite()
        for folder in (root / "tests", root / "tools"):
            if folder.is_dir():
                suite.addTests(loader.discover(str(folder), pattern="test_*.py", top_level_dir=str(folder)))
        if loader.errors and not patched:
            raise ValueError("\n".join(loader.errors))
        groups = {"discovered": [test.id() for test in _cases(suite)]} if patched else freeze(suite, root)
        if parallel:
            try:
                history = json.loads((swift_cache.store() / "check_timings.json").read_text())
            except (OSError, ValueError):
                history = {}
            buckets = shards(groups, count, history if isinstance(history, dict) else {})
            with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(len(buckets)) as pool:
                jobs = [pool.submit(_worker, root, b, Path(tempfile.mkdtemp(dir=tmp)).resolve()) for b in buckets]
                rows = [job.result() for job in jobs]
            result = merge(groups, buckets, rows)
        else:
            rows = [run_suite(suite, groups)]
            result = merge(groups, [groups], rows)
        if green and parallel and not result["returncode"]:
            try:
                swift_cache.atomic(swift_cache.store() / "check_timings.json", json.dumps(result["file_durations"]).encode())
            except (OSError, ValueError) as exc:
                result["stderr"] += f"timings unavailable: {exc}\n"
    except Exception:
        result = _empty()
        result["stderr"] = traceback.format_exc()
    result.update(runner="unittest", files=len(files), workers=len(rows) or 1, parallel=parallel,
                  shard_durations_ms=[r.get("duration_ms", 0) for r in rows])
    return result


def main():
    quota._TEST_SUITE_ACTIVE = True
    manifest = json.loads(Path(sys.argv[1]).read_text())
    suite = unittest.TestLoader().loadTestsFromNames(manifest["test_ids"])
    row = run_suite(suite, manifest["groups"])
    Path(sys.argv[2]).write_text(json.dumps(row))
    return row["returncode"]


if __name__ == "__main__":
    sys.exit(main())
