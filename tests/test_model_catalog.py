import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch

import router

catalog = router._catalog_module


class OfficialCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name) / "models.json"
        self.headers = {"Authorization": "Bearer fixture-openai-auth", "ChatGPT-Account-ID": "fixture-account",
                        "X-Codex-Router-Token": "fixture-local-token", "Cookie": "fixture-cookie",
                        "Proxy-Authorization": "fixture-proxy-auth", "User-Agent": "fixture-codex"}
        self.path = "/v1/models?client_version=0.fixture&target=https://untrusted.invalid"
        self.document = {"models": [{"slug": "gpt-6.2-sol", "visibility": "list", "priority": 1},
                                     {"slug": "gpt-reserve", "visibility": "hide", "priority": 2}]}
        self.opener = Mock()
        self.opener.open.side_effect = lambda *a, **k: io.BytesIO(json.dumps(self.document).encode())

    def fetch(self, headers=None, path=None):
        return catalog.official_catalog(self.cache, self.headers if headers is None else headers,
                                        self.path if path is None else path, self.opener)

    def test_credentials_and_query_go_only_to_pinned_official_url(self):
        self.assertEqual(self.fetch(), self.document)
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url,
                         "https://chatgpt.com/backend-api/codex/models?client_version=0.fixture")
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers["authorization"], self.headers["Authorization"])
        self.assertEqual(headers["chatgpt-account-id"], "fixture-account")
        self.assertFalse(set(headers) & {"cookie", "x-codex-router-token", "proxy-authorization"})
        self.assertIsNone(catalog.NoRedirect().redirect_request(None, None, 302, "", {},
                                                              "https://untrusted.invalid"))

    def test_refresh_discovers_new_model_without_binary_update(self):
        with patch.object(catalog.time, "time", return_value=1000):
            self.fetch()
            self.fetch()
        self.assertEqual(self.opener.open.call_count, 1)
        self.document["models"].append({"slug": "gpt-6.2-astra", "visibility": "list"})
        with patch.object(catalog.time, "time", return_value=1301):
            refreshed = self.fetch()
        self.assertIn("gpt-6.2-astra", [m["slug"] for m in refreshed["models"]])
        self.assertEqual(self.opener.open.call_count, 2)

    def test_offline_refresh_retains_last_official_catalog(self):
        with patch.object(catalog.time, "time", return_value=1000):
            first = self.fetch()
        self.opener.open.side_effect = urllib.error.URLError("fixture offline")
        with patch.object(catalog.time, "time", return_value=1301):
            self.assertEqual(self.fetch(), first)

    def test_cache_is_private_and_contains_no_raw_credentials(self):
        self.fetch()
        path = self.cache.with_suffix(".official.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for value in self.headers.values():
            self.assertNotIn(value, path.read_text())

    def test_cache_is_not_reused_after_account_token_or_version_change(self):
        self.fetch()
        self.opener.open.side_effect = urllib.error.URLError("fixture offline")
        for key in ("Authorization", "ChatGPT-Account-ID"):
            headers = dict(self.headers)
            headers[key] += "-different"
            self.assertIsNone(self.fetch(headers=headers))
        self.assertIsNone(self.fetch(path="/v1/models?client_version=different"))

    def test_anonymous_request_does_not_read_authenticated_cache_or_call_upstream(self):
        self.fetch()
        self.opener.reset_mock()
        self.assertIsNone(self.fetch(headers={}))
        self.opener.open.assert_not_called()

    def test_malformed_refresh_preserves_good_cache(self):
        with patch.object(catalog.time, "time", return_value=1000):
            first = self.fetch()
        path = self.cache.with_suffix(".official.json")
        saved = path.read_bytes()
        for document in ({"models": []}, {"models": [{"slug": "x"}, {"slug": "x"}]}, []):
            self.document = document
            with patch.object(catalog.time, "time", return_value=1301):
                self.assertEqual(self.fetch(), first)
            self.assertEqual(path.read_bytes(), saved)

    def test_merge_preserves_official_visibility_metadata_and_input(self):
        original = copy.deepcopy(self.document)
        additions = {slug: {"slug": slug, "context_window": 1048576} for slug in router.COMPANY_ROUTES}
        merged = catalog.merge_catalog(self.document, additions)
        self.assertEqual(merged["models"][:2], original["models"])
        self.assertEqual(self.document, original)
        self.assertTrue(all(m["visibility"] == "list" for m in merged["models"][2:]))

    def test_official_cache_does_not_depend_on_bundled_binary(self):
        server = Mock(catalog_cache=self.cache, catalog_binary=Path(self.temp.name) / "missing-codex",
                      catalog_additions={slug: {"slug": slug} for slug in router.COMPANY_ROUTES},
                      opener=self.opener)
        with patch.object(router.subprocess, "run", side_effect=AssertionError("must not run bundled CLI")):
            result = router.catalog_payload(server, self.headers, self.path)
        self.assertEqual(result["models"][:2], self.document["models"])


if __name__ == "__main__":
    unittest.main()
