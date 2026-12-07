"""Tests of the rules of tools/generate_stubs.py for default values."""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import generate_stubs


def stub_signature(source: str) -> str:
    """Signature of the first function in *source* as the generator writes it."""
    node = ast.parse(source).body[0]
    assert isinstance(node, ast.FunctionDef)
    module = generate_stubs.ModuleInfo(
        name="pkg.mod",
        path=Path("pkg/mod.py"),
        is_package=False,
        tree=ast.Module([], []),
    )
    builder = generate_stubs.StubBuilder(generate_stubs.Project({}), module)
    return ast.unparse(builder.stub_function(node)).split(":\n")[0]


class TestDefaultValues(unittest.TestCase):
    def test_simple_literals_are_kept(self) -> None:
        for default in (
            "None",
            "True",
            "False",
            "0",
            "-1",
            "1.5",
            "-0.5",
            "'x'",
            "b'x'",
        ):
            with self.subTest(default=default):
                self.assertEqual(
                    stub_signature(f"def f(a: object = {default}) -> None: ..."),
                    f"def f(a: object={default}) -> None",
                )

    def test_keyword_only_defaults(self) -> None:
        self.assertEqual(
            stub_signature("def f(*, a: int = 1, b: str | None = None, c: int): ..."),
            "def f(*, a: int=1, b: str | None=None, c: int)",
        )

    def test_complex_defaults_become_ellipsis(self) -> None:
        for default in (
            "()",
            "(1, 2)",
            "[]",
            "{}",
            "NAME",
            "mod.NAME",
            "int('1')",
            "1 + 2",
            "-x",
            "-True",
            "1j",
            "f'{x}'",
            "'a' 'b'.upper()",
        ):
            with self.subTest(default=default):
                self.assertEqual(
                    stub_signature(f"def f(a: object = {default}) -> None: ..."),
                    "def f(a: object=...) -> None",
                )

    def test_long_strings_become_ellipsis(self) -> None:
        self.assertEqual(
            stub_signature(f"def f(a: str = {'x' * 50!r}): ..."),
            f"def f(a: str={'x' * 50!r})",
        )
        self.assertEqual(
            stub_signature(f"def f(a: str = {'x' * 51!r}): ..."), "def f(a: str=...)"
        )
        self.assertEqual(
            stub_signature(f"def f(a: bytes = {b'x' * 51!r}): ..."),
            "def f(a: bytes=...)",
        )

    def test_unannotated_parameters(self) -> None:
        self.assertEqual(
            stub_signature("def f(a, b=None, c=(), d=0): ..."),
            "def f(a, b=None, c=..., d=0)",
        )


if __name__ == "__main__":
    unittest.main()
