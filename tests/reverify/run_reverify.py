"""Independent pure-code re-verification runner for math-study-workbench (C1/C2/R1-R7).

Usage:
    python tests/reverify/run_reverify.py
    python tests/reverify/run_reverify.py --include-project-tests
    python tests/reverify/run_reverify.py --target <path> --include-project-tests
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple

REVERIFY_DIR = Path(__file__).resolve().parent
DEFAULT_TARGET = REVERIFY_DIR.parents[1]


def _run_step(name: str, cmd: List[str], cwd: Path, env: dict) -> Tuple[str, int]:
    print(f"\n=== [{name}] ===")
    print("CMD:", " ".join(cmd))
    completed = subprocess.run(cmd, cwd=str(cwd), env=env, check=False)
    status = "PASS" if completed.returncode == 0 else f"FAIL (exit {completed.returncode})"
    print(f"=== [{name}] -> {status} ===")
    return name, completed.returncode


def main(argv: List[str] | None = None) -> int:
    default_target = os.environ.get("WORKBENCH_DIR") or str(DEFAULT_TARGET)
    parser = argparse.ArgumentParser(description="Run independent C1/C2/R1-R7 re-verification checks.")
    parser.add_argument(
        "--target",
        default=default_target,
        help="Target project directory (default: WORKBENCH_DIR env or relative project root)",
    )
    parser.add_argument(
        "--include-project-tests",
        action="store_true",
        help="Also run target project's py_compile, node --check, unittest, and test_math_render.mjs",
    )
    args = parser.parse_args(argv)

    target = Path(args.target).resolve()
    if not target.is_dir():
        sys.stderr.write(f"Target directory not found: {target}\n")
        return 2

    env = os.environ.copy()
    env["WORKBENCH_DIR"] = str(target)

    steps: List[Tuple[str, List[str], Path]] = []
    if args.include_project_tests:
        steps.extend(
            [
                ("project_py_compile", [sys.executable, "-m", "py_compile", "server.py", "db.py", "review_engine.py"], target),
                ("project_node_check_api", ["node", "--check", "web/api.js"], target),
                ("project_node_check_math", ["node", "--check", "web/math-render.js"], target),
                ("project_node_check_app", ["node", "--check", "web/app.js"], target),
                ("project_unittest", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"], target),
                ("project_node_math_test", ["node", "--test", "tests/test_math_render.mjs"], target),
            ]
        )

    steps.extend(
        [
            ("reverify_backend_unittest", [sys.executable, "-m", "unittest", "discover", "-s", str(REVERIFY_DIR), "-p", "verify_*.py", "-v"], REVERIFY_DIR),
            ("reverify_math_render", ["node", "--test", str(REVERIFY_DIR / "verify_math_render.mjs")], REVERIFY_DIR),
            ("reverify_frontend_state", ["node", "--test", str(REVERIFY_DIR / "verify_frontend_state.mjs")], REVERIFY_DIR),
        ]
    )

    results: List[Tuple[str, int]] = []
    for name, cmd, cwd in steps:
        results.append(_run_step(name, cmd, cwd, env))

    print("\n" + "=" * 56)
    print("SUMMARY")
    print("=" * 56)
    failed = 0
    for name, rc in results:
        tag = "PASS" if rc == 0 else f"FAIL ({rc})"
        if rc != 0:
            failed += 1
        print(f"  {name:<30} {tag}")
    print("=" * 56)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
