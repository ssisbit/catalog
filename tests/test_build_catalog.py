import unittest
from unittest.mock import patch

from scripts import build_catalog


class LatestVersionTests(unittest.TestCase):
    def test_prefers_latest_release_tag(self):
        with patch.object(
            build_catalog,
            "http_request_json",
            return_value=({"tag_name": "v2.0.0"}, {}),
        ) as request:
            self.assertEqual(build_catalog.fetch_latest_version("owner", "repo", None), "v2.0.0")
        request.assert_called_once()

    def test_falls_back_to_latest_repository_tag_without_release(self):
        not_found = build_catalog.HttpStatusError(404, "release-url", "Not Found")
        with patch.object(
            build_catalog,
            "http_request_json",
            side_effect=[not_found, ([{"name": "v1.5.0"}], {})],
        ) as request:
            self.assertEqual(build_catalog.fetch_latest_version("owner", "repo", None), "v1.5.0")
        self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
