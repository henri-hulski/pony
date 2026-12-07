"""Sanity checks of the stub package layout (type checking is done by tools/check.py)."""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUBS = ROOT / "pony-stubs"


class TestStubPackage(unittest.TestCase):
    def test_stubs_parse(self) -> None:
        files = sorted(STUBS.rglob("*.pyi"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT)):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_every_directory_is_a_package(self) -> None:
        for path in [STUBS, *(p for p in STUBS.rglob("*") if p.is_dir())]:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertTrue((path / "__init__.pyi").is_file())

    def test_no_source_files(self) -> None:
        self.assertEqual(list(STUBS.rglob("*.py")), [])

    def test_source_revision_recorded(self) -> None:
        text = (ROOT / "SOURCE_REVISION").read_text(encoding="utf-8")
        self.assertIn("commit: ", text)


if __name__ == "__main__":
    unittest.main()
