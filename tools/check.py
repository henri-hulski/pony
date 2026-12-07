#!/usr/bin/env python3
"""Check ``pony-stubs`` together with upstream ``pony``.

Creates a virtual environment with the matching upstream ``pony`` release and
``requirements-dev.txt``, bundles the stubs into a throwaway wheel the way a
distribution such as ``more.pony`` does and installs it, then runs

* pyright and mypy on the stubs themselves, the tools and the tests,
* pyright and mypy on ``tests/consumer_example.py``, which needs the bundled stubs,
* ``mypy.stubtest`` (against upstream ``pony``, with ``stubtest-allowlist.txt``),
* optionally pyright and mypy on the tests and examples of a checkout of the
  annotated Pony tree (``--pony-source``). That tree type-checks without errors
  with its inline annotations, so the stubs must give the same result.

Usage::

    python tools/check.py [--pony-source ../pony] [--venv DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUBS = ROOT / "pony-stubs"
# Directories of the annotated tree that are type-checked against the stubs.
SOURCE_DIRS = {
    "pony/orm/tests": "pony_tests",
    "pony/orm/examples": "pony_examples",
    "pony/utils/tests": "pony_utils_tests",
}
SOURCE_SKIPPED = {"fixtures.py"}  # excluded in the source tree


def pony_version() -> str:
    """Upstream ``pony`` version the stubs describe (see SOURCE_REVISION)."""
    text = (ROOT / "SOURCE_REVISION").read_text(encoding="utf-8")
    match = re.search(r"^pony version: (\S+)$", text, re.MULTILINE)
    if match is None:
        raise SystemExit("SOURCE_REVISION has no 'pony version' line")
    return match.group(1)


def venv_executable(venv: Path, name: str) -> str:
    folder = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    return str(venv / folder / f"{name}{suffix}")


def run(title: str, command: list[str], cwd: Path = ROOT) -> bool:
    print(f"\n=== {title}\n$ {' '.join(command)}", flush=True)
    return subprocess.run(command, cwd=cwd, check=False).returncode == 0


# The packaging a distribution needs to ship the stubs (see README.md).
BUNDLE_PYPROJECT = """\
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "bundle-example"
version = "0"

[tool.setuptools.packages.find]
include = ["bundle_example*", "pony-stubs*"]
"""


def bundle_stubs(pip: list[str], workspace: Path) -> None:
    """Build a wheel that ships the stubs like ``more.pony`` does and install it."""
    project = workspace / "bundle"
    (project / "bundle_example").mkdir(parents=True)
    (project / "bundle_example" / "__init__.py").touch()
    (project / "pyproject.toml").write_text(BUNDLE_PYPROJECT, encoding="utf-8")
    shutil.copytree(STUBS, project / "pony-stubs")
    subprocess.run([*pip, str(project)], check=True)


# Run by the environment's own interpreter: reports what is installed where.
INSPECT_ENVIRONMENT = """\
import importlib.metadata
import importlib.util
import json
import pathlib
import sysconfig

purelib = pathlib.Path(sysconfig.get_paths()["purelib"])
spec = importlib.util.find_spec("pony")
origin = pathlib.Path(spec.origin) if spec and spec.origin else None
print(json.dumps({
    "version": importlib.metadata.version("pony"),
    "pony_in_site_packages": origin is not None and purelib in origin.parents,
    "pony_has_py_typed": (purelib / "pony" / "py.typed").exists(),
    "stubs_installed": (purelib / "pony-stubs").exists(),
    "stub_files": len(list((purelib / "pony-stubs").rglob("*.pyi"))),
}))
"""


def environment_problems(venv: Path) -> list[str]:
    """Why the environment cannot be used to check the stubs (empty if it can)."""
    output = subprocess.run(
        [venv_executable(venv, "python"), "-c", INSPECT_ENVIRONMENT],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = json.loads(output)
    problems: list[str] = []
    if found["version"] != pony_version():
        problems.append(f"pony {found['version']} is installed, not {pony_version()}")
    if not found["pony_in_site_packages"] or found["pony_has_py_typed"]:
        problems.append(
            "pony is not the plain upstream release (editable install or the annotated "
            "branch with py.typed): the stubs would not be used or compared with upstream"
        )
    if not found["stubs_installed"]:
        problems.append("the stubs are not installed")
    elif found["stub_files"] != (expected := len(list(STUBS.rglob("*.pyi")))):
        problems.append(
            f"{found['stub_files']} of {expected} stub files were installed "
            "(check the packaging)"
        )
    return problems


def prepare_environment(venv: Path, workspace: Path) -> None:
    """Create the environment if needed and (re)install what the checks need."""
    if not venv.exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    pip = [venv_executable(venv, "python"), "-m", "pip", "install", "--quiet"]
    # The checkers, and the libraries that pony.flask and pony.orm.integration import
    requirements = str(ROOT / "requirements-dev.txt")
    subprocess.run(
        [*pip, f"pony=={pony_version()}", "typing_extensions", "-r", requirements],
        check=True,
    )
    bundle_stubs([*pip, "--force-reinstall", "--no-deps"], workspace)
    if problems := environment_problems(venv):
        sys.exit(
            f"Cannot check the stubs in {venv}:\n  - "
            + "\n  - ".join(problems)
            + "\nUse a dedicated environment (--venv DIR) or none at all."
        )


# Like the annotated tree: Bottle doesn't ship type information.
SOURCE_MYPY_INI = """\
[mypy]
python_version = 3.11
warn_unused_ignores = True

