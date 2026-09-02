from __future__ import annotations

import base64
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    import requests
except ModuleNotFoundError:  # Allows dependency-free unit tests of pure parsing helpers.
    requests = None  # type: ignore[assignment]


LOG = logging.getLogger("archive_finder")
JST = ZoneInfo("Asia/Tokyo")
MOVIE_URL_RE = re.compile(
    r"https?://(?:www\.)?twitcasting\.tv/([^/?#]+)/movie/(\d+)", re.IGNORECASE
)
VISIBLE_HEADERS = [
    "配信日",
    "配信者名",
    "タイトル(URL)",
    "続き位置",
    "動画の長さ",
    "追加日",
    "配信者ID",
    "確認状態",
]


class RetryLater(RuntimeError):
    """A polite stop: keep state and retry on the next scheduled run."""


@dataclass(frozen=True)
class Candidate:
    movie_id: str
    url: str
    source_crawl: str
    captured_at: str


@dataclass(frozen=True)
class Stream:
    movie_id: str
    broadcaster_id: str
    screen_id: str
    broadcaster_name: str
    title: str
    url: str
    duration_seconds: int
    created: int
    is_recorded: bool
    is_protected: bool
    is_membership: bool


@dataclass
class Config:
    sheet_id: str
    service_account_json: str
    twitcast_client_id: str
    twitcast_client_secret: str
    commoncrawl_user_agent: str
    discord_webhook_url: str | None = None
    dry_run: bool = False
    twitcast_max_per_run: int = 150
    twitcast_interval_seconds: float = 3.5
    commoncrawl_page_size: int = 1
    commoncrawl_delay_seconds: float = 5.0
    max_queue_size: int = 10_000
    cc_start_year: int = 2013
    cc_url_pattern: str = "twitcasting.tv/*/movie/*"
    require_public_recording: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        required = [
            "GOOGLE_SHEET_ID",
            "GOOGLE_SERVICE_ACCOUNT_JSON",
            "TWITCAST_CLIENT_ID",
            "TWITCAST_CLIENT_SECRET",
        ]
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            raise ValueError("Missing required environment variables: " + ", ".join(missing))
        return cls(
            sheet_id=os.environ["GOOGLE_SHEET_ID"],
            service_account_json=os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"],
            twitcast_client_id=os.environ["TWITCAST_CLIENT_ID"],
            twitcast_client_secret=os.environ["TWITCAST_CLIENT_SECRET"],
            commoncrawl_user_agent=os.getenv("COMMONCRAWL_USER_AGENT")
            or "TwitCastingArchiveFinder/0.1 (personal archival research)",
            discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL") or None,
            dry_run=_env_bool("DRY_RUN", False),
            twitcast_max_per_run=int(os.getenv("TWITCAST_MAX_PER_RUN", "150")),
            twitcast_interval_seconds=float(os.getenv("TWITCAST_INTERVAL_SECONDS", "3.5")),
            commoncrawl_page_size=int(os.getenv("COMMONCRAWL_PAGE_SIZE", "1")),
            commoncrawl_delay_seconds=float(os.getenv("COMMONCRAWL_DELAY_SECONDS", "5")),
            max_queue_size=int(os.getenv("MAX_QUEUE_SIZE", "10000")),
            cc_start_year=int(os.getenv("CC_START_YEAR", "2013")),
            cc_url_pattern=os.getenv("CC_URL_PATTERN", "twitcasting.tv/*/movie/*"),
            require_public_recording=_env_bool("REQUIRE_PUBLIC_RECORDING", True),
        )


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def now_jst() -> datetime:
    return datetime.now(tz=JST)


