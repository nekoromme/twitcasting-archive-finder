from __future__ import annotations

import json
import logging
import os
import random
import sys
import time
from datetime import datetime, timezone
from typing import Any

from archive_finder import (
    Candidate,
    Config,
    GoogleSheetsClient,
    Http,
    RetryLater,
    TwitCastingClient,
    now_jst,
    notify_critical,
    parse_cdx_lines,
    rows_as_dict,
    state_from_rows,
    validate_schema,
    visible_row,
)

LOG = logging.getLogger("archive_finder_v2")

# 2017-01-01の動画番号が約335,347,800だったため、少し余裕を持って候補段階で絞る。
# 最終判定は必ずAPIのcreated日時で行うので、この値は単なる負荷軽減用。
DEFAULT_MAX_MOVIE_ID = 336_000_000
# 2016-12-31 23:59:59 JST = 2016-12-31 14:59:59 UTC
DEFAULT_MAX_CREATED = int(datetime(2016, 12, 31, 14, 59, 59, tzinfo=timezone.utc).timestamp())
DEFAULT_MIN_DURATION = 60


class CrawlPageOutOfRange(RuntimeError):
    """The server confirmed that a saved page is beyond the current index."""

    def __init__(self, total_pages: int) -> None:
        super().__init__(f"Common Crawl page is outside {total_pages} current pages")
        self.total_pages = total_pages


class CommonCrawlDomainClient:
    COLLINFO = "https://index.commoncrawl.org/collinfo.json"

    def __init__(self, config: Config, http: Http) -> None:
        self.config = config
        self.http = http

    def collections(self) -> list[str]:
        payload = self.http.get(self.COLLINFO).json()
        names = [
            str(item["id"])
            for item in payload
            if str(item.get("id", "")).startswith("CC-MAIN-")
        ]
        names = [name for name in names if crawl_year(name) >= self.config.cc_start_year]
        # 新しい索引には「今もリンクが生きている古い録画」が多く、最初の収率が高い。
        return sorted(set(names), key=crawl_sort_key, reverse=True)

    def params(self) -> list[tuple[str, str]]:
        # ドメイン検索したうえで/movie/<数字>だけをIndex Server側で絞る。
        # これならtwitcasting.tv全体の巨大レスポンスを転送せずに済む。
        return [
            ("url", "twitcasting.tv"),
            ("matchType", "domain"),
            ("output", "json"),
            ("fl", "url,timestamp"),
            ("filter", "=status:200"),
            ("filter", r"~url:https?://(?:www\.)?twitcasting\.tv/[^/]+/movie/[0-9]+"),
            ("collapse", "urlkey"),
            ("pageSize", str(self.config.commoncrawl_page_size)),
        ]

    def number_of_pages(self, crawl: str) -> int:
        response = self.http.get(
            f"https://index.commoncrawl.org/{crawl}-index",
            params=self.params() + [("showNumPages", "true")],
        )
        payload: Any = response.json()
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        pages = int(payload.get("pages", 0)) if isinstance(payload, dict) else 0
        LOG.info("Common Crawl %s: %s pages", crawl, pages)
        return max(0, pages)

    def page(self, crawl: str, page: int, max_movie_id: int) -> list[Candidate]:
        response = self.http.get(
            f"https://index.commoncrawl.org/{crawl}-index",
            params=self.params() + [("page", str(page))],
        )
        candidates = parse_cdx_lines(response.text, crawl)
        old = [c for c in candidates if c.movie_id.isdigit() and int(c.movie_id) <= max_movie_id]
        LOG.info(
            "Common Crawl %s page %s: movie URLs=%s, old-range=%s",
            crawl,
            page,
            len(candidates),
            len(old),
        )
        return old


def crawl_year(crawl: str) -> int:
    try:
        return int(crawl.split("-")[2])
    except (IndexError, ValueError):
        return 0


def crawl_sort_key(crawl: str) -> tuple[int, int, str]:
    parts = crawl.split("-")
    try:
        return int(parts[2]), int(parts[3]), crawl
    except (IndexError, ValueError):
        return 0, 0, crawl


