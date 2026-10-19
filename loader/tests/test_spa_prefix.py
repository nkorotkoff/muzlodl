"""Tests for serving the SPA under a sub-path prefix."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from loader.web.app import rewrite_spa_html

BUILT = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
    <script type="module" crossorigin src="/assets/index-abc.js"></script>
    <link rel="stylesheet" crossorigin href="/assets/index-abc.css">
  </head>
  <body><div id="app"></div></body>
</html>
"""


class TestSpaPrefix(unittest.TestCase):
    def test_assets_rewritten_under_prefix(self):
        html = rewrite_spa_html(BUILT, "/music")
        self.assertIn('src="/music/assets/index-abc.js"', html)
        self.assertIn('href="/music/assets/index-abc.css"', html)
        self.assertNotIn('src="/assets/', html)
        self.assertNotIn('href="/assets/', html)

    def test_base_href_injected(self):
        self.assertIn('<base href="/music/">', rewrite_spa_html(BUILT, "/music"))

    def test_favicon_rewritten(self):
        self.assertIn('href="/music/favicon.svg"', rewrite_spa_html(BUILT, "/music"))

    def test_no_prefix_is_untouched(self):
        self.assertEqual(rewrite_spa_html(BUILT, ""), BUILT)

    def test_existing_base_not_duplicated(self):
        html = '<head><base href="/music/"></head><script src="/assets/a.js"></script>'
        out = rewrite_spa_html(html, "/music")
        self.assertEqual(out.count("<base "), 1)
        self.assertIn('src="/music/assets/a.js"', out)

    def test_already_prefixed_assets_not_double_prefixed(self):
        html = '<script src="/music/assets/a.js"></script>'
        self.assertEqual(rewrite_spa_html(html, "/music"), html)


if __name__ == "__main__":
    unittest.main()