def jst_text_from_unix(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(JST).strftime(
        "%Y/%m/%d %H:%M"
    )


def duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def formula_string(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").replace('"', '""')


def safe_movie_url(stream: Stream) -> str:
    match = MOVIE_URL_RE.fullmatch(stream.url.strip())
    if match and match.group(2) == stream.movie_id:
        return "https://twitcasting.tv/" + match.group(1) + "/movie/" + stream.movie_id
    return f"https://twitcasting.tv/{stream.screen_id}/movie/{stream.movie_id}"


def visible_row(stream: Stream, added_at: datetime | None = None) -> list[str]:
    added = (added_at or now_jst()).strftime("%Y/%m/%d %H:%M")
    title = stream.title.strip() or f"ライブ #{stream.movie_id}"
    url = safe_movie_url(stream)
    link = f'=HYPERLINK("{formula_string(url)}","{formula_string(title)}")'
    return [
        jst_text_from_unix(stream.created),
        stream.broadcaster_name,
        link,
        "",
        duration_text(stream.duration_seconds),
        added,
        stream.screen_id,
        "",
    ]


def parse_cdx_lines(text: str, crawl: str) -> list[Candidate]:
    found: dict[str, Candidate] = {}
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            LOG.warning("Ignoring malformed CDX line")
            continue
        url = str(item.get("url", ""))
        match = MOVIE_URL_RE.search(url)
        if not match:
            continue
        screen_id, movie_id = match.groups()
        canonical = f"https://twitcasting.tv/{screen_id}/movie/{movie_id}"
        found.setdefault(
            movie_id,
            Candidate(
                movie_id=movie_id,
                url=canonical,
                source_crawl=crawl,
                captured_at=str(item.get("timestamp", "")),
            ),
        )
    return list(found.values())


class Http:
    def __init__(self, user_agent: str) -> None:
        if requests is None:
            raise RuntimeError("Install project dependencies before running the collector")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent})

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        response = self.session.get(url, timeout=(10, 90), **kwargs)
        if response.status_code in {429, 503}:
            raise RetryLater(f"Upstream asked us to slow down: HTTP {response.status_code}")
        response.raise_for_status()
        return response


class CommonCrawlClient:
    COLLINFO = "https://index.commoncrawl.org/collinfo.json"

    def __init__(self, config: Config, http: Http) -> None:
        self.config = config
        self.http = http

    def collections(self) -> list[str]:
        payload = self.http.get(self.COLLINFO).json()
        names = [str(item["id"]) for item in payload if str(item.get("id", "")).startswith("CC-MAIN-")]
        names = [name for name in names if _crawl_year(name) >= self.config.cc_start_year]
        return sorted(set(names), key=_crawl_sort_key)

    def _params(self) -> list[tuple[str, str]]:
        return [
            ("url", self.config.cc_url_pattern),
            ("output", "json"),
            ("fl", "url,timestamp"),
            ("filter", "status:200"),
            ("filter", "mime:text/html"),
            ("collapse", "urlkey"),
            ("pageSize", str(self.config.commoncrawl_page_size)),
        ]

    def number_of_pages(self, crawl: str) -> int:
        params = self._params() + [("showNumPages", "true")]
        response = self.http.get(f"https://index.commoncrawl.org/{crawl}-index", params=params)
        payload = response.json()
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        pages = int(payload.get("pages", 0))
        return max(pages, 0)

    def page(self, crawl: str, page: int) -> list[Candidate]:
        params = self._params() + [("page", str(page))]
        response = self.http.get(f"https://index.commoncrawl.org/{crawl}-index", params=params)
        return parse_cdx_lines(response.text, crawl)


def _crawl_year(crawl: str) -> int:
    try:
        return int(crawl.split("-")[2])
    except (IndexError, ValueError):
        return 9999


def _crawl_sort_key(crawl: str) -> tuple[int, int, str]:
    parts = crawl.split("-")
    try:
        return int(parts[2]), int(parts[3]), crawl
    except (IndexError, ValueError):
        return 9999, 9999, crawl


class TwitCastingClient:
    BASE = "https://apiv2.twitcasting.tv"

    def __init__(self, config: Config) -> None:
        if requests is None:
            raise RuntimeError("Install project dependencies before running the collector")
        token = base64.b64encode(
            f"{config.twitcast_client_id}:{config.twitcast_client_secret}".encode()
        ).decode()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "X-Api-Version": "2.0",
                "Authorization": f"Basic {token}",
                "User-Agent": config.commoncrawl_user_agent,
            }
        )

    def movie(self, movie_id: str) -> Stream | None:
        response = self.session.get(f"{self.BASE}/movies/{movie_id}", timeout=(10, 45))
        if response.status_code == 404:
            return None
        if response.status_code == 429:
            raise RetryLater("TwitCasting API rate limit reached")
        if 500 <= response.status_code < 600:
            raise RetryLater(f"TwitCasting API temporary error: HTTP {response.status_code}")
        response.raise_for_status()
        payload = response.json()
        movie = payload["movie"]
        broadcaster = payload["broadcaster"]
        return Stream(
            movie_id=str(movie["id"]),
            broadcaster_id=str(broadcaster["id"]),
            screen_id=str(broadcaster["screen_id"]),
            broadcaster_name=str(broadcaster["name"]),
            title=str(movie.get("title") or ""),
            url=str(movie.get("link") or ""),
            duration_seconds=int(movie.get("duration") or 0),
            created=int(movie.get("created") or 0),
            is_recorded=bool(movie.get("is_recorded")),
            is_protected=bool(movie.get("is_protected")),
            is_membership=bool(movie.get("is_membership")),
        )


