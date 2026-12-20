"""Regression test: static assets must force browser revalidation.

Without a Cache-Control header browsers apply heuristic caching and keep
serving stale JavaScript after a deploy — this bit once in production: a
frontend fix did not show up because the asset URLs were unchanged and the
browser cache was still fresh. The static mounts in main.py therefore send
Cache-Control: no-cache, so browsers revalidate via ETag on every load.
"""

import unittest

from fastapi.testclient import TestClient

from wbforms.main import app

_VERSIONED_ASSET = "/static-sxrm-20261220/js/app.js"


class TestStaticCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_static_assets_send_no_cache(self):
        for path in (
            _VERSIONED_ASSET,
            "/static/js/app.js",
            "/static/images/saebig_logo.svg",
        ):
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers.get("cache-control"), "no-cache")

    def test_etag_revalidation_returns_304_still_with_no_cache(self):
        r = self.client.get(_VERSIONED_ASSET)
        etag = r.headers["etag"]
        r2 = self.client.get(_VERSIONED_ASSET, headers={"If-None-Match": etag})
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.headers.get("cache-control"), "no-cache")

    def test_index_shell_is_not_stored(self):
        r = self.client.get("/")
        self.assertIn("no-store", r.headers.get("cache-control", ""))


if __name__ == "__main__":
    unittest.main()
