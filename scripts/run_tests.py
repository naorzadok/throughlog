"""Run every test and every scenario, in parallel, from any folder.

    python scripts/run_tests.py                      # everything
    python scripts/run_tests.py --without-optional   # as if psutil, watchdog, ... were not installed

Each test module gets its own process, so one slow module does not hold up the rest and no test
can depend on what another left behind. Any failure, and any module that ran no tests at all,
makes the exit code 1.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: Import names of the packages in pyproject's `[capture]` extra.
OPTIONAL = ("psutil", "watchdog", "uiautomation", "keyboard", "pyperclip", "pystray", "PIL")

#: Bigger than this and a module is run class by class. Every class still runs.
SPLIT_BYTES = 50_000

_BLOCK = ("import runpy, sys\n"
          f"for name in {OPTIONAL!r}: sys.modules[name] = None\n"
          "sys.argv = sys.argv[1:]\n"
          "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)\n")


def targets(tests_dir: Path) -> list[str]:
    """Every `tests.test_*` module, largest first; the largest are split into their classes."""
    out: list[str] = []
    for path in sorted(tests_dir.glob("test_*.py"), key=lambda p: -p.stat().st_size):
        name = f"tests.{path.stem}"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        classes = [c.name for c in tree.body if isinstance(c, ast.ClassDef)
                   and any(isinstance(f, ast.FunctionDef) and f.name.startswith("test")
                           for f in c.body)]
        # A module with its own set-up or loader hook must run whole, or the hook is skipped.
        whole = any(isinstance(n, ast.FunctionDef)
                    and n.name in ("load_tests", "setUpModule", "tearDownModule") for n in tree.body)
        inherits = any(isinstance(c, ast.ClassDef) and c.name not in classes and any(
            isinstance(b, ast.Name) and b.id in classes for b in c.bases) for c in tree.body)
        if len(source) > SPLIT_BYTES and classes and not whole and not inherits:
            out += [f"{name}.{c}" for c in classes]
        else:
            out.append(name)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--without-optional", action="store_true",
                    help="block the optional packages, to prove the core works without them")
    ap.add_argument("--jobs", type=int, default=min(10, max(2, (os.cpu_count() or 2) - 2)))
    args = ap.parse_args(argv)

    python = [sys.executable, "-c", _BLOCK] if args.without_optional else [sys.executable, "-m"]
    jobs = [("scenarios", [*python, "sim.simulator", "--all"])]
    jobs += [(t, [*python, "unittest", t]) for t in targets(ROOT / "tests")]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    def run(job: tuple[str, list[str]]) -> tuple[str, int, str, float]:
        started = time.time()
        done = subprocess.run(job[1], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return job[0], done.returncode, done.stdout.decode("utf-8", "replace"), time.time() - started

    started = time.time()
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        results = list(pool.map(run, jobs))

    total, failed, scenarios = 0, [], "no scenarios"
    for name, code, text, _ in results:
        if name == "scenarios":
            found = re.findall(r"\d+/\d+ scenarios", text)
            scenarios = found[-1] if found else scenarios
            ok = code == 0 and bool(found)
        else:
            ran = re.search(r"^Ran (\d+) tests?", text, re.M)
            total += int(ran[1]) if ran else 0
            ok = code == 0 and ran is not None and int(ran[1]) > 0
        if not ok:
            failed.append(name)
            at = text.find("=" * 70)
            print(f"\n##### {name}\n{text[at:at + 6000] if at >= 0 else text[-3000:]}")
    slow = ", ".join(f"{n} {s:.0f}s" for n, _, _, s in sorted(results, key=lambda r: -r[3])[:3])
    print(f"{total} tests, {scenarios}, {time.time() - started:.0f}s (slowest: {slow})")
    print("FAILED: " + ", ".join(failed) if failed else "ALL PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