class GoogleSheetsClient:
    BASE = "https://sheets.googleapis.com/v4/spreadsheets"
    RANGES = {
        "visible": "配信者一覧!A1:H100000",
        "queue": "_候補キュー!A1:E500000",
        "checked": "_確認済み動画!A1:C500000",
        "broadcasters": "_確認済み配信者!A1:D500000",
        "state": "_実行状態!A1:C30",
    }

    def __init__(self, config: Config) -> None:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.service_account import Credentials

        info = json.loads(config.service_account_json)
        credentials = Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        self.session = AuthorizedSession(credentials)
        self.sheet_id = config.sheet_id

    def _url(self, suffix: str) -> str:
        return f"{self.BASE}/{self.sheet_id}{suffix}"

    def read_all(self) -> dict[str, list[list[str]]]:
        params: list[tuple[str, str]] = [("majorDimension", "ROWS")]
        params += [("ranges", value) for value in self.RANGES.values()]
        response = self.session.get(self._url("/values:batchGet"), params=params, timeout=60)
        response.raise_for_status()
        result: dict[str, list[list[str]]] = {}
        by_range = response.json().get("valueRanges", [])
        for key, item in zip(self.RANGES, by_range, strict=False):
            result[key] = item.get("values", [])
        return result

    def append_rows(self, range_name: str, rows: list[list[str]]) -> None:
        if not rows:
            return
        encoded = quote(range_name, safe="!:'")
        params = {"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"}
        response = self.session.post(
            self._url(f"/values/{encoded}:append"),
            params=params,
            json={"majorDimension": "ROWS", "values": rows},
            timeout=60,
        )
        response.raise_for_status()

    def write_state(self, state: dict[str, str]) -> None:
        updated = now_jst().strftime("%Y/%m/%d %H:%M:%S")
        rows = [["key", "value", "updated_at"]]
        rows += [[key, str(value), updated] for key, value in sorted(state.items())]
        range_name = f"_実行状態!A1:C{len(rows)}"
        encoded = quote(range_name, safe="!:'")
        response = self.session.put(
            self._url(f"/values/{encoded}"),
            params={"valueInputOption": "RAW"},
            json={"majorDimension": "ROWS", "values": rows},
            timeout=60,
        )
        response.raise_for_status()


def rows_as_dict(rows: list[list[str]]) -> list[dict[str, str]]:
    if not rows:
        return []
    headers = rows[0]
    return [
        {header: (row[index] if index < len(row) else "") for index, header in enumerate(headers)}
        for row in rows[1:]
        if any(str(cell).strip() for cell in row)
    ]


def state_from_rows(rows: list[list[str]]) -> dict[str, str]:
    items = rows_as_dict(rows)
    return {item.get("key", ""): item.get("value", "") for item in items if item.get("key")}


def validate_schema(data: dict[str, list[list[str]]]) -> None:
    visible = data.get("visible", [])
    if not visible or visible[0][: len(VISIBLE_HEADERS)] != VISIBLE_HEADERS:
        raise RuntimeError("配信者一覧の見出しが想定と違います。列の削除・並べ替えを戻してください。")


def choose_crawl_state(
    collections: list[str], state: dict[str, str]
) -> tuple[int, str, int, int]:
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