[mypy-bottle.*]
ignore_missing_imports = True
"""


def prepare_source_workspace(source: Path, workspace: Path) -> None:
    """Copy the tests and examples of the annotated tree next to the stubs.

    They normally live inside the ``pony`` package. Outside of it, ``pony``
    resolves to the installed upstream package with these stubs.
    """
    for directory, name in SOURCE_DIRS.items():
        target = workspace / name
        target.mkdir()
        for path in (source / directory).glob("*.py"):
            if path.name in SOURCE_SKIPPED:
                continue
            text = path.read_text(encoding="utf-8")
            for old, new in ((d.replace("/", "."), n) for d, n in SOURCE_DIRS.items()):
                text = re.sub(rf"\b{re.escape(old)}\b", new, text)
            (target / path.name).write_text(text, encoding="utf-8")
    (workspace / "pyrightconfig.json").write_text(
        '{"include": ["pony_tests", "pony_examples", "pony_utils_tests"],'
        ' "pythonVersion": "3.11"}\n',
        encoding="utf-8",
    )
    (workspace / "mypy.ini").write_text(SOURCE_MYPY_INI, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--pony-source", type=Path, help="annotated Pony checkout")
    parser.add_argument(
        "--venv",
        type=Path,
        help=(
            "environment for the checks, kept between runs (default: a temporary one). "
            "Upstream pony and the stubs are installed into it on every run, so it "
            "should not be your development environment"
        ),
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        # absolute(), not resolve(): a venv's python is a symlink that must stay one
        venv = args.venv.absolute() if args.venv else Path(tmp) / "venv"
        prepare_environment(venv, Path(tmp))
        python = venv_executable(venv, "python")
        pyright = [venv_executable(venv, "pyright"), "--pythonpath", python]
        mypy = [venv_executable(venv, "mypy"), "--python-executable", python]
        example = "tests/consumer_example.py"
        stubtest = [
            python,
            "-m",
            "mypy.stubtest",
            "pony",
            "--ignore-missing-stub",
            "--mypy-config-file",
            "tools/stubtest.ini",
            "--allowlist",
            "stubtest-allowlist.txt",
            # Entries become unused when a difference to upstream goes away.
            "--ignore-unused-allowlist",
        ]

        results = {
            "pyright (stubs, tools and tests)": run("pyright: stubs", pyright),
            "pyright (consumer example)": run("pyright: example", [*pyright, example]),
            "mypy (stubs, tools and tests)": run("mypy: stubs, tools and tests", mypy),
            "mypy (consumer example)": run(
                "mypy: example",
                [*mypy, "--config-file", "tools/mypy-example.ini", example],
            ),
            "stubtest": run("stubtest: stubs vs upstream pony", stubtest),
        }
        if args.pony_source:
            workspace = Path(tmp) / "source-tests"
            workspace.mkdir()
            prepare_source_workspace(args.pony_source.resolve(), workspace)
            results["pyright (tests and examples)"] = run(
                "pyright: tests and examples of the annotated tree",
                [*pyright, "--level", "error"],
                workspace,
            )
            results["mypy (tests and examples)"] = run(
                "mypy: tests and examples of the annotated tree",
                [*mypy, "--config-file", "mypy.ini", *SOURCE_DIRS.values()],
                workspace,
            )
        if args.venv is None:
            shutil.rmtree(venv, ignore_errors=True)

    print("\n=== Summary")
    for name, ok in results.items():
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
