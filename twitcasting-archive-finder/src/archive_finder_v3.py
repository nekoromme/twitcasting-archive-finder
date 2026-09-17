from __future__ import annotations

import logging
import os
import random
import sys
import time
from typing import Any

import archive_finder_v2 as v2
from archive_finder import Candidate, RetryLater, parse_cdx_lines

LOG = logging.getLogger("archive_finder_v3")


class RobustCommonCrawlDomainClient(v2.CommonCrawlDomainClient):
    """Common Crawl client tolerant of sparse pages and temporary overload."""

    def _get(self, params: list[tuple[str, str]], *, allow_404: bool = False):
        url = f"https://index.commoncrawl.org/{self._active_crawl}-index"
        delays = [0.0, 15.0, 45.0]
        last_status = 0
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                LOG.warning("Common Crawl retry %s after %.0fs", attempt, delay)
                time.sleep(delay + random.uniform(0, 2.0))
            response = self.http.session.get(url, params=params, timeout=(10, 90))
            last_status = response.status_code
            if response.status_code == 404 and allow_404:
                LOG.info("Common Crawl sparse page returned 404; treating it as empty")
                return None
            if response.status_code in {429, 502, 503, 504}:
                continue
            if response.status_code == 400 and allow_404:
                # 400を無条件に「空」と扱うと、検索条件の不具合を隠してしまう。
                # 現在の総ページ数を再取得し、範囲外と確認できた場合だけ復旧する。
                requested_page = int(dict(params)["page"])
                current_pages = self.number_of_pages(self._active_crawl)
                if requested_page >= current_pages:
                    raise v2.CrawlPageOutOfRange(current_pages)
            if response.status_code >= 400:
                # 次回の原因調査に必要な索引名・ページ・サーバーの説明を残す。
                LOG.error("Common Crawl %s page=%s HTTP %s: %s",
                          self._active_crawl, dict(params).get("page", "metadata"),
                          response.status_code, response.text[:500])
            response.raise_for_status()
            return response
        raise RetryLater(f"Common Crawl temporary error after retries: HTTP {last_status}")

    def number_of_pages(self, crawl: str) -> int:
        self._active_crawl = crawl
        response = self._get(self.params() + [("showNumPages", "true")])
        if response is None:
            return 0
        payload: Any = response.json()
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        # 不正な応答を0ページと誤認して索引を飛ばさない。
        if not isinstance(payload, dict) or "pages" not in payload:
            raise RetryLater("Common Crawl page count response is missing pages")
        pages = int(payload["pages"])
        if pages < 0:
            raise RetryLater("Common Crawl page count must not be negative")
        LOG.info("Common Crawl %s: %s pages", crawl, pages)
        return max(0, pages)

    def page(self, crawl: str, page: int, max_movie_id: int) -> list[Candidate]:
        self._active_crawl = crawl
        response = self._get(self.params() + [("page", str(page))], allow_404=True)
        if response is None:
            return []
        candidates = parse_cdx_lines(response.text, crawl)
        old = [
            candidate
            for candidate in candidates
            if candidate.movie_id.isdigit() and int(candidate.movie_id) <= max_movie_id
        ]
        LOG.info(
            "Common Crawl %s page %s: movie URLs=%s, old-range=%s",
            crawl,
            page,
            len(candidates),
            len(old),
        )
        return old


def main() -> int:
    # v2.run resolves this module-global class at runtime; replacing it keeps the
    # already-tested Sheet/TwitCasting/filter logic while hardening only CC I/O.
    v2.CommonCrawlDomainClient = RobustCommonCrawlDomainClient
    return v2.main()


if __name__ == "__main__":
    sys.exit(main())