def discover(
    config: Config,
    commoncrawl: CommonCrawlClient,
    known_movie_ids: set[str],
    pending_count: int,
    state: dict[str, str],
) -> tuple[list[Candidate], dict[str, str]]:
    collections = commoncrawl.collections()
    position, crawl, page, total_pages = choose_crawl_state(collections, state)
    if total_pages <= 0:
        total_pages = commoncrawl.number_of_pages(crawl)
        time.sleep(config.commoncrawl_delay_seconds + random.uniform(0, 1.5))
    if total_pages <= 0:
        position = (position + 1) % len(collections)
        return [], {
            **state,
            "crawl_position": str(position),
            "crawl_id": collections[position],
            "crawl_page": "0",
            "crawl_total_pages": "0",
        }
    if page >= total_pages:
        position = (position + 1) % len(collections)
        return [], {
            **state,
            "crawl_position": str(position),
            "crawl_id": collections[position],
            "crawl_page": "0",
            "crawl_total_pages": "0",
        }
    candidates = commoncrawl.page(crawl, page)
    unseen = [candidate for candidate in candidates if candidate.movie_id not in known_movie_ids]
    capacity = max(0, config.max_queue_size - pending_count)
    accepted = unseen[:capacity]
    all_known_after = known_movie_ids | {candidate.movie_id for candidate in accepted}
    page_finished = all(candidate.movie_id in all_known_after for candidate in candidates)
    next_page = page + 1 if page_finished else page
    return accepted, {
        **state,
        "crawl_position": str(position),
        "crawl_id": crawl,
        "crawl_page": str(next_page),
        "crawl_total_pages": str(total_pages),
    }


def notify_critical(webhook_url: str | None, message: str) -> None:
    if not webhook_url or requests is None:
        return
    try:
        requests.post(webhook_url, json={"content": message[:1900]}, timeout=15).raise_for_status()
    except requests.RequestException:
        LOG.exception("Could not send Discord failure notification")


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
        commoncrawl = CommonCrawlClient(config, Http(config.commoncrawl_user_agent))
        newly_queued, next_state = discover(
            config, commoncrawl, known_movie_ids, len(pending), state
        )
        known_movie_ids.update(candidate.movie_id for candidate in newly_queued)
        pending.extend(
            {
                "movie_id": candidate.movie_id,
                "url": candidate.url,
                "source_crawl": candidate.source_crawl,
                "captured_at": candidate.captured_at,
            }
            for candidate in newly_queued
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
            LOG.warning("Stopping validation early; this movie remains pending: %s", movie_id)
            break
        processed += 1
        if stream is None:
            checked_appends.append([movie_id, checked_at, "not_found"])
        elif config.require_public_recording and (
            not stream.is_recorded or stream.is_protected or stream.is_membership
        ):
            checked_appends.append([movie_id, checked_at, "not_public_recording"])
        else:
            screen_key = stream.screen_id.lower()
            already_known = (
                stream.broadcaster_id in known_broadcaster_ids or screen_key in known_screen_ids
            )
            if not already_known:
                visible_rows.append(visible_row(stream))
                known_broadcaster_ids.add(stream.broadcaster_id)
                known_screen_ids.add(screen_key)
            if not any(row[0] == stream.broadcaster_id for row in broadcaster_appends) and not any(
                row.get("broadcaster_id") == stream.broadcaster_id for row in broadcaster_rows
            ):
                broadcaster_appends.append(
                    [stream.broadcaster_id, stream.screen_id, stream.movie_id, checked_at]
                )
            checked_appends.append([movie_id, checked_at, "ok"])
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
            [
                [c.movie_id, c.url, c.source_crawl, c.captured_at, queued_at]
                for c in newly_queued
            ],
        )
        # Existing visible rows are never updated. D (続き位置) and H (確認状態)
        # are written only as blanks on brand-new rows, so open human edits are untouched.
        sheets.append_rows("配信者一覧!A:H", visible_rows)
        sheets.append_rows("_確認済み配信者!A:D", broadcaster_appends)
        sheets.append_rows("_確認済み動画!A:C", checked_appends)
        sheets.write_state(next_state)

    return {
        "queued": len(newly_queued),
        "processed": processed,
        "added_broadcasters": len(visible_rows),
        "dry_run": int(config.dry_run),
    }


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config: Config | None = None
    try:
        config = Config.from_env()
        result = run(config)
        LOG.info("Run completed: %s", json.dumps(result, ensure_ascii=False))
        return 0
    except RetryLater as exc:
        LOG.warning("Polite stop; next scheduled run will retry: %s", exc)
        return 0
    except Exception as exc:
        LOG.exception("Fatal failure")
        notify_critical(config.discord_webhook_url if config else None, f"TwitCasting収集bot停止: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
