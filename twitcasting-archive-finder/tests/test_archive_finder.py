import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from archive_finder import (
    Candidate,
    Config,
    Stream,
    discover,
    duration_text,
    parse_cdx_lines,
    visible_row,
)


class ArchiveFinderTests(unittest.TestCase):
    def test_parse_cdx_lines_deduplicates_movies_and_ignores_noise(self):
        text = "\n".join(
            [
                '{"url":"http://twitcasting.tv/alice/movie/123","timestamp":"20140101000000"}',
                '{"url":"https://twitcasting.tv/alice/movie/123","timestamp":"20140102000000"}',
                '{"url":"https://example.com/nope","timestamp":"20140102000000"}',
            ]
        )
        self.assertEqual(
            parse_cdx_lines(text, "CC-MAIN-2014-01"),
            [
                Candidate(
                    movie_id="123",
                    url="https://twitcasting.tv/alice/movie/123",
                    source_crawl="CC-MAIN-2014-01",
                    captured_at="20140101000000",
                )
            ],
        )

    def test_duration_text_is_stable_for_long_streams(self):
        self.assertEqual(duration_text(0), "0:00:00")
        self.assertEqual(duration_text(3665), "1:01:05")
        self.assertEqual(duration_text(100 * 3600 + 2), "100:00:02")

    def test_visible_row_keeps_human_columns_blank_and_in_requested_order(self):
        stream = Stream(
            movie_id="123",
            broadcaster_id="999",
            screen_id="alice",
            broadcaster_name="Alice",
            title='A "quoted" title',
            url="http://twitcasting.tv/alice/movie/123",
            duration_seconds=3665,
            created=0,
            is_recorded=True,
            is_protected=False,
            is_membership=False,
        )
        added_at = datetime(2026, 9, 2, 12, 34, tzinfo=ZoneInfo("Asia/Tokyo"))
        row = visible_row(stream, added_at)
        self.assertEqual(row[0], "1970/01/01 09:00")
        self.assertEqual(row[1], "Alice")
        self.assertEqual(
            row[2],
            '=HYPERLINK("https://twitcasting.tv/alice/movie/123","A ""quoted"" title")',
        )
        self.assertEqual(row[3], "")
        self.assertEqual(row[4], "1:01:05")
        self.assertEqual(row[5], "2026/09/02 12:34")
        self.assertEqual(row[6], "alice")
        self.assertEqual(row[7], "")

    def test_commoncrawl_backpressure_repeats_a_page_instead_of_losing_candidates(self):
        class FakeCommonCrawl:
            def collections(self):
                return ["CC-MAIN-2013-20"]

            def number_of_pages(self, crawl):
                return 1

            def page(self, crawl, page):
                return [
                    Candidate("1", "https://twitcasting.tv/a/movie/1", crawl, "x"),
                    Candidate("2", "https://twitcasting.tv/b/movie/2", crawl, "y"),
                ]

        config = Config("sheet", "{}", "id", "secret", "test", max_queue_size=1)
        state = {
            "crawl_position": "0",
            "crawl_id": "CC-MAIN-2013-20",
            "crawl_page": "0",
            "crawl_total_pages": "1",
        }
        accepted, next_state = discover(config, FakeCommonCrawl(), set(), 0, state)
        self.assertEqual([item.movie_id for item in accepted], ["1"])
        self.assertEqual(next_state["crawl_page"], "0")

        config.max_queue_size = 2
        accepted, next_state = discover(
            config, FakeCommonCrawl(), {"1"}, 0, next_state
        )
        self.assertEqual([item.movie_id for item in accepted], ["2"])
        self.assertEqual(next_state["crawl_page"], "1")


if __name__ == "__main__":
    unittest.main()
