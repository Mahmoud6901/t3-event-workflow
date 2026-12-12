"""The public website states the package's current version."""
from pathlib import Path
import re
import tomllib
import unittest

ROOT = Path(__file__).resolve().parent.parent


class SiteTests(unittest.TestCase):
    def test_both_languages_show_the_pyproject_version(self):
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        for page in ("site/index.html", "site/ar/index.html"):
            with self.subTest(page=page):
                tile = re.search(r'<div class="tile tile-version"[^>]*>\s*<p class="tile-big">(.*?)</p>',
                                 (ROOT / page).read_text(encoding="utf-8"), re.S)
                self.assertIsNotNone(tile, "version tile not found")
                self.assertEqual(re.findall(r"\d+\.\d+\.\d+", tile.group(1)), [version])


if __name__ == "__main__":
    unittest.main()
