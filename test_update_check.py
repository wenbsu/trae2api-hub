# -*- coding: utf-8 -*-
"""Version-check fallback regression tests."""
import unittest
from unittest import mock

import trae_proxy


class FakeResponse:
    def __init__(self, payload):
        self.body = (trae_proxy.json.dumps(payload)).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


class UpdateCheckTests(unittest.TestCase):
    def test_jsdelivr_versions_select_highest_semver(self):
        with mock.patch.object(trae_proxy, "VERSION", "1.7.4"):
            info = trae_proxy._jsdelivr_release_info({"versions": [
                {"version": "1.7.4"}, {"version": "v1.7.5"},
                {"version": "1.6.0"},
            ]})
        self.assertEqual(info["latest"], "v1.7.5")
        self.assertTrue(info["has_update"])
        self.assertEqual(info["source"], "jsdelivr")

    def test_check_for_update_falls_back_to_jsdelivr(self):
        github_payload = {}
        jsdelivr_payload = {"versions": [{"version": "1.7.5"}]}
        with mock.patch.object(trae_proxy, "VERSION", "1.7.4"), \
                mock.patch.object(trae_proxy.urllib.request, "urlopen") as opener, \
                mock.patch.object(trae_proxy, "validate_public_http_url",
                                  side_effect=lambda url: url), \
                mock.patch.object(trae_proxy, "_update_cache", {"at": 0, "data": None}):
            opener.side_effect = [OSError("GitHub unreachable"),
                                  FakeResponse(jsdelivr_payload)]
            info = trae_proxy.check_for_update(force=True)
        self.assertEqual(opener.call_count, 2)
        self.assertTrue(info["ok"])
        self.assertEqual(info["latest"], "v1.7.5")
        self.assertEqual(info["source"], "jsdelivr")
        self.assertEqual(info["url"], trae_proxy.UPDATE_RELEASE_URL + "/tag/v1.7.5")

    def test_check_for_update_uses_github_first(self):
        github_payload = {"tag_name": "v1.7.5", "html_url": "https://example.com/r"}
        with mock.patch.object(trae_proxy, "VERSION", "1.7.4"), \
                mock.patch.object(trae_proxy.urllib.request, "urlopen") as opener, \
                mock.patch.object(trae_proxy, "validate_public_http_url",
                                  side_effect=lambda url: url), \
                mock.patch.object(trae_proxy, "_update_cache", {"at": 0, "data": None}):
            opener.return_value = FakeResponse(github_payload)
            info = trae_proxy.check_for_update(force=True)
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(info["ok"])
        self.assertEqual(info["latest"], "v1.7.5")
        self.assertEqual(info["source"], "github")


if __name__ == "__main__":
    unittest.main(verbosity=2)
