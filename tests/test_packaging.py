"""Every module at the repo root must be in pyproject's py-modules.

Twice now a new module (ocr_layout, then archive) was usable from the checkout and
missing from an installed wheel, so the image job failed only after release.
"""
import pathlib
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PyModules(unittest.TestCase):
    def test_every_root_module_is_listed(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        listed = set(config["tool"]["setuptools"]["py-modules"])
        on_disk = {path.stem for path in ROOT.glob("*.py")}
        missing = sorted(on_disk - listed)
        self.assertEqual(missing, [], "modules missing from py-modules: %s" % missing)

    def test_no_listed_module_is_missing_on_disk(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        listed = set(config["tool"]["setuptools"]["py-modules"])
        on_disk = {path.stem for path in ROOT.glob("*.py")}
        self.assertEqual(sorted(listed - on_disk), [])


if __name__ == "__main__":
    unittest.main()
