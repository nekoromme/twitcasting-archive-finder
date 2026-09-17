import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive_finder import Candidate, Config, RetryLater
from archive_finder_v2 import CrawlPageOutOfRange, discover_blocks
from archive_finder_v3 import RobustCommonCrawlDomainClient


def response(status, payload=None):
    result = Mock(status_code=status, text="server error")
    result.json.return_value = payload
    if status >= 400:
        result.raise_for_status.side_effect = RuntimeError("HTTP error")
    return result


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = Config("sheet", "{}", "id", "secret", "test")
        self.session = Mock()
        self.client = RobustCommonCrawlDomainClient(
            self.config, SimpleNamespace(session=self.session)
        )

    def test_confirmed_out_of_range_is_recoverable(self):
        self.session.get.side_effect = [response(400), response(200, {"pages": 22})]
        with self.assertRaises(CrawlPageOutOfRange):
            self.client.page("CC-MAIN-2026-08", 22, 336000000)

    def test_unrelated_bad_request_is_not_hidden(self):
        self.session.get.side_effect = [response(400), response(200, {"pages": 30})]
        with self.assertRaisesRegex(RuntimeError, "HTTP error"):
            self.client.page("CC-MAIN-2026-08", 22, 336000000)

    def test_invalid_metadata_does_not_skip_index(self):
        self.session.get.side_effect = [response(400), response(200, {"error": "busy"})]
        with self.assertRaises(RetryLater):
            self.client.page("CC-MAIN-2026-08", 22, 336000000)

    def test_sparse_page_still_returns_empty(self):
        self.session.get.return_value = response(404)
        self.assertEqual(self.client.page("CC-MAIN-2026-08", 2, 336000000), [])
        self.assertEqual(self.session.get.call_count, 1)

    @patch("archive_finder_v2.time.sleep")
    @patch.dict("os.environ", {"CC_BLOCKS_PER_RUN": "6"})
    def test_recovery_keeps_candidates_and_advances_saved_state(self, sleep):
        crawl = Mock()
        crawl.collections.return_value = ["CC-MAIN-2026-08", "CC-MAIN-2026-04"]
        item = Candidate("123", "https://twitcasting.tv/a/movie/123", "CC-MAIN-2026-08", "x")
        crawl.page.side_effect = [[item], CrawlPageOutOfRange(22)]
        state = {"crawl_position": "0", "crawl_id": "CC-MAIN-2026-08",
                 "crawl_page": "21", "crawl_total_pages": "30"}
        accepted, updated = discover_blocks(self.config, crawl, set(), 0, state)
        self.assertEqual(accepted, [item])
        self.assertEqual(updated["crawl_id"], "CC-MAIN-2026-04")
        self.assertEqual(updated["crawl_page"], "0")
        self.assertEqual(updated["crawl_total_pages"], "0")


if __name__ == "__main__":
    unittest.main()