def choose_state(collections: list[str], state: dict[str, str]) -> tuple[int, str, int, int]:
    if not collections:
        raise RetryLater("No Common Crawl collections are available")
    position = int(state.get("crawl_position") or 0)
    position = max(0, min(position, len(collections) - 1))
    crawl = collections[position]
    if state.get("crawl_id") != crawl:
        return position, crawl, 0, 0
    return (
        position,
        crawl,
        int(state.get("crawl_page") or 0),
        int(state.get("crawl_total_pages") or 0),
    )


def discover_blocks(
    config: Config,
    commoncrawl: CommonCrawlDomainClient,
    known_movie_ids: set[str],
    pending_count: int,
    state: dict[str, str],
) -> tuple[list[Candidate], dict[str, str]]:
    collections = commoncrawl.collections()
    position, crawl, page, total_pages = choose_state(collections, state)
    max_movie_id = int(os.getenv("MAX_MOVIE_ID", str(DEFAULT_MAX_MOVIE_ID)))
    blocks_per_run = max(1, int(os.getenv("CC_BLOCKS_PER_RUN", "2")))
    accepted: list[Candidate] = []
    capacity = max(0, config.max_queue_size - pending_count)

    if total_pages <= 0:
        total_pages = commoncrawl.number_of_pages(crawl)
        time.sleep(config.commoncrawl_delay_seconds + random.uniform(0, 1.0))

    if total_pages <= 0:
        position = (position + 1) % len(collections)
        return [], {
            **state,
            "crawl_position": str(position),
            "crawl_id": collections[position],
            "crawl_page": "0",
            "crawl_total_pages": "0",
        }

    blocks_seen = 0
    while blocks_seen < blocks_per_run and len(accepted) < capacity:
        if page >= total_pages:
            position = (position + 1) % len(collections)
            crawl = collections[position]
            page = 0
            total_pages = commoncrawl.number_of_pages(crawl)
            if total_pages <= 0:
                blocks_seen += 1
                continue

        try:
            candidates = commoncrawl.page(crawl, page, max_movie_id)
        except CrawlPageOutOfRange as exc:
            # 保存時より索引が短くなった場合だけ、次の索引へ進める。
            # 取得済み候補は保持し、次回も同じページで停止するのを防ぐ。
            LOG.warning("Common Crawl %s page %s no longer exists (%s pages)",
                        crawl, page, exc.total_pages)
            position = (position + 1) % len(collections)
            crawl = collections[position]
            page = 0
            total_pages = 0
            break
        for candidate in candidates:
            if candidate.movie_id in known_movie_ids:
                continue
            known_movie_ids.add(candidate.movie_id)
            accepted.append(candidate)
            if len(accepted) >= capacity:
                break

        page += 1
        blocks_seen += 1
        if blocks_seen < blocks_per_run:
            time.sleep(config.commoncrawl_delay_seconds + random.uniform(0, 1.0))

    return accepted, {
        **state,
        "crawl_position": str(position),
        "crawl_id": crawl,
        "crawl_page": str(page),
        "crawl_total_pages": str(total_pages),
    }


def stream_is_target(stream: Any) -> tuple[bool, str]:
    min_duration = int(os.getenv("MIN_DURATION_SECONDS", str(DEFAULT_MIN_DURATION)))
    max_created = int(os.getenv("MAX_CREATED_UNIX", str(DEFAULT_MAX_CREATED)))
    if not stream.is_recorded or stream.is_protected or stream.is_membership:
        return False, "not_public_recording"
    if stream.duration_seconds < min_duration:
        return False, "too_short"
    if stream.created <= 0 or stream.created > max_created:
        return False, "outside_date_range"
    return True, "ok"


def run(config: Config) -> dict[str, int]:
    sheets = GoogleSheetsClient(config)
    data = sheets.read_all()
    validate_schema(data)

    queue_rows = rows_as_dict(data.get("queue", []))
    checked_rows = rows_as_dict(data.get("checked", []))
    broadcaster_rows = rows_as_dict(data.get("broadcasters", []))
    state = state_from_rows(data.get("state", []))

    checked_movie_ids = {row.get("movie_id", "") for row in checked_rows}
    queued_movie_ids = {row.get("movie_id", "") for row in queue_rows}
    known_movie_ids = checked_movie_ids | queued_movie_ids
    known_broadcaster_ids = {row.get("broadcaster_id", "") for row in broadcaster_rows}
    known_screen_ids = {row.get("screen_id", "").lower() for row in broadcaster_rows}

    pending = [row for row in queue_rows if row.get("movie_id") not in checked_movie_ids]
    newly_queued: list[Candidate] = []
    next_state = dict(state)

    if len(pending) < config.max_queue_size:
        commoncrawl = CommonCrawlDomainClient(config, Http(config.commoncrawl_user_agent))
        newly_queued, next_state = discover_blocks(
            config, commoncrawl, known_movie_ids, len(pending), state
        )
        pending.extend(
            {
                "movie_id": c.movie_id,
                "url": c.url,
                "source_crawl": c.source_crawl,
                "captured_at": c.captured_at,
            }
            for c in newly_queued
        )

    twitcast = TwitCastingClient(config)
    visible_rows: list[list[str]] = []
    checked_appends: list[list[str]] = []
    broadcaster_appends: list[list[str]] = []
    checked_at = now_jst().strftime("%Y/%m/%d %H:%M:%S")
    processed = 0

    for item in pending[: config.twitcast_max_per_run]:
        movie_id = item.get("movie_id", "")
        if not movie_id or movie_id in checked_movie_ids:
            continue
        try:
            stream = twitcast.movie(movie_id)
        except RetryLater:
            LOG.warning("TwitCasting asked us to stop; leaving %s pending", movie_id)
            break

        processed += 1
        if stream is None:
            result = "not_found"
        else:
            target, result = stream_is_target(stream)
            if target:
                screen_key = stream.screen_id.lower()
                already_known = (
                    stream.broadcaster_id in known_broadcaster_ids
                    or screen_key in known_screen_ids
                )
                if not already_known:
                    visible_rows.append(visible_row(stream))
                    known_broadcaster_ids.add(stream.broadcaster_id)
                    known_screen_ids.add(screen_key)
                if (
                    stream.broadcaster_id not in {
                        row.get("broadcaster_id", "") for row in broadcaster_rows
                    }
                    and stream.broadcaster_id not in {row[0] for row in broadcaster_appends}
                ):
                    broadcaster_appends.append(
                        [stream.broadcaster_id, stream.screen_id, stream.movie_id, checked_at]
                    )
        checked_appends.append([movie_id, checked_at, result])
        checked_movie_ids.add(movie_id)
        if config.twitcast_interval_seconds > 0:
            time.sleep(config.twitcast_interval_seconds)

    next_state["last_run"] = now_jst().strftime("%Y/%m/%d %H:%M:%S")
    next_state["last_queued"] = str(len(newly_queued))
    next_state["last_processed"] = str(processed)
    next_state["last_added_broadcasters"] = str(len(visible_rows))

    if not config.dry_run:
        queued_at = now_jst().strftime("%Y/%m/%d %H:%M:%S")
        sheets.append_rows(
            "_候補キュー!A:E",
            [[c.movie_id, c.url, c.source_crawl, c.captured_at, queued_at] for c in newly_queued],
        )
        sheets.append_rows("配信者一覧!A:H", visible_rows)
        sheets.append_rows("_確認済み配信者!A:D", broadcaster_appends)
        sheets.append_rows("_確認済み動画!A:C", checked_appends)
        sheets.write_state(next_state)

    result = {
        "queued": len(newly_queued),
        "processed": processed,
        "added_broadcasters": len(visible_rows),
        "dry_run": int(config.dry_run),
    }
    LOG.info("Run completed: %s", json.dumps(result, ensure_ascii=False))
    return result


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config: Config | None = None
    try:
        config = Config.from_env()
        run(config)
        return 0
    except RetryLater as exc:
        LOG.warning("Polite stop; next run will retry: %s", exc)
        return 0
    except Exception as exc:
        LOG.exception("Fatal failure")
        notify_critical(
            config.discord_webhook_url if config else None,
            f"TwitCasting収集bot停止: {exc}",
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
