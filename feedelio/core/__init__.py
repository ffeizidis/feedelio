"""Application boundary. API, MCP and worker depend on this package only.

reader owns feed transport/parsing/raw-entry persistence. The application DB is a
transactional projection containing processed content and user-owned state.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import io
import json
import math
import os
import random
import socket
import sqlite3
import statistics
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import regex
import requests
from bs4 import BeautifulSoup
from defusedxml.ElementTree import fromstring
from markdownify import markdownify
from rapidfuzz.fuzz import ratio
from reader import make_reader
from reader._parser.jsonfeed import JSONFeedParser
from reader._storage import Storage
from reader.discover import from_http_response

from . import backfill as archives
from . import vimeo
from .content import (
    Gated,
    UnresolvedHost,
    bounded,
    caption_text,
    clean_url,
    embed_url,
    extract,
    fetch,
    fingerprint,
    is_youtube,
    local_frame_origin,
    looks_like_html,
    origin,
    plain,
    probe_video,
    request_headers,
    request_options,
    safe_url,
    same_feed,
    sanitize,
    text_html,
    video_captions,
    video_id,
)
from .network import PinnedAdapter, http_client
from .reader_extensions import BoundedParser, ExtendedFeedparser, entry_fields


def now(**delta):
    """The current UTC time as ISO text, optionally shifted (now(days=-30))."""
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def uid():
    return uuid.uuid4().hex


DEFAULTS = dict(
    theme="dark",
    font="serif",
    font_size=17,
    line_height=1.7,
    width=65,
    images=False,
    hide_read=False,
    sort="newest",
    deduplicate=True,
    retention_days=0,
    invidious="",
    rsshub="https://rsshub.app",
    sidebar_width=252,
    sidebar_unread_only=False,
    list_width=590,
    list_display="title",
    accent="blue",
    feed_colours=True,
    unread_marker="count",
    wordmark="script",
    reduce_motion=False,
    open_titles_in="reader",
    new_feed_read=True,
    extract_articles=True,
    collapsed_folders=[],
    playlist_order=["yt-", "vm-"],
    youtube_checked="",
    maintained="",
)
JSON_FIELDS = {"options", "tags", "enclosures", "payload", "result", "meta", "conditions"}
# Articles are always read through their feed, so deleted feeds hide their articles.
ARTICLES = "FROM articles a JOIN feeds f ON f.id=a.feed_id"
# What maintain() keeps a weekly copy of: the library, not what it has read.
LIBRARY_TABLES = ("feeds", "folders", "rules", "settings")
BACKUPS_KEPT = 8
# An enclosure without a type is still audio when its file says so.
AUDIO_LINK = " OR ".join(
    f"lower(json_extract(e.value,'$.href')) LIKE '%.{ext}%'"
    for ext in ("mp3", "m4a", "aac", "ogg", "opus", "wav")
)
# Chrome's Reading List lives in one hidden feed, shown only in its own view.
READING_LIST = "chrome"
# Saved YouTube and Vimeo playlists: one feed each, inside a folder of their
# own that is kept apart from the subscriptions like the reading list. (The
# folder's id predates Vimeo; the feed id's prefix says which site it is.)
YOUTUBE = "youtube"
PLAYLIST = "yt-"
VIMEO = "vm-"
PLAYLISTS = (PLAYLIST, VIMEO)
VIMEO_EVERY_MINUTES = 30
VIDEO_ID = regex.compile(r"[\w-]{11}")
VIMEO_GUID = "vimeo:video:"
PLAYLIST_ID = regex.compile(r"[\w-]{2,64}")
RECHECK_PER_HOUR = 50
# Top-level folders can hold videos or podcasts instead of articles: each kind
# has a page of its own and stays out of All articles.
SECTIONS = ("videos", "podcasts")
# How captions are fetched; a video kept by an older way is tried again.
CAPTIONS = 2
# How YouTube's player says a video is no longer watchable.
GONE = ("ERROR", "UNPLAYABLE", "LOGIN_REQUIRED")
THUMBNAIL_BYTES = 2_000_000


def site_name(url):
    """A reading-list article's source: the website it is on."""
    host = urlsplit(url or "").hostname or ""
    return host.removeprefix("www.") or "Reading list"


# What a rule may look at, what it may do, and the article column each action sets.
RULE_FIELDS = ("title", "body", "url", "author", "tags")
RULE_ACTIONS = ("read", "star", "tag", "drop", "rewrite")
RULE_STATE = {"read": "read", "star": "starred", "drop": "deleted"}
# A pattern that has not matched within this long is pathological, not slow.
RULE_TIMEOUT = 0.05
# A feed with nothing new for this long is reported as stale, not healthy.
STALE_DAYS = 14
# Every feed is checked at least this often, so a new post shows within the
# hour; a feed that posts often is checked more often, down to the floor.
MAX_INTERVAL = 60
MIN_INTERVAL = 15
# Posting rhythm is judged on this recent window only: backfilled archive
# posts months apart would otherwise make every feed look quiet.
RHYTHM_DAYS = 30
# Refreshes run side by side, but never more than this many at one site.
PER_HOST = 2
# "Update now" for the whole library ranks ahead of scheduled refreshes but
# behind a feed asked for by name (manual=true, which ranks as 1).
EVERY_FEED = 0.5


def aware(value):
    """A stored ISO date as an aware datetime (UTC when it carries no zone)."""
    d = datetime.fromisoformat(value)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def not_future(published):
    """A publish date later than now is a publisher's mistake or a schedule;
    it would pin the article to the top of every list, so it reads as now."""
    try:
        return now() if published and aware(published) > datetime.now(timezone.utc) else published
    except ValueError:
        return published


def chain(error):
    """An exception and every exception it was raised from."""
    seen = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def unreachable(error):
    """Whether a fetch failed before reaching the publisher at all."""
    return any(
        isinstance(e, (UnresolvedHost, requests.exceptions.ConnectionError, socket.gaierror))
        for e in chain(error)
    )


# The worker refreshes feeds on several threads, and reader's database cannot
# take concurrent writers (a read upgraded to a write fails at once, whatever
# the timeout). Its calls are short; the network fetches between them are not
# held up by this lock and still run side by side.
READER_LOCK = threading.RLock()


class LockedStorage(Storage):
    """reader's storage with every method call taken one thread at a time."""

    def __getattribute__(self, name):
        attr = super().__getattribute__(name)
        if name.startswith("__") or not inspect.ismethod(attr):
            return attr

        def locked(*args, **kwargs):
            with READER_LOCK:
                result = attr(*args, **kwargs)
            if inspect.isgenerator(result):

                def locked_gen():
                    try:
                        while True:
                            with READER_LOCK:
                                item = next(result)
                            yield item
                    except StopIteration:
                        return
                    finally:
                        with READER_LOCK:
                            result.close()

                return locked_gen()
            return result

        return locked


class HostSlots:
    """How many refreshes are running at each site, shared by the worker's threads."""

    def __init__(self, limit=PER_HOST):
        self.limit, self.busy, self.lock = limit, {}, threading.Lock()

    def take(self, host):
        with self.lock:
            if self.busy.get(host, 0) >= self.limit:
                return False
            self.busy[host] = self.busy.get(host, 0) + 1
            return True

    def release(self, host):
        with self.lock:
            self.busy[host] -= 1


def is_uid(id):
    return bool(regex.fullmatch("[a-f0-9]{32}", id or ""))


# Every table a backup carries; backup and restore must agree exactly.
BACKUP_TABLES = (
    "folders",
    "feeds",
    "articles",
    "rules",
    "settings",
    "events",
    "tombstones",
    "chrome_state",
    "jobs",
    "undo",
)


def record(row):
    result = dict(row)
    for key in JSON_FIELDS & result.keys():
        if result[key] is not None:
            result[key] = json.loads(result[key])
    return result


def rule_lines(pattern):
    """A rule's patterns, one per line, so one rule can list its alternatives."""
    return [line for line in (raw.strip() for raw in (pattern or "").splitlines()) if line]


def compile_rule(pattern, is_regex=True):
    """Compile every line of a rule once, naming the line that would not compile."""
    lines = rule_lines(pattern)
    if not lines:
        raise ValueError("A rule needs at least one pattern.")
    compiled = []
    for number, line in enumerate(lines, 1):
        try:
            compiled.append(regex.compile(line if is_regex else regex.escape(line), regex.I))
        except regex.error as error:
            raise ValueError(f"Line {number}: {error}") from error
    return compiled


def compile_whole(rule):
    """A rule's own pattern and every further condition, compiled, in the shape
    the matcher runs: (rule, its patterns, [(field, patterns, negate), ...])."""
    if rule["field"] not in RULE_FIELDS or rule["action"] not in RULE_ACTIONS:
        raise ValueError("Invalid rule field or action.")
    if rule["action"] == "rewrite" and rule.get("negate"):
        raise ValueError("A rewrite needs text that matches; it cannot run on what does not.")
    patterns = compile_rule(rule["pattern"], rule.get("is_regex", 1))
    extra = []
    for number, c in enumerate(rule.get("conditions") or [], 1):
        if not isinstance(c, dict) or c.get("field") not in RULE_FIELDS:
            raise ValueError(f"Condition {number}: invalid field.")
        try:
            compiled = compile_rule(c.get("pattern"), c.get("is_regex", True))
        except ValueError as error:
            raise ValueError(f"Condition {number}: {error}") from error
        extra.append((c["field"], compiled, bool(c.get("negate"))))
    return rule, patterns, extra


def clean_conditions(conditions):
    """Only what a condition is made of, so a stored rule carries nothing else."""
    return [
        {
            "field": c.get("field"),
            "pattern": c.get("pattern") or "",
            "is_regex": bool(c.get("is_regex", True)),
            "negate": bool(c.get("negate")),
        }
        for c in conditions or []
    ]


def replacement_error(compiled, value):
    """Report a rewrite template that fails against any of the rule's patterns."""
    patterns = compiled if isinstance(compiled, (list, tuple)) else [compiled]
    text = value or ""
    for pattern in patterns:
        for number, name in regex.findall(r"\\(\d+)|\\g<([^>]*)>", text):
            if number and int(number) > pattern.groups:
                return f"There is no group {number} to substitute."
            if name and name not in pattern.groupindex:
                return f"There is no group named {name!r} to substitute."
        names = {i: n for n, i in pattern.groupindex.items()}
        probe = "".join(f"(?P<{names[i]}>)" if i in names else "()" for i in range(1, pattern.groups + 1))
        try:
            regex.compile(probe).sub(text, "")
        except regex.error as error:
            return f"Invalid replacement: {error}"
    return None


def parse_feed(url, data, headers):
    """Parse fetched bytes with the retrieval parsers; raises when they are not a feed."""
    parser = JSONFeedParser() if data.lstrip().startswith(b"{") else ExtendedFeedparser()
    feed, entries = parser(url, io.BytesIO(data), headers)
    return feed, list(entries)


VIDEO_PAGE = regex.compile(
    r"https?://(www\.|m\.)?(youtube\.com/(watch|shorts)|youtu\.be/|vimeo\.com/\d|dailymotion\.com/video/)",
    regex.I,
)
AUDIO_FILE = regex.compile(r"\.(mp3|m4a|aac|ogg|opus|wav)(\?|$)", regex.I)


def feed_kind(url, entries):
    """What a feed carries, judged by most of its entries: videos, podcasts, or articles ("")."""
    if is_youtube(url):
        return "videos"

    def kind(entry):
        media = [(e.type or "", e.href or "") for e in entry.enclosures]
        if any(type.startswith("video/") for type, _ in media) or VIDEO_PAGE.match(entry.link or ""):
            return "videos"
        if any(type.startswith("audio/") or AUDIO_FILE.search(href) for type, href in media):
            return "podcasts"
        return ""

    kinds = [kind(e) for e in entries[:50]]
    best = max(SECTIONS, key=kinds.count)
    return best if kinds and kinds.count(best) * 2 >= len(kinds) else ""


def classify_feed(url):
    """The kind of a feed found on a page, fetched once; unknown is articles."""
    if is_youtube(url):
        return "videos"
    try:
        data, final, headers = fetch(url)
        return feed_kind(final, parse_feed(final, data, headers)[1])
    except Exception:
        return ""


def scraped_date(item):
    """A listing's own date for an item (a <time>, a data-date or an ISO date in the text), else None."""
    stamp = item.find("time", attrs={"datetime": True})
    candidates = [stamp["datetime"] if stamp else "", item.get("data-date") or ""]
    candidates += regex.findall(r"\b\d{4}-\d{2}-\d{2}\b", item.get_text(" ", strip=True))
    for value in candidates:
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).isoformat()
    return None


def feed_guesses(page_url, page):
    """Same-site feed URLs worth one request each: page links, robots.txt, then convention."""
    host = urlsplit(page_url).hostname
    hint = regex.compile(r"rss|atom|feed|\.xml$", regex.I)
    hrefs = [a["href"] for a in BeautifulSoup(page, "html.parser").select("a[href]")]
    try:
        robots = fetch(urljoin(page_url, "/robots.txt"), max_bytes=100_000)[0].decode(errors="replace")
        hrefs += [line.split(":", 1)[1] for line in robots.splitlines() if line.lower().startswith("allow:")]
    except Exception:
        pass
    hrefs += ["/feed", "/rss", "/feed.xml", "/rss.xml", "/atom.xml", "/index.xml", "/feeds/posts/default"]
    guesses = []
    for href in hrefs:
        url = urljoin(page_url, href.strip())
        parts = urlsplit(url)
        if parts.hostname == host and "sitemap" not in parts.path and hint.search(parts.path):
            guesses.append(url)
    return list(dict.fromkeys(guesses))[:12]


# How many hours a video without a length yet (a premiere, a live stream) is looked at again.
VIDEO_RECHECKS = 24 * 7


def retry_at(exc, attempts):
    """When to retry after a publisher pushed back: exponential, or its Retry-After."""
    from email.utils import parsedate_to_datetime

    delay = min(3600, 60 * 2 ** min(attempts, 6))
    response = getattr(exc, "response", None)
    retry_after = response.headers.get("Retry-After", "") if response is not None else ""
    try:
        delay = max(delay, int(retry_after))
    except ValueError:
        try:
            delay = max(
                delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
            )
        except (ValueError, TypeError, OverflowError):
            pass
    # A publisher's Retry-After is honoured up to a day; beyond that it parks a feed for good.
    return datetime.now(timezone.utc) + timedelta(seconds=min(delay, 86400))


def configure_session(session, options):
    """Feedelio's identity and safety rails on a requests session: no ambient
    proxies or credentials, pinned hosts, one User-Agent for the whole app."""
    session.trust_env = False
    for scheme in ("http://", "https://"):
        session.mount(scheme, GuardAdapter(options.get("cookie_origin")))
    session.headers.update(request_headers(options))
    if options.get("proxy"):
        session.proxies = dict(http=options["proxy"], https=options["proxy"])
    return session


class GuardAdapter(PinnedAdapter):
    def __init__(self, cookie_origin=None):
        self.cookie_origin = cookie_origin
        super().__init__()

    def send(self, request, **kwargs):
        safe_url(request.url)  # Requests also calls this adapter for every redirect.
        if self.cookie_origin and origin(request.url) != origin(self.cookie_origin):
            request.headers.pop("Cookie", None)
        if not kwargs.get("timeout"):
            kwargs["timeout"] = (5, 30)
        return super().send(request, **kwargs)


class Core:
    # Schema and one-off migrations run once per process per data directory, so
    # opening a Core is a plain connect and never waits on a concurrent writer.
    initialised = set()
    captions_retried = set()
    # CSP frame sources per data directory; cleared by save_settings and restore.
    # Only the API process changes settings, so a second API process would need
    # its own invalidation.
    frame_cache = {}

    @staticmethod
    def data_root(data_dir=None):
        return Path(data_dir or os.getenv("FEEDELIO_DATA", "data")).resolve()

    def __init__(self, data_dir=None):
        self.root = Core.data_root(data_dir)
        self.db = (
            sqlite3.connect(self.root / "app.sqlite", timeout=30) if self.root in Core.initialised else None
        )
        if self.db is None:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "downloads").mkdir(exist_ok=True)
            (self.root / "thumbs").mkdir(exist_ok=True)
            self.db = sqlite3.connect(self.root / "app.sqlite", timeout=30)
            # A new database gives back the room deleted rows leave; see maintain().
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.executescript(Path(__file__).with_name("schema.sql").read_text())
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(articles)")}
            for name, definition in (
                ("duration", "INTEGER NOT NULL DEFAULT 0"),
                ("meta", "TEXT NOT NULL DEFAULT '{}'"),
                ("upcoming", "INTEGER NOT NULL DEFAULT 0"),
                ("duplicate_of", "TEXT"),
            ):
                if name in columns:
                    continue
                try:  # The API and the worker start together; whoever is second finds it done.
                    self.db.execute(f"ALTER TABLE articles ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
            # Rules predating the literal/regex choice were regular expressions;
            # rules predating conditions and "is not" had one positive test.
            have = {r[1] for r in self.db.execute("PRAGMA table_info(rules)")}
            for name, definition in (
                ("is_regex", "INTEGER NOT NULL DEFAULT 1"),
                ("negate", "INTEGER NOT NULL DEFAULT 0"),
                ("feed_negate", "INTEGER NOT NULL DEFAULT 0"),
                ("conditions", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if name in have:
                    continue
                try:
                    self.db.execute(f"ALTER TABLE rules ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
            # Folders gained pages of their own for videos and podcasts; the
            # top-level folders already named for them move there.
            if "kind" not in {r[1] for r in self.db.execute("PRAGMA table_info(folders)")}:
                try:
                    self.db.execute("ALTER TABLE folders ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
                else:
                    for f in self.db.execute(
                        "SELECT id,name FROM folders WHERE parent_id IS NULL"
                    ).fetchall():
                        name = regex.sub(r"[^\p{L}]", "", f[1]).casefold()
                        kind = {"video": "videos", "podcast": "podcasts"}.get(name.removesuffix("s"))
                        if kind and f[0] not in ("inbox", YOUTUBE):
                            self.db.execute("UPDATE folders SET kind=? WHERE id=?", (kind, f[0]))
            # Stable subscription colours, including deleted feeds so restoring or
            # removing subscriptions never shifts the remaining palette.
            self.db.execute("""UPDATE feeds SET options=json_set(options,'$.hue',
              (SELECT count(*) FROM feeds older WHERE older.created<feeds.created
                OR (older.created=feeds.created AND older.id<feeds.id)) % 14)
              WHERE json_extract(options,'$.hue') IS NULL""")
            # Intervals once ran up to a day; bring every automatic one under the hour.
            self.db.execute(
                "UPDATE feeds SET interval=?,next_check=min(coalesce(next_check,?),?)"
                " WHERE interval>? AND json_extract(options,'$.interval') IS NULL",
                (MAX_INTERVAL, now(), now(minutes=MAX_INTERVAL), MAX_INTERVAL),
            )
            # Articles dated in the future stayed pinned to the top of the list.
            self.db.execute("UPDATE articles SET published=added WHERE published>added")
            self.db.commit()
            Core.initialised.add(self.root)
        self.db.row_factory = sqlite3.Row
        self.db.create_function(
            "title_similarity", 2, lambda a, b: ratio(a.casefold(), b.casefold()), deterministic=True
        )
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA cache_size=-32000")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("PRAGMA mmap_size=268435456")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def rows(self, sql, params=()):
        return [record(row) for row in self.db.execute(sql, params)]

    def one(self, sql, params=()):
        row = self.db.execute(sql, params).fetchone()
        if row is None:
            raise ValueError("Item not found.")
        return record(row)

    @contextmanager
    def reader(self, options=None, moved=None, durations=None):
        options = options or {}

        def plugin(reader):
            @reader._parser.lazy_init
            def configure(parser):
                http = parser.get_retriever("http://")
                for mime, parsers in parser.parsers_by_mime_type.items():
                    parser.parsers_by_mime_type[mime] = [(q, BoundedParser(p, durations)) for q, p in parsers]
                configure_session(http.session, options)

                def response_hook(session, response, request, **kwargs):
                    if (
                        moved is not None
                        and response.history
                        and all(r.status_code in (301, 308) for r in response.history)
                    ):
                        moved.append(response.url)

                http.response_hooks.append(response_hook)

        path = str(self.root / "reader.sqlite")
        with READER_LOCK:  # Opening it writes too (it turns search off).
            reader = make_reader(
                path, plugins=[plugin], search_enabled=False, _storage=LockedStorage(path, timeout=30)
            )
        with reader:
            yield reader

    def settings(self):
        return DEFAULTS | {
            r["key"]: json.loads(r["value"])
            for r in self.rows("SELECT * FROM settings")
            if r["key"] in DEFAULTS
        }

    def save_settings(self, values):
        if set(values) - DEFAULTS.keys():
            raise ValueError("Unknown setting.")
        merged = self.settings() | values
        if merged["list_display"] not in ("title", "preview", "compact"):
            raise ValueError("Invalid article list display.")
        if merged["theme"] not in ("system", "light", "dark") or merged["font"] not in (
            "serif",
            "sans",
            "mono",
            "newsreader",
        ):
            raise ValueError("Invalid theme or font.")
        for key, lo, hi in [
            ("font_size", 16, 32),
            ("line_height", 1.4, 2.2),
            ("width", 45, 75),
            ("retention_days", 0, 36500),
            ("sidebar_width", 180, 600),
            ("list_width", 300, 1000),
        ]:
            if (
                isinstance(merged[key], bool)
                or not isinstance(merged[key], (int, float))
                or not lo <= merged[key] <= hi
            ):
                raise ValueError(f"{key} must be between {lo} and {hi}.")
        for key, choices in {
            "accent": ("blue", "violet", "green", "amber", "red"),
            "unread_marker": ("count", "dot", "none"),
            "wordmark": ("script", "plain"),
            "open_titles_in": ("reader", "original"),
        }.items():
            if merged[key] not in choices:
                raise ValueError(f"Invalid {key}.")
        for key in (
            "feed_colours",
            "reduce_motion",
            "new_feed_read",
            "extract_articles",
            "sidebar_unread_only",
        ):
            if not isinstance(merged[key], bool):
                raise ValueError(f"{key} must be a boolean.")
        order = merged["playlist_order"]
        if not isinstance(order, list) or sorted(map(str, order)) != sorted(DEFAULTS["playlist_order"]):
            raise ValueError("playlist_order must name each playlist site once.")
        if merged["invidious"]:
            safe_url(merged["invidious"])
            local_frame_origin(merged["invidious"])
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO settings VALUES (?,?)",
                [(k, json.dumps(v)) for k, v in values.items()],
            )
        Core.frame_cache.pop(self.root, None)
        return self.settings()

    def frame_sources(self):
        if self.root not in Core.frame_cache:
            try:
                origin = local_frame_origin(self.settings()["invidious"])
            except ValueError:
                origin = ""
            Core.frame_cache[self.root] = "https:" + (" " + origin if origin else "")
        return Core.frame_cache[self.root]

    def folders(self):
        folders = self.rows("SELECT * FROM folders WHERE id!=? ORDER BY name COLLATE NOCASE", (YOUTUBE,))
        parents = {f["id"]: f for f in folders}
        for f in folders:
            root = f
            for _ in range(len(folders)):  # The tree is validated; this only bounds the walk.
                if root["parent_id"] not in parents:
                    break
                root = parents[root["parent_id"]]
            f["section"] = root["kind"]
        return folders

    def section_folders(self):
        """Every folder on the videos and podcasts pages, by page."""
        found = {kind: [] for kind in SECTIONS}
        for f in self.folders():
            if f["section"] in found:
                found[f["section"]].append(f["id"])
        return found

    def descendants(self, folder_id):
        return [
            r["id"]
            for r in self.rows(
                """WITH RECURSIVE tree(id) AS (
          SELECT id FROM folders WHERE id=? UNION SELECT f.id FROM folders f JOIN tree t ON f.parent_id=t.id)
          SELECT id FROM tree""",
                (folder_id,),
            )
        ]

    def save_folder(self, name, parent_id=None, id=None, section=None):
        if not name.strip():
            raise ValueError("A folder needs a name.")
        if id == "inbox":
            raise ValueError("Unfiled is the permanent default folder.")
        if YOUTUBE in (id, parent_id):
            raise ValueError("The YouTube folder follows your YouTube playlists.")
        if section not in (None, "", *SECTIONS):
            raise ValueError("A folder shows on the articles, videos or podcasts page.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if parent_id:
                self.one("SELECT id FROM folders WHERE id=?", (parent_id,))
            if id and parent_id in self.descendants(id):
                raise ValueError("A folder cannot contain itself or its ancestors.")
            id = id or uid()
            if self.rows(
                "SELECT 1 FROM folders WHERE name=? COLLATE NOCASE AND id!=? AND parent_id IS ?",
                (name.strip(), id, parent_id or None),
            ):
                raise ValueError(f"A folder named {name.strip()} already exists here.")
            # Only a top-level folder chooses its page; a subfolder shows on its parent's.
            self.db.execute(
                """INSERT INTO folders(id,name,parent_id,kind) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE
                  SET name=excluded.name,parent_id=excluded.parent_id,kind=CASE WHEN ? THEN excluded.kind ELSE kind END""",
                (
                    id,
                    name.strip(),
                    parent_id,
                    "" if parent_id else section or "",
                    section is not None or bool(parent_id),
                ),
            )
        return {"id": id}

    def delete_folder(self, id):
        if id == "inbox":
            raise ValueError("Unfiled cannot be deleted.")
        if id == YOUTUBE:
            raise ValueError("The YouTube folder follows your YouTube playlists.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            folder = self.one("SELECT * FROM folders WHERE id=?", (id,))
            clash = self.rows(
                """SELECT c.name FROM folders c JOIN folders s ON s.name=c.name COLLATE NOCASE
                  AND s.parent_id IS ? AND s.id!=? WHERE c.parent_id=?""",
                (folder["parent_id"], id, id),
            )
            if clash:
                raise ValueError(
                    f"Move or rename the subfolder {clash[0]['name']} first: its parent has one already."
                )
            self.db.execute("UPDATE feeds SET folder_id=? WHERE folder_id=?", ("inbox", id))
            self.db.execute("UPDATE folders SET parent_id=? WHERE parent_id=?", (folder["parent_id"], id))
            self.db.execute("DELETE FROM folders WHERE id=?", (id,))
            self._setting("collapsed_folders", [c for c in self.settings()["collapsed_folders"] if c != id])
        return {"ok": True}

    def _feed_stats(self):
        stats = {
            r["feed_id"]: r
            for r in self.rows(
                """SELECT feed_id,
                   count(*) total,
                   coalesce(sum(read=0),0) unread,
                   coalesce(sum(starred=1),0) starred
                   FROM articles WHERE deleted=0 AND upcoming=0 GROUP BY feed_id"""
            )
        }
        partial = {
            r["feed_id"]: r["n"]
            for r in self.rows(
                """SELECT feed_id, count(*) n FROM articles
                   WHERE deleted=0 AND upcoming=0
                   AND (tags LIKE '%paywall%' OR tags LIKE '%archive-preview%')
                   AND EXISTS(SELECT 1 FROM json_each(tags) WHERE value IN ('paywall','archive-preview'))
                   GROUP BY feed_id"""
            )
        }
        return stats, partial

    def feeds(self, playlists=False, *, _stats=None, _partial=None):
        # The reading list and saved playlists are not subscriptions: they have
        # their own views instead.
        if _stats is None or _partial is None:
            _stats, _partial = self._feed_stats()
        feeds = self.rows(
            """SELECT * FROM feeds WHERE deleted=0 AND id!=? AND (folder_id=?)=?
               ORDER BY title COLLATE NOCASE""",
            (READING_LIST, YOUTUBE, int(playlists)),
        )
        # One classification for the whole app: the library filter, the sidebar
        # dot and the feed list all read this instead of judging a feed again.
        stale = now(days=-STALE_DAYS)
        for f in feeds:
            st = _stats.get(f["id"])
            f["unread"] = st["unread"] if st else 0
            f["total"] = st["total"] if st else 0
            f["partial_items"] = _partial.get(f["id"], 0)
            f["health"] = (
                "error"
                if f["error"]
                else "stale"
                if (f["last_article"] or f["created"]) < stale
                else "partial"
                if f["partial_items"]
                else "healthy"
                if f["checked"]
                else "pending"
            )
            f["favicon"] = (
                urljoin(f["site_url"] or f["url"], "/favicon.ico") if f["url"].startswith("http") else None
            )
        return feeds

    def overview(self):
        stats, partial = self._feed_stats()
        feeds = self.feeds(_stats=stats, _partial=partial)
        playlists = self.feeds(playlists=True, _stats=stats, _partial=partial)
        folders = self.folders()
        # Compute folder descendants in memory instead of N+1 recursive CTEs.
        children = {}
        for f in folders:
            children.setdefault(f["parent_id"], []).append(f["id"])

        def tree(root_id):
            seen, stack = set(), [root_id]
            while stack:
                cur = stack.pop()
                if cur not in seen:
                    seen.add(cur)
                    stack.extend(children.get(cur, ()))
            return seen

        unread_by_folder = {}
        for feed in feeds:
            unread_by_folder[feed["folder_id"]] = unread_by_folder.get(feed["folder_id"], 0) + feed["unread"]
        for f in folders:
            f["unread"] = sum(unread_by_folder.get(fid, 0) for fid in tree(f["id"]))
        reading_st = stats.get(READING_LIST)
        counts = dict(
            total=sum(feed["total"] for feed in feeds),
            unread=sum(feed["unread"] for feed in feeds),
            starred=sum(st["starred"] for fid, st in stats.items() if fid == READING_LIST)
            + sum(stats[f["id"]]["starred"] for f in feeds if f["id"] in stats)
            + sum(stats[p["id"]]["starred"] for p in playlists if p["id"] in stats),
            bookmarks=sum(feed["unread"] for feed in feeds if feed["options"].get("bookmarked")),
            reading=reading_st["unread"] if reading_st else 0,
            youtube=sum(p["unread"] for p in playlists),
        )
        # The videos and podcasts pages count apart from All articles.
        for kind in SECTIONS:
            ids = {fid for f in folders if f.get("kind") == kind for fid in tree(f["id"])}
            on_page = [feed for feed in feeds if feed["folder_id"] in ids]
            counts[kind] = sum(feed["unread"] for feed in on_page)
            counts["unread"] -= counts[kind]
            counts["total"] -= sum(feed["total"] for feed in on_page)
        # Strip bulky internal cursor arrays (visited, pending) from backfill summaries.
        backfills = self.rows("SELECT * FROM jobs WHERE kind='backfill' ORDER BY created DESC")
        for b in backfills:
            if isinstance(b.get("result"), dict):
                b["result"] = {
                    k: v
                    for k, v in b["result"].items()
                    if k not in ("visited", "pending", "seen_posts", "page_batches")
                }
        return dict(
            feeds=feeds,
            playlists=playlists,
            folders=folders,
            counts=counts,
            settings=self.settings(),
            vimeo=self.vimeo_status(),
            jobs=self.rows("SELECT * FROM jobs ORDER BY created DESC LIMIT 30"),
            backfills=backfills,
            downloads=self.rows("SELECT * FROM jobs WHERE kind='download' ORDER BY created DESC"),
            queue=self.queue(),
            undo=self.rows("SELECT id,label FROM undo ORDER BY created DESC LIMIT 1"),
            worker=self.rows("SELECT value FROM settings WHERE key='worker_heartbeat'"),
        )

    def queue(self):
        """The worker's backlog by kind: what is waiting, what ran in the last day, and
        how many older articles the archives have brought in so far."""
        day = now(days=-1)
        rows = self.rows(
            """SELECT kind,
              coalesce(sum(status IN ('queued','running')),0) waiting,
              coalesce(sum(status='done' AND updated>?),0) done,
              coalesce(sum(status='failed' AND updated>?),0) failed,
              coalesce(sum(CASE WHEN kind='backfill' THEN json_extract(result,'$.articles') END),0) articles
              FROM jobs GROUP BY kind""",
            (day, day),
        )
        return {r["kind"]: r for r in rows}

    def discover(self, url):
        url = safe_url(url)
        # In the EU YouTube answers a feed reader with its consent page; the
        # SOCS cookie declines it, as for watch pages.
        data, final, headers = fetch(url, {"cookie": "SOCS=CAI"} if is_youtube(url) else None)
        if is_youtube(final):
            soup = BeautifulSoup(data, "html.parser")
            channel = soup.select_one('meta[itemprop="channelId"]')
            # A video page names its channel; a channel page (/@name) names itself.
            match = regex.search(
                r'"(?:channelId|externalId)"\s*:\s*"(UC[\w-]+)"', data.decode(errors="replace")
            )
            channel_id = channel.get("content") if channel else match[1] if match else None
            name = soup.select_one('meta[property="og:title"]')
            if channel_id:
                return [
                    {
                        "url": f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                        "title": (name.get("content") if name and not VIDEO_PAGE.match(final) else "")
                        or "YouTube channel",
                        "kind": "videos",
                    }
                ]
        # Each feed says what it carries, so it is offered the folders for its page.
        links = from_http_response(final, data, headers)
        if links:
            return [
                {
                    "url": link.href,
                    "title": link.title or link.href,
                    "kind": classify_feed(link.href) if i < 8 else "",
                }
                for i, link in enumerate(links)
            ]
        # Validate a direct feed with the same parsers as retrieval, without
        # subscribing or fetching it a second time. MIME alone is not evidence.
        try:
            feed, entries = parse_feed(final, data, headers)
            return [{"url": final, "title": feed.title or final, "kind": feed_kind(final, entries)}]
        except Exception:
            pass
        # Sites that advertise no feed often still serve one at a conventional
        # path, link it from the page body, or allow-list it in robots.txt.
        for candidate in feed_guesses(final, data):
            try:
                body, url, head = fetch(candidate)
                feed, entries = parse_feed(url, body, head)
            except Exception:
                continue
            page_title = BeautifulSoup(data, "html.parser").title
            title = feed.title or (page_title.get_text(strip=True) if page_title else "") or url
            return [{"url": url, "title": title, "kind": feed_kind(url, entries)}]
        raise ValueError("No feed found. Try an explicit feed URL or configure a site scraper.")

    def subscribe(self, url, folder_id="inbox", title="", options=None):
        url = safe_url(url)
        options = self.validate_options(options or {})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = [
                f
                for f in self.rows("SELECT url,title FROM feeds WHERE deleted=0")
                if same_feed(f["url"], url)
            ]
            if existing:
                raise ValueError(f"Already subscribed to this feed as {existing[0]['title']}.")
            return self._subscribe(url, folder_id, title, options)

    def _subscribe(self, url, folder_id, title, options):
        """Write a validated subscription and job in the caller's transaction.

        The worker creates reader's cache on first refresh; import is one app-DB
        transaction and never commits a half-imported library or reader cache.
        """
        self.one("SELECT id FROM folders WHERE id=?", (folder_id,))
        existing = self.rows("SELECT id FROM feeds WHERE url=?", (url,))
        id = existing[0]["id"] if existing else uid()
        self.db.execute(
            """INSERT INTO feeds(id,url,title,folder_id,options,created)
              VALUES(?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET deleted=0,folder_id=excluded.folder_id""",
            (
                id,
                url,
                title.strip() or urlsplit(url).hostname,
                folder_id,
                json.dumps(
                    options
                    | {
                        "custom_title": bool(title.strip()),
                        "hue": self.one("SELECT count(*) n FROM feeds")["n"] % 14,
                    }
                ),
                now(),
            ),
        )
        self._enqueue("refresh", {"feed_id": id})
        return {"id": id}

    def validate_options(self, options):
        allowed = {
            "custom_title",
            "hue",
            "interval",
            "archive",
            "extract",
            "selector",
            "user_agent",
            "cookie",
            "proxy",
            "scrape_selector",
            "scrape_link",
            "backfill_url",
            "retention_days",
            "transcript_selector",
            "bookmarked",
            "mark_read",
        }
        if set(options) - allowed:
            raise ValueError("Unknown feed option.")
        if "hue" in options and (type(options["hue"]) is not int or not 0 <= options["hue"] < 14):
            raise ValueError("Invalid feed hue.")
        if options.get("interval") is not None and not 5 <= int(options["interval"]) <= 10080:
            raise ValueError("Refresh interval must be 5–10080 minutes, or null for automatic.")
        days = options.get("retention_days")
        if days is not None and (
            isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 <= days <= 36500
        ):
            raise ValueError("Feed retention must be 0–36500 days, or null for the global setting.")
        for key in ("archive", "extract", "bookmarked", "mark_read"):
            if key in options and not isinstance(options[key], bool):
                raise ValueError(f"{key} must be a boolean.")
        for key in ("selector", "scrape_selector", "scrape_link", "transcript_selector"):
            if options.get(key):
                BeautifulSoup("", "html.parser").select(options[key])
        if options.get("backfill_url"):
            safe_url(options["backfill_url"])
        if options.get("proxy"):
            safe_url(options["proxy"])
        return options

    def edit_feed(self, id, title=None, folder_id=None, options=None, tags=None):
        f = self.one("SELECT * FROM feeds WHERE id=?", (id,))
        if folder_id:
            self.one("SELECT id FROM folders WHERE id=?", (folder_id,))
        opts = f["options"] | (options or {})
        if title is not None:
            opts["custom_title"] = bool(title.strip())
        self.validate_options(opts)
        interval = self.refresh_interval(id, opts)
        reschedule = opts.get("interval") != f["options"].get("interval")
        with self.db:
            self.db.execute(
                "UPDATE feeds SET title=?,folder_id=?,options=?,tags=? WHERE id=?",
                (
                    title.strip() or f["title"] if title is not None else f["title"],
                    folder_id or f["folder_id"],
                    json.dumps(opts),
                    json.dumps(tags if tags is not None else f["tags"]),
                    id,
                ),
            )
            if reschedule:
                self.db.execute(
                    "UPDATE feeds SET interval=?,next_check=? WHERE id=?",
                    (interval, now(minutes=interval), id),
                )
        return {"ok": True}

    def bulk_feeds(self, ids, action, folder_id=None, tags=None):
        if action not in ("move", "tag", "delete", "refresh"):
            raise ValueError("Unknown bulk operation.")
        feeds = [self.one("SELECT * FROM feeds WHERE id=?", (id,)) for id in ids]
        if action == "move":
            self.one("SELECT id FROM folders WHERE id=?", (folder_id,))
        with self.db:
            undo = (
                self._undo(
                    "Delete subscriptions", [("feeds", f["id"], {"deleted": f["deleted"]}) for f in feeds]
                )
                if action == "delete"
                else None
            )
            for f in feeds:
                if action == "delete":
                    self.db.execute("UPDATE feeds SET deleted=1 WHERE id=?", (f["id"],))
                elif action == "move":
                    self.db.execute("UPDATE feeds SET folder_id=? WHERE id=?", (folder_id, f["id"]))
                elif action == "tag":
                    self.db.execute("UPDATE feeds SET tags=? WHERE id=?", (json.dumps(tags or []), f["id"]))
        if action == "refresh":
            for f in feeds:
                self.enqueue("refresh", {"feed_id": f["id"], "manual": True})
        return {"ok": True, "undo": undo}

    def _where(
        self,
        view="all",
        feed_id=None,
        folder_id=None,
        unread=False,
        q="",
        tag=None,
        titles_only=False,
        **ignored,
    ):
        where, args = ["a.deleted=0", "a.upcoming=0", "f.deleted=0"], []
        if feed_id:
            where.append("a.feed_id=?")
            args.append(feed_id)
        if folder_id:
            ids = self.descendants(folder_id)
            where.append("f.folder_id IN (" + ",".join("?" for _ in ids) + ")")
            args.extend(ids)
        if unread:
            where.append("a.read=0")
        if view == "starred":
            where.append("a.starred=1")
        if view == "history":
            where.append("EXISTS(SELECT 1 FROM events e WHERE e.article_id=a.id AND e.kind='open')")
        if view == "bookmarks":
            where.append("json_extract(f.options,'$.bookmarked')=1")
        # Reading-list articles and saved videos show in their own views, and in
        # Saved and History.
        if view == "reading":
            where.append("a.feed_id=?")
            args.append(READING_LIST)
        elif view == "youtube":
            where.append("f.folder_id=?")
            args.append(YOUTUBE)
        elif view in SECTIONS:
            ids = self.section_folders()[view]
            where.append("f.folder_id IN (" + ",".join("?" for _ in ids) + ")")
            args.extend(ids)
        elif view in ("all", "bookmarks"):
            where.append("a.feed_id!=?")
            args.append(READING_LIST)
            if not feed_id:
                where.append("f.folder_id!=?")
                args.append(YOUTUBE)
            # Videos and podcasts have pages of their own; a bookmark brings a
            # feed back wherever it is, as does narrowing to it.
            if view == "all" and not feed_id and not folder_id:
                ids = [id for ids in self.section_folders().values() for id in ids]
                where.append("f.folder_id NOT IN (" + ",".join("?" for _ in ids) + ")")
                args.extend(ids)
        if tag:
            where.append("EXISTS(SELECT 1 FROM json_each(a.tags) WHERE value=?)")
            args.append(tag)
        if q.strip():
            # Literal tokens make punctuation and user input safe FTS queries;
            # each one matches as a prefix, so a query finds words as they are typed.
            terms = regex.findall(r"[\p{L}\p{N}_]+", q)[:30]
            if terms:
                where.append("a.rowid IN (SELECT rowid FROM article_search WHERE article_search MATCH ?)")
                match = " AND ".join('"' + t + '"*' for t in terms)
                args.append("title : (" + match + ")" if titles_only else match)
            else:
                where.append("0")
        return " AND ".join(where), args

    def articles(
        self,
        view="all",
        feed_id=None,
        folder_id=None,
        unread=False,
        q="",
        tag=None,
        sort="newest",
        offset=0,
        limit=100,
        deduplicate=True,
        titles_only=False,
        include_excerpt=True,
    ):
        where, args = self._where(
            view=view,
            feed_id=feed_id,
            folder_id=folder_id,
            q=q,
            tag=tag,
            titles_only=titles_only,
        )
        source = ARTICLES
        if view == "history":
            # Drive History from the indexed events table instead of scanning all articles.
            where = where.replace(
                " AND EXISTS(SELECT 1 FROM events e WHERE e.article_id=a.id AND e.kind='open')", ""
            )
            source = (
                "FROM (SELECT article_id, max(created) opened_at FROM events WHERE kind='open' GROUP BY article_id) he "
                "JOIN articles a ON a.id=he.article_id JOIN feeds f ON f.id=a.feed_id"
            )
        if deduplicate and view not in ("starred", "reading", "youtube"):
            # A suppressed story must have an earlier surviving match. Fast path checks
            # the recorded duplicate_of primary key in O(1); if that original was deleted,
            # cannot hide others (the reading list, a saved video) or the row predates
            # duplicate_of, fall back to a bounded 7-day scan.
            # A saved video is never hidden behind a channel's copy of it.
            where += """ AND (a.duplicate=0 OR f.folder_id='youtube' OR (
                (a.duplicate_of IS NULL OR NOT EXISTS(
                    SELECT 1 FROM articles b JOIN feeds bf ON bf.id=b.feed_id
                    WHERE b.id=a.duplicate_of AND b.deleted=0 AND bf.deleted=0
                    AND b.feed_id!='chrome' AND bf.folder_id!='youtube'))
                AND NOT EXISTS(
                    SELECT 1 FROM articles b JOIN feeds bf ON bf.id=b.feed_id
                    WHERE b.deleted=0 AND bf.deleted=0 AND b.feed_id!=a.feed_id AND b.feed_id!='chrome'
                    AND bf.folder_id!='youtube'
                    AND b.added>=datetime(a.added,'-7 days')
                    AND (b.added<a.added OR (b.added=a.added AND b.id<a.id))
                    AND title_similarity(a.title,b.title)>=94)))"""
        newest, oldest = ("DESC", "ASC") if sort != "oldest" else ("ASC", "DESC")
        if view == "history":
            order = "he.opened_at DESC"
        elif view == "youtube" or (feed_id or "").startswith(PLAYLISTS):
            # A playlist lists what was saved last first, not what was uploaded
            # last; one sync's arrivals keep YouTube's own order.
            order = f"""coalesce(json_extract(a.meta,'$.saved'),a.added) {newest},
              json_extract(a.meta,'$.position') {oldest}"""
        else:
            order = "a.published " + newest
        # Hiding read articles shortens the page, not the place: the heading
        # still counts everything in it.
        counts = self.one(f"SELECT count(*) n, coalesce(sum(a.read=0),0) unread {source} WHERE {where}", args)
        shown = counts["unread"] if unread else counts["n"]
        if unread:
            where += " AND a.read=0"
        excerpt_col = "substr(a.text,1,190) excerpt" if include_excerpt else "'' excerpt"
        items = self.rows(
            f"""SELECT a.id,a.feed_id,a.title,a.url,a.author,a.published,a.read,a.starred,
          a.read_at,a.words,a.tags,a.duplicate,{excerpt_col},f.title feed_title,f.folder_id,
          CASE WHEN f.folder_id='youtube' THEN a.meta END meta,a.duration,
          EXISTS(SELECT 1 FROM json_each(a.enclosures) e WHERE json_extract(e.value,'$.type') LIKE 'audio/%'
            OR {AUDIO_LINK}) audio
          {source} WHERE {where} ORDER BY {order},a.id LIMIT ? OFFSET ?""",
            [*args, max(1, min(int(limit), 300)), max(0, int(offset))],
        )
        for a in items:
            if a["feed_id"] == READING_LIST:
                a["feed_title"] = site_name(a["url"])
        return {"items": items, "total": shown, "all": counts["n"], "unread": counts["unread"]}

    def article(self, id):
        a = self.one(
            f"SELECT a.*,f.title feed_title,f.url feed_url,f.options {ARTICLES} WHERE a.id=?",
            (id,),
        )
        a["source_url"] = a["url"]
        a["url"] = a["url"] or a["feed_url"]
        a.pop("feed_url")
        a["reading_minutes"] = max(1, math.ceil(a["words"] / 230))
        a["embed"] = embed_url(a["url"], self.settings()["invidious"])
        if a["guid"].startswith(VIMEO_GUID):
            a["video_password"] = self._stored("video_passwords", {}).get(
                a["guid"].removeprefix(VIMEO_GUID), ""
            )
        a["downloads"] = self.rows(
            "SELECT id,status,error,json_extract(payload,'$.url') url FROM jobs WHERE kind='download' AND json_extract(payload,'$.article_id')=? ORDER BY created DESC",
            (id,),
        )
        a.pop("options")
        a["extracting"] = bool(
            self.rows(
                "SELECT 1 FROM jobs WHERE kind='extract' AND status IN ('queued','running') AND json_extract(payload,'$.article_id')=?",
                (id,),
            )
        )
        if a["feed_id"] == READING_LIST:
            a["feed_title"] = site_name(a["url"])
        return a

    def _undo(self, label, snapshots):
        id = uid()
        self.db.execute("INSERT INTO undo VALUES (?,?,?,?)", (id, label, json.dumps(snapshots), now()))
        return id

    def change_articles(self, ids, read=None, starred=None, deleted=None, tags=None, opened=False):
        if len(ids) > 10000:
            raise ValueError("Batch too large.")
        changes = {
            k: int(v) for k, v in dict(read=read, starred=starred, deleted=deleted).items() if v is not None
        }
        if tags is not None:
            changes["tags"] = json.dumps(tags)
        if read is True:
            changes["read_at"] = now()
        if read is not None:
            changes["state_changed"] = now()
        if not changes and not opened:
            return {"ok": True}
        undo = None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            articles = [
                dict(self.db.execute("SELECT * FROM articles WHERE id=?", (id,)).fetchone() or {})
                for id in ids
            ]
            if any(not a for a in articles):
                raise ValueError("Article not found.")
            # Opening alone changes nothing to undo; it only goes into History.
            if changes:
                undo = self._undo(
                    "Article changes", [("articles", a["id"], {k: a[k] for k in changes}) for a in articles]
                )
            for a in articles:
                if changes:
                    self.db.execute(
                        "UPDATE articles SET " + ",".join(k + "=?" for k in changes) + " WHERE id=?",
                        [*changes.values(), a["id"]],
                    )
                if opened or (read is not None and bool(read) != bool(a["read"])):
                    self.db.execute(
                        "INSERT INTO events(article_id,feed_id,kind,created) VALUES(?,?,?,?)",
                        (a["id"], a["feed_id"], "open" if opened else "read" if read else "unread", now()),
                    )
        return {"ok": True, "undo": undo} if undo else {"ok": True}

    def mark_all(self, feed_id=None, folder_id=None, view="all", q="", tag=None, titles_only=False):
        where, args = self._where(
            feed_id=feed_id,
            folder_id=folder_id,
            view=view,
            q=q,
            tag=tag,
            unread=True,
            titles_only=titles_only,
        )
        # One snapshot, one transaction, regardless of stream size.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            articles = self.rows(
                f"SELECT a.id,a.read,a.read_at {ARTICLES} WHERE {where}",
                args,
            )
            ids = [a["id"] for a in articles]
            undo = self._undo(
                "Mark stream as read",
                [("articles", a["id"], {"read": a["read"], "read_at": a["read_at"]}) for a in articles],
            )
            self.db.executemany(
                "UPDATE articles SET read=1,read_at=?,state_changed=? WHERE id=?",
                [(now(), now(), id) for id in ids],
            )
        return {"count": len(ids), "undo": undo}

    def undo(self, id=None):
        item = (
            self.one("SELECT * FROM undo WHERE id=?", (id,))
            if id
            else self.one("SELECT * FROM undo ORDER BY created DESC LIMIT 1")
        )
        with self.db:
            for table, key, values in json.loads(item["snapshot"]):
                if table not in ("feeds", "articles") or set(values) - {
                    "deleted",
                    "read",
                    "read_at",
                    "starred",
                    "tags",
                    "state_changed",
                }:
                    raise ValueError("Invalid undo snapshot.")
                if "read" in values:
                    values["state_changed"] = now()
                self.db.execute(
                    f"UPDATE {table} SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                    [*values.values(), key],
                )
            self.db.execute("DELETE FROM undo WHERE id=?", (item["id"],))
        return {"ok": True}

    def rules(self):
        return self.rows("SELECT * FROM rules ORDER BY rowid")

    def save_rule(
        self,
        name,
        field,
        pattern,
        action,
        value="",
        feed_id=None,
        enabled=True,
        id=None,
        is_regex=True,
        negate=False,
        feed_negate=False,
        conditions=(),
    ):
        conditions = clean_conditions(conditions)
        _, compiled, _ = compile_whole(
            dict(
                field=field,
                action=action,
                pattern=pattern,
                is_regex=is_regex,
                negate=negate,
                conditions=conditions,
            )
        )
        if action == "rewrite":
            problem = replacement_error(compiled, value)
            if problem:
                raise ValueError(problem)
        if action == "tag" and not value.strip():
            raise ValueError("A tag rule needs a tag.")
        if feed_id:
            self.one("SELECT id FROM feeds WHERE id=?", (feed_id,))
        id = id or uid()
        with self.db:
            # Named columns, so adding one later cannot shift a positional insert.
            # The upsert keeps the rowid, and with it the rule's place in the order.
            self.db.execute(
                """INSERT INTO rules
                (id,name,field,pattern,action,value,feed_id,enabled,is_regex,negate,feed_negate,conditions)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,field=excluded.field,pattern=excluded.pattern,action=excluded.action,
                value=excluded.value,feed_id=excluded.feed_id,enabled=excluded.enabled,
                is_regex=excluded.is_regex,negate=excluded.negate,feed_negate=excluded.feed_negate,
                conditions=excluded.conditions""",
                (
                    id,
                    name,
                    field,
                    pattern,
                    action,
                    value,
                    feed_id,
                    int(enabled),
                    int(is_regex),
                    int(bool(negate)),
                    int(bool(feed_negate and feed_id)),
                    json.dumps(conditions),
                ),
            )
        return {"id": id}

    def validate_rule(self, pattern, is_regex=True, action="read", value="", field="title"):
        """Compile a draft with the engine that runs it, so the check cannot lie."""
        lines, problems = rule_lines(pattern), []
        for number, line in enumerate(lines, 1):
            try:
                compiled = regex.compile(line if is_regex else regex.escape(line), regex.I)
            except regex.error as error:
                problems.append({"line": number, "pattern": line, "error": str(error)})
                continue
            # A pattern still searching a small hostile string will never finish a library.
            try:
                compiled.search("a" * 4000 + "!", timeout=RULE_TIMEOUT / 2)
            except TimeoutError:
                problems.append({"line": number, "pattern": line, "slow": True})
        problem = None
        if action == "rewrite" and lines and not problems:
            problem = replacement_error(compile_rule(pattern, is_regex), value)
        if action == "tag" and not (value or "").strip():
            problem = "A tag rule needs a tag."
        return {"lines": len(lines), "errors": problems, "value_error": problem}

    def delete_rule(self, id):
        with self.db:
            self.db.execute("DELETE FROM rules WHERE id=?", (id,))
        return {"ok": True}

    def matchers(self, rules=None):
        """Enabled rules with their lines compiled once, in execution order.

        Compiling here rather than per article is what makes a whole-library pass
        cheap. A rule that no longer compiles is skipped rather than raised: one
        bad row must not stop every article from being ingested.
        """
        ready = []
        for rule in self.rules() if rules is None else rules:
            if not rule["enabled"]:
                continue
            try:
                ready.append(compile_whole(rule))
            except ValueError:
                continue
        return ready

    @staticmethod
    def apply_matchers(a, matchers):
        """Run compiled rules over one article, reporting what actually changed.

        Pure: it neither sanitizes nor writes, so a preview and a real pass agree
        by construction. A rule counts as fired only when it altered the article,
        which is what lets the preview promise "would change" and not "matches".
        The two are reported separately, because a rule that matches while
        changing nothing is already done, not misspelt.
        Returns the columns that changed, the rules that changed them, the rules
        whose pattern hit at all, and any that ran out of time on this article.
        """
        changed, fired, matched, slow = set(), [], [], []
        for rule, patterns, extra in matchers:
            # Scoped to one feed, or to every feed but that one.
            if rule["feed_id"] and (rule["feed_id"] == a["feed_id"]) == bool(rule.get("feed_negate")):
                continue
            tests = [(rule["field"], patterns, bool(rule.get("negate"))), *extra]
            try:
                # Every condition must hold; a negated one holds when no line matches.
                if not all(
                    any(p.search(str(a.get(field, "")), timeout=RULE_TIMEOUT) for p in ps) != negate
                    for field, ps, negate in tests
                ):
                    continue
                if rule["action"] == "rewrite":
                    body = a["body"]
                    for p in patterns:
                        body = p.sub(rule["value"], body, timeout=RULE_TIMEOUT)
            except TimeoutError:
                # This rule cannot finish on this article. Skip the pair, not the
                # article: the other rules still have work to do here.
                slow.append(rule["id"])
                continue
            except regex.error:
                continue
            matched.append(rule["id"])
            if rule["action"] == "rewrite":
                if body == a["body"]:
                    continue
                a["body"] = body
                changed.add("body")
            elif rule["action"] == "tag":
                tags = sorted(set(a["tags"] + [rule["value"]]))
                if tags == a["tags"]:
                    continue
                a["tags"] = tags
                changed.add("tags")
            else:
                column = RULE_STATE[rule["action"]]
                if a[column]:
                    continue
                a[column] = 1
                changed.add(column)
            fired.append(rule["id"])
        return changed, fired, matched, slow

    def apply_rules(self, a, matchers=None):
        """Ingest path: run the rules, and re-sanitize/re-derive text only if a rewrite changed body."""
        changed, _, _, _ = self.apply_matchers(a, self.matchers() if matchers is None else matchers)
        if "body" in changed:
            a["body"] = sanitize(a["body"], a["url"])
            a["text"] = plain(a["body"])
        elif not a.get("text") and a.get("body"):
            a["text"] = plain(a["body"])
        a["words"] = len(a["text"].split()) + len(a.get("transcript", "").split())
        return a

    def ingest(self, *args, **kwargs):
        return self.ingest_new(*args, **kwargs)[0]

    def ingest_new(self, *args, **kwargs):
        """Ingest an entry and say whether it was a new article, not an update."""
        # Do CPU-heavy HTML sanitization and plain-text extraction before acquiring
        # the SQLite write lock, so concurrent API writes do not wait on BeautifulSoup.
        url = kwargs.get("url") if "url" in kwargs else (args[3] if len(args) > 3 else "")
        body = kwargs.get("body") if "body" in kwargs else (args[4] if len(args) > 4 else "")
        title = kwargs.get("title") if "title" in kwargs else (args[2] if len(args) > 2 else "")
        clean = clean_url(url) if urlsplit(url).scheme in ("http", "https") else ""
        if body and not looks_like_html(body):
            body = text_html(body)
        sanitized = sanitize(body, clean)
        text = plain(sanitized)
        digest = fingerprint(title, text)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._ingest(*args, _prepared=(clean, sanitized, text, digest), **kwargs)

    def _ingest(
        self,
        feed_id,
        guid,
        title,
        url,
        body="",
        author="",
        published=None,
        enclosures=None,
        transcript="",
        tags=None,
        read=False,
        duration=0,
        _prepared=None,
    ):
        # Publisher links reach window.open and <a href>; keep only web URLs.
        if _prepared is not None:
            url, body, text, digest = _prepared
        else:
            url = clean_url(url) if urlsplit(url).scheme in ("http", "https") else ""
            if body and not looks_like_html(body):  # e.g. a YouTube description, from any source
                body = text_html(body)
            body = sanitize(body, url)
            text = plain(body)
            digest = fingerprint(title, text)
        if enclosures is not None:
            enclosures = [e for e in enclosures if urlsplit(e.get("href") or "").scheme in ("http", "https")]
        guid = guid or url or digest
        if self.rows("SELECT 1 FROM tombstones WHERE feed_id=? AND guid=?", (feed_id, guid)):
            return None, False
        # The same item under its id first, then the same content under a new id,
        # then the same link. A title alone is not content: linkless entries and
        # saved pages that merely share a <title> stay separate.
        existing = self.rows(
            """SELECT * FROM articles WHERE feed_id=?
              AND (guid=? OR (fingerprint=? AND text!='') OR (url=? AND url!=''))
              ORDER BY (guid=?) DESC, (fingerprint=?) DESC LIMIT 1""",
            (feed_id, guid, digest, url, guid, digest),
        )
        # Some podcast feeds link every episode to the show's home page; two
        # episodes with their own ids and different audio are not one article.
        if existing and existing[0]["guid"] != guid and existing[0]["fingerprint"] != digest:
            audio = {e.get("href") for e in enclosures or []}
            theirs = {e.get("href") for e in existing[0]["enclosures"]}
            if audio and theirs and audio.isdisjoint(theirs):
                existing = []
        if existing:
            a = existing[0]
            previous = a.copy()
            if transcript and not a["transcript"]:
                a["transcript"] = transcript
                a["words"] += len(transcript.split())
            if enclosures is not None:
                a["enclosures"] = enclosures
            if duration and not a["duration"]:
                a["duration"] = duration
            if a["guid"] == guid:
                a.update(
                    title=title or a["title"],
                    author=author or a["author"],
                    # A date still in the future keeps the one it was stored with.
                    published=(not_future(published) == published and published) or a["published"],
                )
                if not a["extracted"]:
                    a["url"] = url or a["url"]
            if a["guid"] == guid and a["fingerprint"] != digest:
                a.update(title=title or a["title"], author=author or a["author"], fingerprint=digest)
                if not a["extracted"]:
                    a["body"] = body
                    a["text"] = text
                a = self.apply_rules(a, [] if feed_id.startswith(PLAYLISTS) else None)
            if a != previous:
                self._write_article(
                    a,
                    "title author body text words fingerprint tags read starred "
                    "deleted url published enclosures transcript duration".split(),
                )
            return a["id"], False
        # A feed set to arrive read keeps its articles without asking for attention.
        feed = self.db.execute("SELECT options FROM feeds WHERE id=?", (feed_id,)).fetchone()
        read = read or bool(feed and json.loads(feed["options"]).get("mark_read"))
        a = dict(
            id=uid(),
            feed_id=feed_id,
            guid=guid,
            url=url,
            title=title or "(Untitled)",
            author=author or "",
            published=not_future(published) or now(),
            added=now(),
            body=body,
            text=text,
            transcript=transcript,
            enclosures=enclosures or [],
            tags=tags or [],
            read=int(read),
            starred=0,
            deleted=0,
            duplicate=0,
            duplicate_of=None,
            read_at=None,
            words=0,
            fingerprint=digest,
            extracted=0,
            state_changed=None,
            duration=duration,
            meta={},
        )
        if len(title) >= 20:
            recent = self.rows(
                "SELECT id,title,feed_id FROM articles WHERE deleted=0 AND upcoming=0 AND published>? ORDER BY published DESC LIMIT 1000",
                (now(days=-7),),
            )
            match = next(
                (
                    x["id"]
                    for x in recent
                    if x["feed_id"] != feed_id and ratio(title.casefold(), x["title"].casefold()) >= 94
                ),
                None,
            )
            if match:
                a["duplicate"] = 1
                a["duplicate_of"] = match
        a = self.apply_rules(a, [] if feed_id.startswith(PLAYLISTS) else None)
        self.db.execute(
            "INSERT INTO articles (" + ",".join(a) + ") VALUES (" + ",".join("?" for _ in a) + ")",
            [json.dumps(v) if k in JSON_FIELDS else v for k, v in a.items()],
        )
        return a["id"], True

    def _write_article(self, a, columns):
        """Store the named columns of an article dict; JSON fields encode themselves."""
        self.db.execute(
            "UPDATE articles SET " + ",".join(c + "=?" for c in columns) + " WHERE id=?",
            [json.dumps(a[c]) if c in JSON_FIELDS else a[c] for c in columns] + [a["id"]],
        )

    def enqueue(self, kind, payload=None):
        if kind not in (
            "refresh",
            "extract",
            "download",
            "backfill",
            "purge",
            "rules",
            "video",
            "maintain",
            "vimeo",
        ):
            raise ValueError("Unknown job type.")
        payload = payload or {}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._enqueue(kind, payload)

    def _enqueue(self, kind, payload):
        if kind == "backfill":
            if set(payload) - {"feed_id", "url", "max_pages"}:
                raise ValueError("Unknown backfill option.")
            self.one("SELECT id FROM feeds WHERE id=? AND deleted=0", (payload.get("feed_id"),))
            if payload.get("url"):
                safe_url(payload["url"])
            pending = self.rows(
                "SELECT id FROM jobs WHERE kind='backfill' AND json_extract(payload,'$.feed_id')=? AND status IN ('queued','running','paused','failed') ORDER BY created DESC LIMIT 1",
                (payload["feed_id"],),
            )
            if pending:
                self.db.execute(
                    "UPDATE jobs SET status='queued' WHERE id=? AND status IN ('paused','failed')",
                    (pending[0]["id"],),
                )
                return pending[0]
        if kind == "refresh":
            if set(payload) - {"feed_id", "manual"}:
                raise ValueError("Unknown refresh option.")
            # A feed the user asks for now jumps ahead of a queued library-wide
            # refresh: promote its pending job rather than adding a second one.
            # One refresh per feed at a time: a second request only raises the
            # urgency of the one already queued. A scheduled check adds nothing
            # to one that is running; a request made now fetches again after it.
            if payload.get("feed_id"):
                urgency = payload.get("manual") or 0
                pending = self.rows(
                    "SELECT id,payload,status FROM jobs WHERE kind='refresh' AND json_extract(payload,'$.feed_id')=?"
                    " AND status IN ('queued','running') ORDER BY status='queued' DESC",
                    (payload["feed_id"],),
                )
                queued = [j for j in pending if j["status"] == "queued"]
                if queued and urgency > (queued[0]["payload"].get("manual") or 0):
                    # Its turn is now: after anything promoted before it.
                    self.db.execute(
                        "UPDATE jobs SET payload=?,updated=? WHERE id=?",
                        (json.dumps(payload, sort_keys=True), now(), queued[0]["id"]),
                    )
                if queued or (pending and not urgency):
                    return {"id": pending[0]["id"]}
        # An extraction someone is waiting for (an open article) goes ahead of
        # the backlog, e.g. a thousand pages from a Reading List import.
        asked = kind == "extract" and bool(payload.pop("asked", False))
        encoded = json.dumps(payload, sort_keys=True)
        # A Vimeo sync reads the accounts when it starts: one asked for while it
        # runs (another account connected, Sync now) must run after it.
        statuses = "('queued')" if kind == "vimeo" else "('queued','running')"
        pending = self.rows(
            f"SELECT id FROM jobs WHERE kind=? AND payload=? AND status IN {statuses}",
            (kind, encoded),
        )
        if pending:
            if asked:
                self.db.execute(
                    "UPDATE jobs SET result=json_set(coalesce(result,'{}'),'$.asked',1) WHERE id=?",
                    (pending[0]["id"],),
                )
            return pending[0]
        id = uid()
        self.db.execute(
            "INSERT INTO jobs(id,kind,payload,created,updated,result) VALUES(?,?,?,?,?,?)",
            (id, kind, encoded, now(), now(), json.dumps({"asked": 1}) if asked else None),
        )
        return {"id": id}

    def recent_dates(self, feed_id):
        return [
            aware(a["published"])
            for a in self.rows(
                "SELECT published FROM articles WHERE feed_id=? ORDER BY published DESC LIMIT 25", (feed_id,)
            )
        ]

    def refresh_interval(self, feed_id, options, dates=None):
        if options.get("interval"):
            return int(options["interval"])
        dates = self.recent_dates(feed_id) if dates is None else dates
        since = datetime.now(timezone.utc) - timedelta(days=RHYTHM_DAYS)
        dates = [d for d in dates if d > since]
        gaps = [(a - b).total_seconds() / 60 for a, b in zip(dates, dates[1:]) if a > b]
        return int(
            max(MIN_INTERVAL, min(MAX_INTERVAL, statistics.median(gaps) / 2)) if gaps else MAX_INTERVAL
        )

    # Whether the network itself is down, remembered briefly so a pass over
    # hundreds of feeds asks once rather than once per feed.
    network_checked = (0.0, True)

    def network_up(self, failing):
        checked, up = Core.network_checked
        if time.monotonic() - checked < 30:
            return up
        hosts = {
            urlsplit(f["url"]).hostname
            for f in self.rows(
                "SELECT url FROM feeds WHERE deleted=0 AND url LIKE 'http%' AND error IS NULL"
                " AND checked IS NOT NULL ORDER BY checked DESC LIMIT 20"
            )
        } - {urlsplit(failing).hostname, None}
        up = not hosts
        for host in list(hosts)[:3]:
            try:
                socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                up = True
                break
            except OSError:
                continue
        Core.network_checked = (time.monotonic(), up)
        return up

    def refresh(self, feed_id):
        f = self.one("SELECT * FROM feeds WHERE id=? AND deleted=0", (feed_id,))
        if not f["url"].startswith("http"):
            return {"new": 0}
        # A new subscription starts read: its existing posts are history, not a backlog.
        read = self.settings()["new_feed_read"] and not self.rows(
            "SELECT 1 FROM articles WHERE feed_id=? LIMIT 1", (feed_id,)
        )
        extract = self.extracts(f["options"])
        try:
            options = request_options(f)
            if options.get("scrape_selector"):
                new = self.scrape(f, read, extract)
            else:
                moved = []
                durations = {}
                with self.reader(options, moved, durations) as reader:
                    reader.add_feed(f["url"], exist_ok=True)
                    reader.update_feed(f["url"])
                    rf = reader.get_feed(f["url"])
                    new = 0
                    for entry in reader.get_entries(feed=f["url"]):
                        transcript = ""
                        transcript_links = [
                            e
                            for e in entry.enclosures
                            if e.type
                            in (
                                "text/plain",
                                "text/vtt",
                                "application/srt",
                                "application/x-subrip",
                                "application/json",
                            )
                        ]
                        stored = self.rows(
                            "SELECT transcript FROM articles WHERE feed_id=? AND guid=?", (feed_id, entry.id)
                        )
                        if not stored or not stored[0]["transcript"]:
                            for link in transcript_links:
                                try:
                                    raw, _, _ = fetch(urljoin(f["url"], link.href), options)
                                    if link.type == "application/json":
                                        document = json.loads(raw)
                                        transcript = "\n".join(
                                            s.get("body", s.get("text", ""))
                                            for s in document.get("segments", [])
                                        )
                                    else:
                                        transcript = plain(raw.decode("utf-8", errors="replace"))
                                    break
                                except Exception:
                                    continue  # A broken optional transcript must not break the feed.
                        id, added = self.ingest_new(
                            feed_id, **entry_fields(entry, durations), transcript=transcript, read=read
                        )
                        if added:
                            new += 1
                            if extract and id:
                                self.enqueue("extract", {"article_id": id})
                    with self.db:
                        self.db.execute(
                            "UPDATE feeds SET title=CASE WHEN json_extract(options,'$.custom_title') THEN title ELSE ? END,site_url=? WHERE id=?",
                            (
                                rf.title or f["title"],
                                rf.link or "",
                                feed_id,
                            ),
                        )
                    # Follow a permanent move unless the destination is already a
                    # subscription (a duplicate in an import, or a blog that moved
                    # onto a feed the user also subscribed to): the old URL keeps
                    # redirecting, and renaming would only fail on the unique URL.
                    # An unsubscribed feed at the destination (the duplicate, deleted)
                    # does not block the move: it takes the old URL instead, so
                    # restoring it still gives the duplicate it was.
                    holders = moved and self.rows("SELECT id,deleted FROM feeds WHERE url=?", (moved[-1],))
                    if moved and moved[-1] != f["url"] and all(h["deleted"] for h in holders):
                        safe_url(moved[-1])
                        if holders:
                            reader.delete_feed(moved[-1], missing_ok=True)
                        reader.change_feed_url(f["url"], moved[-1])
                        with self.db:
                            if origin(f["url"]) != origin(moved[-1]):
                                self.db.execute(
                                    "UPDATE feeds SET options=json_remove(options,'$.cookie') WHERE id=?",
                                    (feed_id,),
                                )
                            for h in holders:
                                self.db.execute(
                                    "UPDATE feeds SET url=? WHERE id=?", ("moving:" + uid(), h["id"])
                                )
                            self.db.execute("UPDATE feeds SET url=? WHERE id=?", (moved[-1], feed_id))
                            for h in holders:
                                self.db.execute("UPDATE feeds SET url=? WHERE id=?", (f["url"], h["id"]))
            dates = self.recent_dates(feed_id)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                current = self.one("SELECT options FROM feeds WHERE id=?", (feed_id,))
                interval = self.refresh_interval(feed_id, current["options"], dates)
                self.db.execute(
                    "UPDATE feeds SET checked=?,next_check=?,last_article=?,interval=?,error=NULL,failures=0 WHERE id=?",
                    (
                        now(),
                        # Jitter keeps feeds refreshed together from staying in
                        # lockstep; an interval the user chose is kept exact.
                        now(
                            minutes=interval
                            * (1 if current["options"].get("interval") else random.uniform(0.9, 1.1))
                        ),
                        dates[0].isoformat() if dates else None,
                        interval,
                        feed_id,
                    ),
                )
            return {"new": new}
        except Exception as error:
            if unreachable(error) and not self.network_up(f["url"]):
                # Offline (just woken from sleep, say): nobody failed, so try
                # again in a minute without counting it against the feed.
                with self.db:
                    self.db.execute("UPDATE feeds SET next_check=? WHERE id=?", (now(minutes=1), feed_id))
                return {"new": 0, "offline": True}
            retry = now(minutes=min(1440, 15 * 2 ** min(f["failures"], 7)))
            # A publisher asking us to slow down gets at least the wait it named.
            pushed = next(
                (
                    e
                    for e in chain(error)
                    if getattr(getattr(e, "response", None), "status_code", 0) in (429, 503)
                ),
                None,
            )
            if pushed is not None:
                retry = max(retry, retry_at(pushed, f["failures"] + 1).isoformat())
            with self.db:
                self.db.execute(
                    "UPDATE feeds SET checked=?,error=?,failures=failures+1,next_check=? WHERE id=?",
                    (now(), str(error)[:1000], retry, feed_id),
                )
            raise

    def extracts(self, options):
        """Per-feed extract option, or the global default when the feed has none."""
        value = options.get("extract")
        return self.settings()["extract_articles"] if value is None else bool(value)

    def scrape(self, feed, read=False, extract=False):
        data, url, _ = fetch(feed["url"], request_options(feed))
        soup = BeautifulSoup(data, "html.parser")
        items = soup.select(feed["options"]["scrape_selector"])
        if not items:
            raise ValueError("Site scraper matched no items; check the CSS selector.")
        count = 0
        for item in items[:2000]:
            link = item.select_one(feed["options"].get("scrape_link") or "a[href]")
            if not link and item.name == "a":
                link = item
            if link and link.get("href"):
                article_url = urljoin(url, link["href"])
                id, added = self.ingest_new(
                    feed["id"],
                    guid=article_url,
                    title=link.get_text(" ", strip=True),
                    url=article_url,
                    body=str(item),
                    published=scraped_date(item),
                    read=read,
                )
                if added:
                    count += 1
                    if extract:
                        self.enqueue("extract", {"article_id": id})
        return count

    def extract_article(self, article_id, recheck=0):
        a = self.article(article_id)
        if not a["source_url"]:
            raise ValueError("This article has no source page URL to extract.")
        f = self.one("SELECT * FROM feeds WHERE id=?", (a["feed_id"],))
        video = probe_video(a["url"], request_options(f)) if video_id(a["url"]) else None
        try:
            result = None if video else extract(a["url"], request_options(f))
        except Gated:
            # Members-only posts often redirect to an upgrade or login page: the
            # feed's teaser and the post's own link beat that page's text.
            result = dict(paywall=True)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            waiting = (
                video and (video.get("upcoming") or not video["duration"]) and video.get("status") != "ERROR"
            )
            if waiting and recheck < VIDEO_RECHECKS:
                # A premiere or a stream still live has no length yet: look again in an hour.
                self.db.execute(
                    "INSERT INTO jobs(id,kind,payload,created,updated,result) VALUES(?,?,?,?,?,?)",
                    (
                        uid(),
                        "extract",
                        json.dumps({"article_id": article_id, "recheck": recheck + 1}, sort_keys=True),
                        now(),
                        now(),
                        json.dumps({"not_before": now(hours=1)}),
                    ),
                )
            # A premiere stays out of the lists until it airs, or until a week of
            # looking says it never will.
            upcoming = int(bool(video and video.get("upcoming") and recheck < VIDEO_RECHECKS))
            if recheck:  # Only the length was missing; the rest was settled the first time.
                self.db.execute(
                    "UPDATE articles SET duration=max(duration,?),upcoming=? WHERE id=?",
                    (video["duration"] if video else 0, upcoming, article_id),
                )
                return {"id": article_id}
            # Fetching can take seconds: merge content into current user state,
            # never the snapshot from before the request.
            a = self.one("SELECT * FROM articles WHERE id=?", (article_id,))
            if video:  # The description is the article; only the kind of video is learned.
                a["url"] = video["url"]
                a["duration"] = video["duration"]
                a["upcoming"] = upcoming
                if video["short"]:
                    a["tags"] = sorted(set(a["tags"] + ["short"]))
            elif "body" in result:
                a.update(
                    body=result["body"],
                    text=plain(result["body"]),
                    url=result["url"],
                    transcript=result["transcript"] or a["transcript"],
                )
            if result and result["paywall"]:
                a["tags"] = sorted(set(a["tags"] + ["paywall"]))
            a = self.apply_rules(a)
            a["extracted"] = 1
            self._write_article(
                a,
                "extracted body text url transcript tags words read starred deleted duration upcoming".split(),
            )
        return {"id": article_id}

    def download(self, article_id, url, job_id):
        a = self.article(article_id)
        if not any(e["href"] == url and (e.get("type") or "").startswith("audio/") for e in a["enclosures"]):
            raise ValueError("Only audio enclosures belonging to this article can be downloaded.")
        # Bounded, streamed download. Atomic rename exposes only complete episodes.
        safe_url(url)

        path = self.root / "downloads" / job_id
        partial = path.with_suffix(".part")
        try:
            with http_client(timeout=60) as client:
                for _ in range(10):
                    safe_url(url)
                    with client.stream("GET", url) as response:
                        if response.is_redirect:
                            url = urljoin(url, response.headers["location"])
                            continue
                        response.raise_for_status()
                        size = 0
                        limit = int(os.getenv("FEEDELIO_MAX_EPISODE_MB", "500")) * 1024 * 1024
                        with partial.open("wb") as output:
                            for chunk in bounded(response.iter_bytes(), limit, "Episode"):
                                size += len(chunk)
                                output.write(chunk)
                        partial.replace(path)
                        return {"bytes": size}
            raise ValueError("Too many redirects.")
        finally:
            partial.unlink(missing_ok=True)

    def download_path(self, id):
        self.one("SELECT id FROM jobs WHERE id=? AND kind='download' AND status='done'", (id,))
        if not is_uid(id):
            raise ValueError("Invalid download id.")
        return self.root / "downloads" / id

    def delete_download(self, id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            path = self.download_path(id)
            path.unlink(missing_ok=True)
            self.db.execute("UPDATE jobs SET status='removed' WHERE id=?", (id,))
        return {"ok": True}

    def _archive_fetch(self, url, options, json=None, headers=None):
        """Use reader's HTTP stack, with the same bounds and credential policy."""
        with requests.Session() as session:
            configure_session(session, options)
            session.max_redirects = 10
            method = "GET" if json is None else "POST"
            with session.request(
                method, url, json=json, headers=headers, stream=True, timeout=(5, 30)
            ) as response:
                response.raise_for_status()
                data = b"".join(bounded(response.iter_content(65536), 8_000_000, "Archive response"))
                return data, response.url, response.headers

    def backfill(self, feed_id, url=None, max_pages=None, *, state=None):
        """One resumable archive step, never an unbounded network loop.

        max_pages is accepted for old queued jobs, but no longer truncates history.
        The worker, not this parser step, owns pacing and retries.
        """
        f = self.one("SELECT * FROM feeds WHERE id=? AND deleted=0", (feed_id,))
        state = archives.initial(f, url) | (state or {})
        state["pending"] = list(state.get("pending", []))
        options = request_options(f)
        read = self.settings()["new_feed_read"]
        # Skip entries already supplied by the live feed without fetching again.
        while state["pending"]:
            post = state["pending"][0]
            if not self.rows(
                "SELECT id FROM articles WHERE feed_id=? AND (guid=? OR url=?)",
                (feed_id, post["guid"], clean_url(post["url"])),
            ) and not self.rows(
                "SELECT 1 FROM tombstones WHERE feed_id=? AND guid=?", (feed_id, post["guid"])
            ):
                break
            state["pending"].pop(0)
        if state["pending"] and state["mode"] == "youtube":
            # The watch page is the source: the listing only knows an id and a title.
            post = state["pending"][0]
            video = probe_video(post["url"], options)
            id = self.ingest(
                feed_id,
                post["guid"],
                video["title"] or post["title"],
                video["url"],
                text_html(video["description"]),
                video["author"],
                video["published"],
                tags=["short"] if video["short"] else [],
                read=read,
            )
            if id:
                with self.db:
                    self.db.execute(
                        "UPDATE articles SET extracted=1,duration=? WHERE id=?", (video["duration"], id)
                    )
                state["articles"] += 1
            state["pending"].pop(0)
            if not state["pending"] and not state["next_url"]:
                state["message"] = "All exposed archive pages processed."
            return state
        if state["pending"]:
            post = state["pending"][0]
            preview = False
            try:
                document = self._archive_fetch(post["url"], options)
            except requests.HTTPError as exc:
                if exc.response.status_code not in (404, 410):
                    raise
                document = None  # A removed post must not strand the remaining archive.
            # No optional transcript subrequests: one page is this entire step.
            try:
                if document is None:
                    raise ValueError("Article is no longer available.")
                article = extract(post["url"], options, document=document, transcripts=False)
            except ValueError as exc:
                article = dict(body=text_html(post["summary"]), transcript="", paywall=isinstance(exc, Gated))
                preview = True
                state["previews"] = state.get("previews", 0) + 1
            id = self.ingest(
                feed_id,
                post["guid"],
                post["title"],
                post["url"],
                article["body"],
                published=post["published"],
                transcript=article["transcript"],
                tags=list(
                    set(
                        post["tags"]
                        + (["paywall"] if article["paywall"] else [])
                        + (["archive-preview"] if preview else [])
                    )
                ),
                read=read,
            )
            if id:
                with self.db:
                    self.db.execute("UPDATE articles SET extracted=? WHERE id=?", (int(not preview), id))
                state["articles"] += 1
            state["pending"].pop(0)
            return state
        url = state["next_url"]
        if not url:
            return state
        # A YouTube continuation is a token posted to one endpoint, so the token is the page.
        page = state.get("continuation") or url
        if page in state["visited"]:
            raise ValueError("Archive pagination repeats a page; stopped to avoid a request loop.")
        try:
            data, final, headers = self._archive_fetch(
                url,
                options,
                archives.youtube_request(state.get("continuation")),
                {"Cookie": "SOCS=CAI"} if state["mode"] == "youtube" else None,
            )
        except requests.HTTPError as exc:
            if state["pages"] == 0 or exc.response.status_code not in (404, 410):
                raise
            # Synthesised (WordPress ?paged=) and stale next links end with a 404.
            state.update(next_url=None, message="All exposed archive pages processed.")
            return state
        if state["mode"] == "youtube":
            state["pending"], state["continuation"] = archives.youtube_listing(data)
            next_url = archives.YOUTUBE_BROWSE if state["continuation"] else None
        elif state["mode"] == "substack":
            pending, next_url = archives.substack_page(data, final, state["offset"])
            if pending and all(p["guid"] in state.get("seen_posts", []) for p in pending):
                raise ValueError("Archive repeats the same posts; pagination may not be supported.")
            state["seen_posts"] = list(set(state.get("seen_posts", []) + [p["guid"] for p in pending]))
            state["pending"] = pending
            state["offset"] += len(pending)
        else:
            durations = {}
            entries, next_url = archives.feed_page(data, final, headers, durations)
            # A feed that ignores ?paged= serves the same page under every URL, which the
            # visited-URL guard cannot see. Compare GUID batches, not inserts: a valid
            # older page may hold only articles that are already stored.
            batch = hashlib.sha256("\n".join(sorted(e.id for e in entries)).encode()).hexdigest()
            if entries and batch in state.get("page_batches", []):
                state.update(next_url=None, message="Archive repeats the same page; stopped there.")
                return state
            state["page_batches"] = [*state.get("page_batches", []), batch]
            for e in entries:
                state["articles"] += self.ingest_new(feed_id, **entry_fields(e, durations), read=read)[1]
        state["visited"] = [*state["visited"], page]
        state["pages"] += 1
        state["next_url"] = next_url
        if not next_url and not state["pending"]:
            state["message"] = (
                "All exposed archive pages processed."
                if state["pages"] > 1 or state["mode"] == "youtube"
                else "This feed exposes no older-page link. Set an archive feed URL if the publisher provides one."
            )
        return state

    def control_backfill(self, id, action):
        if action not in ("pause", "resume"):
            raise ValueError("Choose pause or resume.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            job = self.one("SELECT * FROM jobs WHERE id=? AND kind='backfill'", (id,))
            if job["status"] == "done":
                raise ValueError("This archive is already complete.")
            self.db.execute(
                "UPDATE jobs SET status=?,updated=? WHERE id=?",
                ("paused" if action == "pause" else "queued", now(), id),
            )
            if action == "resume":
                self.db.execute(
                    "UPDATE jobs SET result=json_set(coalesce(result,'{}'),'$.attempts',0) WHERE id=?",
                    (id,),
                )
        return {"ok": True}

    def _run_backfill(self, job):
        state = job["result"] or {}
        try:
            state = self.backfill(**job["payload"], state=state)
            state["attempts"] = 0
            state["not_before"] = self._archive_pause(job | {"result": state}).isoformat()
            status = "queued" if state["next_url"] or state["pending"] else "done"
            error = None
        except Exception as exc:
            state["attempts"] = state.get("attempts", 0) + 1
            response = getattr(exc, "response", None)
            code = response.status_code if response is not None else None
            retry = (
                code in (429, 503)
                or (code is not None and code >= 500)
                or isinstance(exc, requests.ConnectionError)
                or isinstance(exc, requests.Timeout)
            )
            state["not_before"] = retry_at(exc, state["attempts"]).isoformat()
            status = "queued" if retry and state["attempts"] < 5 else "failed"
            error = str(exc)[:1000]
        with self.db:
            # A pause issued during the network call must survive its completion.
            self.db.execute(
                "UPDATE jobs SET status=CASE WHEN status='paused' THEN status ELSE ? END,updated=?,result=?,error=? WHERE id=?",
                (status, now(), json.dumps(state), error, job["id"]),
            )
            self._pace_host(job | {"result": state}, state["not_before"])

    def _archive_hosts(self):
        """Sites with an archive request still pending their minute, past deadlines dropped."""
        hosts = self.rows("SELECT value FROM settings WHERE key='archive_hosts'")
        hosts = json.loads(hosts[0]["value"]) if hosts else {}
        return {h: t for h, t in hosts.items() if t > now()}

    def _archive_pause(self, job):
        host = archives.host(job["result"], job.get("feed_url"))
        return datetime.now(timezone.utc) + timedelta(seconds=archives.interval(host))

    def _setting(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value)))

    def _stored(self, key, default=None):
        """A value kept in the settings table that the app's settings do not show."""
        row = self.rows("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row[0]["value"]) if row else default

    def _pace_host(self, job, until):
        hosts = self._archive_hosts()
        hosts[archives.host(job["result"], job.get("feed_url"))] = until
        self._setting("archive_hosts", hosts)

    def purge(self):
        count = 0
        with self.reader() as reader:
            for row in self.rows("SELECT id FROM feeds WHERE deleted=0"):
                count += self._purge_feed(reader, row["id"])
        with self.db:
            self.db.execute(
                "DELETE FROM undo WHERE created<?",
                (now(days=-7),),
            )
        return {"purged": count}

    def maintain(self):
        """Weekly: keep a copy of the feed list, then hand the disk back the room
        deleted rows left in the database."""
        folder = self.root / "backups"
        folder.mkdir(exist_ok=True)
        day = now()[:10]
        (folder / f"feeds-{day}.opml").write_text(self.export_opml())
        library = {t: [dict(r) for r in self.db.execute(f"SELECT * FROM {t}")] for t in LIBRARY_TABLES}
        (folder / f"library-{day}.json").write_text(
            json.dumps({"created": now(), "tables": library}, ensure_ascii=False, indent=1)
        )
        for pattern in ("feeds-*.opml", "library-*.json"):
            for old in sorted(folder.glob(pattern))[:-BACKUPS_KEPT]:
                old.unlink()
        before = self.root.joinpath("app.sqlite").stat().st_size
        if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            # A database made before incremental vacuuming is rewritten once to allow it.
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.execute("VACUUM")
        else:
            self.db.execute("PRAGMA incremental_vacuum").fetchall()
        self.db.execute("PRAGMA optimize")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"freed": before - self.root.joinpath("app.sqlite").stat().st_size}

    def _purge_feed(self, reader, feed_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.rows("SELECT * FROM feeds WHERE id=? AND deleted=0", (feed_id,))
            if not current:
                return 0
            f = current[0]
            days = f["options"].get("retention_days")
            days = self.settings()["retention_days"] if days is None else days
            if f["options"].get("archive") or not days:
                return 0
            cutoff = now(days=-int(days))
            doomed = self.rows(
                "SELECT id,guid FROM articles WHERE feed_id=? AND added<? AND starred=0 AND read=1",
                (f["id"], cutoff),
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO tombstones VALUES (?,?)", [(f["id"], a["guid"]) for a in doomed]
            )
            # An episode's file goes with its article, or retention would never free the disk.
            for a in doomed:
                for j in self.rows(
                    "SELECT id FROM jobs WHERE kind='download' AND status='done' AND json_extract(payload,'$.article_id')=?",
                    (a["id"],),
                ):
                    (self.root / "downloads" / j["id"]).unlink(missing_ok=True)
                    self.db.execute("UPDATE jobs SET status='removed' WHERE id=?", (j["id"],))
            self.db.executemany("DELETE FROM articles WHERE id=?", [(a["id"],) for a in doomed])
        # Public delete_entry only accepts manually added entries. This is
        # the same pinned internal primitive reader's retention plugins use.
        reader._storage.delete_entries(
            [
                (f["url"], a["guid"])
                for a in doomed
                if reader.get_entry((f["url"], a["guid"]), None) is not None
            ]
        )
        return len(doomed)

    def tick(self, refreshes=True, slots=None, schedule=True):
        """Schedule due work and run one job.

        The worker's main thread passes refreshes=False and leaves feeds to its
        refresh threads, which pass refreshes="only" and share one HostSlots.
        """
        if refreshes != "only" and schedule:
            self.schedule()
        # Cheap read-only pre-check so idle worker threads never take BEGIN IMMEDIATE.
        if not self.db.execute(
            """SELECT 1 FROM jobs
               WHERE status='queued' AND coalesce(json_extract(result,'$.not_before'),'')<=?
               AND CASE WHEN kind='refresh' THEN ? ELSE ? END
               LIMIT 1""",
            (now(), bool(refreshes), refreshes != "only"),
        ).fetchone():
            return False
        taken = False  # Whether this job holds a slot, released however it ends.
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                # Keeping feeds current comes first: after a large import thousands of
                # extractions are queued, and new posts must not wait behind them.
                # Archive pages are throttled to one a minute per site, so they cannot
                # starve the extraction backlog, and a hundred blogs queued together
                # still advance side by side instead of taking turns at one a minute.
                hosts = self._archive_hosts()
                job = None
                for candidate in self.rows(
                    """
                    SELECT j.*,f.url feed_url FROM jobs j
                    LEFT JOIN feeds f ON f.id=json_extract(j.payload,'$.feed_id') AND f.deleted=0
                    WHERE status='queued' AND coalesce(json_extract(result,'$.not_before'),'')<=?
                    AND (kind!='backfill' OR f.id IS NOT NULL)
                    AND CASE WHEN kind='refresh' THEN ? ELSE ? END
                    ORDER BY CASE kind WHEN 'extract' THEN 3 - 4*coalesce(json_extract(result,'$.asked'),0) WHEN 'video' THEN 3 WHEN 'download' THEN 2 WHEN 'backfill' THEN 1
                      WHEN 'refresh' THEN -coalesce(json_extract(payload,'$.manual'),0) ELSE 0 END,
                      updated,created
                """,
                    (now(), bool(refreshes), refreshes != "only"),
                ):
                    if (
                        candidate["kind"] == "backfill"
                        and archives.host(candidate["result"], candidate["feed_url"]) in hosts
                    ):
                        continue
                    site = urlsplit(candidate["feed_url"] or "").hostname
                    if candidate["kind"] == "refresh" and slots:
                        if not slots.take(site):
                            continue
                        taken = True
                    job = candidate
                    break
                if job is None:
                    return False
                self.db.execute("UPDATE jobs SET status='running',updated=? WHERE id=?", (now(), job["id"]))
                if job["kind"] == "backfill":
                    self._pace_host(job, self._archive_pause(job).isoformat())
            return self._run(job)
        finally:
            if taken:
                slots.release(urlsplit(job["feed_url"] or "").hostname)

    def schedule(self):
        """Queue the refreshes that are due, the nightly purge and archive seeding."""
        with self.db:
            self._setting("worker_heartbeat", now())
            # Every feed is checked many times a day; a finished check older than
            # the queue's one-day tally says nothing the feed row does not.
            self.db.execute(
                "DELETE FROM jobs WHERE kind='refresh' AND status IN ('done','failed') AND updated<?",
                (now(days=-1),),
            )
        # Offline, every feed would come due each minute only to fail at its
        # name lookup: wait for the network instead, looked at twice a minute.
        if Core.network_checked[1] or self.network_up(""):
            for f in self.rows(
                "SELECT id FROM feeds WHERE deleted=0 AND url LIKE 'http%' AND (next_check IS NULL OR next_check<=?)",
                (now(),),
            ):
                self.enqueue("refresh", {"feed_id": f["id"]})
        if not self.rows(
            "SELECT id FROM jobs WHERE kind='purge' AND created>?",
            (now(days=-1),),
        ):
            self.enqueue("purge")
        # Videos kept before captions could be fetched again get another try,
        # once per worker start rather than waiting for the weekly look.
        if self.root not in Core.captions_retried:
            Core.captions_retried.add(self.root)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for v in self.rows(
                    f"""SELECT DISTINCT json_extract(a.meta,'$.video_id') video_id {ARTICLES}
                    WHERE f.folder_id=? AND f.deleted=0 AND a.deleted=0 AND a.transcript=''
                    AND json_extract(a.meta,'$.checked') IS NOT NULL
                    AND json_extract(a.meta,'$.unavailable') IS NULL
                    AND coalesce(json_extract(a.meta,'$.captions'),0)<?""",
                    (YOUTUBE, CAPTIONS),
                ):
                    self._enqueue("video", {"video_id": v["video_id"]})
        if self.settings()["maintained"] < now(days=-7):
            with self.db:
                self._setting("maintained", now())
            self.enqueue("maintain")
        # Saved videos are looked at again weekly, so one YouTube takes down is
        # marked even while it stays in its playlist; a few each hour.
        if self.settings()["youtube_checked"] < now(hours=-1):
            with self.db:
                self._setting("youtube_checked", now())
                for v in self.rows(
                    f"""SELECT json_extract(a.meta,'$.video_id') video_id {ARTICLES}
                    WHERE f.folder_id=? AND f.deleted=0 AND a.deleted=0
                    AND json_extract(a.meta,'$.checked')<? AND json_extract(a.meta,'$.unavailable') IS NULL
                    GROUP BY video_id ORDER BY min(json_extract(a.meta,'$.checked')) LIMIT ?""",
                    (YOUTUBE, now(days=-7), RECHECK_PER_HOUR),
                ):
                    self._enqueue("video", {"video_id": v["video_id"]})
        # A connected Vimeo account is read every half hour.
        status = self._stored("vimeo", {})
        if self._vimeo_accounts() and status.get("queued", "") < now(minutes=-VIMEO_EVERY_MINUTES):
            with self.db:
                self._setting("vimeo", dict(status, queued=now()))
                self._enqueue("vimeo", {})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Seed existing subscriptions too, once, after a successful refresh.
            for feed in self.rows("""
                SELECT id FROM feeds f WHERE deleted=0 AND checked IS NOT NULL AND error IS NULL
                AND url LIKE 'http%' AND coalesce(json_extract(options,'$.scrape_selector'),'')=''
                AND NOT EXISTS (SELECT 1 FROM jobs j WHERE kind='backfill'
                    AND json_extract(j.payload,'$.feed_id')=f.id)
            """):
                self._enqueue("backfill", {"feed_id": feed["id"]})

    def _run(self, job):
        try:
            p = job["payload"]
            if job["kind"] == "refresh":
                result = self.refresh(p["feed_id"]) if p.get("feed_id") else self.refresh_all()
            elif job["kind"] == "extract":
                result = self.extract_article(**p)
            elif job["kind"] == "download":
                result = self.download(**p, job_id=job["id"])
            elif job["kind"] == "backfill":
                self._run_backfill(job)
                return True
            elif job["kind"] == "rules":
                result = self.reapply_rules(job_id=job["id"])
            elif job["kind"] == "video":
                result = self.preserve_video(**p)
            elif job["kind"] == "vimeo":
                result = self.vimeo_sync()
            elif job["kind"] == "maintain":
                result = self.maintain()
            else:
                result = self.purge()
            with self.db:
                self.db.execute(
                    "UPDATE jobs SET status='done',updated=?,result=? WHERE id=?",
                    (now(), json.dumps(result), job["id"]),
                )
        except Exception as error:
            # A publisher rate-limiting a burst of extractions (twenty new posts
            # from one host after an import) gets a later retry, not a lost article.
            code = getattr(getattr(error, "response", None), "status_code", None)
            attempts = (job["result"] or {}).get("attempts", 0) + 1
            retry = job["kind"] in ("extract", "video") and code in (429, 503) and attempts < 4
            with self.db:
                self.db.execute(
                    "UPDATE jobs SET status=?,updated=?,error=?,result=? WHERE id=?",
                    (
                        "queued" if retry else "failed",
                        now(),
                        str(error)[:1000],
                        json.dumps(dict(attempts=attempts, not_before=retry_at(error, attempts).isoformat()))
                        if retry
                        else None,
                        job["id"],
                    ),
                )
        return True

    def refresh_all(self):
        # Asked for now, so ahead of scheduled work; the longest-waiting first,
        # so a feed late in the alphabet is not always last.
        for f in self.rows(
            "SELECT id FROM feeds WHERE deleted=0 AND id!=? AND url LIKE 'http%'"
            " ORDER BY checked IS NOT NULL, checked, rowid",
            (READING_LIST,),
        ):
            self.enqueue("refresh", {"feed_id": f["id"], "manual": EVERY_FEED})
        return {"queued": True}

    def scan_rules(self, matchers, write, batch=200, job_id=None):
        """Walk every stored article once, storing the changes only when asked.

        With write=False nothing is written and the tally is identical, so the
        preview is this same pass without its writes -- the estimate cannot drift
        from what applying actually does.
        """
        totals = dict.fromkeys(RULE_ACTIONS, 0)
        per_rule = {rule["id"]: 0 for rule, *_ in matchers}
        per_rule_matched = {rule["id"]: 0 for rule, *_ in matchers}
        rules_by_id = {rule["id"]: rule for rule, *_ in matchers}
        scanned = changed_articles = matched_articles = timeouts = 0
        slow = set()
        # Deleted articles stay out of reach, as they already are for ingest.
        # Saved videos were kept on purpose; rules sort what feeds bring in.
        ids = [
            row["id"]
            for row in self.rows(f"SELECT a.id {ARTICLES} WHERE a.deleted=0 AND f.folder_id!=?", (YOUTUBE,))
        ]
        for start in range(0, len(ids), batch):
            chunk = ids[start : start + batch]
            sql = "SELECT * FROM articles WHERE id IN (%s) AND deleted=0" % ",".join("?" for _ in chunk)
            with ExitStack() as scope:
                if write:
                    # R4: read each article's current state inside the transaction
                    # that writes it, so a concurrent edit cannot be clobbered.
                    scope.enter_context(self.db)
                    self.db.execute("BEGIN IMMEDIATE")
                for a in self.rows(sql, chunk):
                    scanned += 1
                    fields, fired, hit, stalled = self.apply_matchers(a, matchers)
                    if stalled:
                        timeouts += 1
                        slow.update(stalled)
                    if hit:
                        matched_articles += 1
                        for rule_id in hit:
                            per_rule_matched[rule_id] += 1
                    if not fields:
                        continue
                    changed_articles += 1
                    for rule_id in fired:
                        per_rule[rule_id] += 1
                        totals[rules_by_id[rule_id]["action"]] += 1
                    if "body" in fields:
                        # A rewrite value is arbitrary text landing in stored HTML.
                        a["body"] = sanitize(a["body"], a["url"])
                        a["text"] = plain(a["body"])
                        a["words"] = len(a["text"].split()) + len(a.get("transcript", "").split())
                        fields |= {"text", "words"}
                    if write:
                        # Only the columns that moved, so the article_search trigger
                        # re-indexes a row only when its text really changed.
                        self._write_article(a, sorted(fields))
            if job_id:
                with self.db:
                    self.db.execute(
                        "UPDATE jobs SET result=?,updated=? WHERE id=?",
                        (json.dumps({"processed": scanned, "total": len(ids)}), now(), job_id),
                    )
        return {
            "processed": scanned,
            "changed": changed_articles,
            # A rule can match without changing anything, when the article is
            # already read, starred or tagged. Telling those apart is what keeps
            # "nothing would change" from reading as "your pattern is wrong".
            "matched": matched_articles,
            "actions": totals,
            "rules": [
                {
                    "id": id,
                    "name": rules_by_id[id]["name"],
                    "changed": count,
                    "matched": per_rule_matched[id],
                }
                for id, count in per_rule.items()
            ],
            "timeouts": timeouts,
            "slow": sorted(slow),
        }

    def reapply_rules(self, job_id=None):
        return self.scan_rules(self.matchers(), write=True, job_id=job_id)

    def preview_rules(self, rule=None):
        """Exactly what applying would change, changing nothing.

        Given one rule -- stored, or still a draft in the editor -- only that rule
        is scanned, so a pattern can be tried before it is saved. Either way it is
        the same pass as applying, so the count cannot drift from what applying does.
        """
        if rule is None:
            return self.scan_rules(self.matchers(), write=False)
        draft = {
            "id": rule.get("id") or "draft",
            "name": rule.get("name") or "This rule",
            "field": rule.get("field") or "title",
            "pattern": rule.get("pattern") or "",
            "action": rule.get("action") or "read",
            "value": rule.get("value") or "",
            "feed_id": rule.get("feed_id") or None,
            # Asking what a disabled rule would do is the point of asking.
            "enabled": 1,
            "is_regex": int(bool(rule.get("is_regex", True))),
            "negate": int(bool(rule.get("negate"))),
            "feed_negate": int(bool(rule.get("feed_negate"))),
            "conditions": clean_conditions(rule.get("conditions")),
        }
        whole = compile_whole(draft)
        if draft["action"] == "rewrite":
            problem = replacement_error(whole[1], draft["value"])
            if problem:
                raise ValueError(problem)
        return self.scan_rules([whole], write=False)

    def import_opml(self, xml):
        root = fromstring(xml)
        if root.tag.lower() != "opml":
            raise ValueError("Expected an OPML document.")
        count = 0

        # Validate every URL before opening the write transaction (DNS can be
        # slow, so resolve concurrently). Folder/name/depth errors below still
        # roll back the whole import. A host that no longer resolves is kept:
        # its refresh job records the failure on the feed instead of losing a
        # large export to one dead blog.
        urls = {
            value for child in root.iter() for key, value in child.attrib.items() if key.lower() == "xmlurl"
        }
        unresolved = 0
        with ThreadPoolExecutor(max_workers=16) as pool:
            for future in [pool.submit(safe_url, url) for url in urls]:
                try:
                    future.result()
                except UnresolvedHost:
                    unresolved += 1

        def walk(node, folder="inbox", depth=0):
            nonlocal count
            if depth > 50:
                raise ValueError("Folder nesting is too deep.")
            for child in node:
                attrs = {k.lower(): v for k, v in child.attrib.items()}
                name = attrs.get("text") or attrs.get("title") or "Untitled"
                target = folder
                if child.tag.lower() == "outline":
                    if attrs.get("xmlurl"):
                        self._subscribe(attrs["xmlurl"], folder, name, {})
                        count += 1
                    else:
                        parent = None if folder == "inbox" else folder
                        # Sibling names are unique: an outline reuses a same-named folder
                        # under the same parent rather than creating a twin.
                        matches = self.rows(
                            "SELECT id FROM folders WHERE name=? COLLATE NOCASE AND parent_id IS ?",
                            (name.strip(), parent),
                        )
                        if not name.strip():
                            raise ValueError("A folder needs a name.")
                        target = matches[0]["id"] if matches else uid()
                        if not matches:
                            self.db.execute(
                                "INSERT INTO folders(id,name,parent_id) VALUES (?,?,?)",
                                (target, name.strip(), parent),
                            )
                walk(child, target, depth + 1)

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            walk(root)
        return {"imported": count, "unresolved": unresolved}

    def export_starred(self):
        return {
            "format": "feedelio-starred",
            "version": 1,
            "articles": self.rows(
                f"""SELECT a.*,f.title feed_title {ARTICLES}
               WHERE a.starred=1 AND a.deleted=0 AND f.deleted=0 ORDER BY a.published DESC"""
            ),
        }

    def export_opml(self):
        root = ET.Element("opml", version="2.0")
        ET.SubElement(ET.SubElement(root, "head"), "title").text = "Feedelio subscriptions"
        body = ET.SubElement(root, "body")
        folders, feeds = self.folders(), self.feeds()

        def walk(parent, node):
            for folder in (f for f in folders if f["parent_id"] == parent):
                sub = node if folder["id"] == "inbox" else ET.SubElement(node, "outline", text=folder["name"])
                for feed in (
                    f for f in feeds if f["folder_id"] == folder["id"] and f["url"].startswith("http")
                ):
                    ET.SubElement(
                        sub,
                        "outline",
                        type="rss",
                        text=feed["title"],
                        title=feed["title"],
                        xmlUrl=feed["url"],
                        htmlUrl=feed["site_url"],
                    )
                walk(folder["id"], sub)

        walk(None, body)
        ET.indent(root)
        return ET.tostring(root, encoding="unicode", xml_declaration=True)

    def backup(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            data = {t: [dict(r) for r in self.db.execute(f"SELECT * FROM {t}")] for t in BACKUP_TABLES}
            media = {}
            for j in data["jobs"]:
                if j["kind"] == "download" and j["status"] == "done":
                    path = self.download_path(j["id"])
                    if not path.is_file():
                        raise ValueError(
                            f"Downloaded episode {j['id']} is missing; remove it before backing up."
                        )
                    media[j["id"]] = base64.b64encode(path.read_bytes()).decode("ascii")
            thumbnails = {
                path.stem: base64.b64encode(path.read_bytes()).decode("ascii")
                for path in (self.root / "thumbs").glob("*.jpg")
                if VIDEO_ID.fullmatch(path.stem)
            }
        return {
            "format": "feedelio",
            "version": 1,
            "created": now(),
            "tables": data,
            "media": media,
            "thumbnails": thumbnails,
        }

    def restore(self, backup):
        if backup.get("format") != "feedelio" or backup.get("version") != 1:
            raise ValueError("Unsupported backup format.")
        data = backup.get("tables", {})
        if set(data) != set(BACKUP_TABLES):
            raise ValueError("Backup is missing required tables.")
        # Validate tree and media before entering the restore transaction.
        folders = {f["id"]: f["parent_id"] for f in data["folders"]}
        for id in folders:
            seen = set()
            while id is not None:
                if id in seen or id not in folders:
                    raise ValueError("Invalid folder tree in backup.")
                seen.add(id)
                id = folders[id]
        media = backup.get("media", {})
        expected_media = {j["id"] for j in data["jobs"] if j["kind"] == "download" and j["status"] == "done"}
        if set(media) != expected_media or any(not is_uid(id) for id in media):
            raise ValueError("Backup has missing or invalid downloaded episodes.")
        decoded = {id: base64.b64decode(value, validate=True) for id, value in media.items()}
        thumbnails = backup.get("thumbnails", {})  # Older backups have none.
        if any(not VIDEO_ID.fullmatch(str(id)) for id in thumbnails):
            raise ValueError("Backup has invalid video thumbnails.")
        decoded_thumbnails = {id: base64.b64decode(v, validate=True) for id, v in thumbnails.items()}
        written = []
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                # The extension creates its feed the moment it is pointed here; empty, it is not a library.
                if self.rows(
                    "SELECT id FROM feeds WHERE id!='chrome' OR EXISTS (SELECT 1 FROM articles WHERE feed_id='chrome') LIMIT 1"
                ):
                    raise ValueError("Restore requires an empty library. Use a new data directory.")
                if any((self.root / "downloads" / id).exists() for id in decoded):
                    raise ValueError("Restore requires an empty downloads directory.")
                self.db.execute("PRAGMA defer_foreign_keys=ON")
                for table in BACKUP_TABLES:
                    valid = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
                    for row in data[table]:
                        if not set(row) <= valid:  # Older backups may lack newer columns.
                            raise ValueError(f"Invalid {table} row.")
                        if table == "articles" and row.get("body"):
                            # Bodies are cleaned when stored, not when read: a backup's too.
                            row = dict(row, body=sanitize(row["body"], row.get("url") or ""))
                        self.db.execute(
                            f"INSERT OR REPLACE INTO {table} ("
                            + ",".join(row)
                            + ") VALUES ("
                            + ",".join("?" for _ in row)
                            + ")",
                            list(row.values()),
                        )
                self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
                for id, content in decoded.items():
                    path = self.root / "downloads" / id
                    written.append(path)
                    path.write_bytes(content)
                for id, content in decoded_thumbnails.items():
                    path = self.thumbnail_path(id)
                    if not path.exists():
                        written.append(path)
                        path.write_bytes(content)
                if self.db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Backup contains invalid references.")
        except Exception:
            # Includes commit failures, not just file-write errors.
            for path in written:
                path.unlink(missing_ok=True)
            raise
        Core.frame_cache.pop(self.root, None)
        return {"restored": len(data["articles"])}

    def obsidian(self, id):
        a = self.article(id)
        front = "\n".join(
            [
                f"title: {json.dumps(a['title'])}",
                f"source: {json.dumps(a['url'])}",
                f"published: {json.dumps(a['published'])}",
                f"tags: {json.dumps(a['tags'])}",
            ]
        )
        return f"---\n{front}\n---\n\n# {a['title']}\n\n{markdownify(a['body'])}\n\n" + (
            f"## Transcript\n\n{a['transcript']}" if a["transcript"] else ""
        )

    def statistics(self):
        return dict(
            totals=self.one(
                "SELECT count(*) articles,coalesce(sum(read),0) read,coalesce(sum(starred),0) saved,coalesce(sum(CASE WHEN read=1 THEN words ELSE 0 END),0) words FROM articles WHERE deleted=0"
            ),
            days=self.rows(
                "SELECT substr(created,1,10) day,count(*) opens FROM events WHERE kind='open' GROUP BY day ORDER BY day DESC LIMIT 30"
            ),
            feeds=self.rows("""SELECT f.id,f.title,count(a.id) total,coalesce(sum(a.read),0) read,
              coalesce(sum(a.starred),0) saved FROM feeds f LEFT JOIN articles a ON a.feed_id=f.id AND a.deleted=0
              WHERE f.deleted=0 GROUP BY f.id ORDER BY read DESC"""),
            archive=self.archive_size(),
        )

    def archive_size(self):
        """Library size on disk, part by part: both databases (with WAL), saved
        thumbnails, downloaded episodes and the weekly feed-list backups."""

        def files(pattern, name=""):
            target = self.root / name
            if pattern == "*":
                return [Path(e.path) for e in os.scandir(target) if e.is_file()] if target.is_dir() else []
            return [p for p in target.glob(pattern) if p.is_file()]

        def count(found, word):
            return f"{len(found)} {word}{'' if len(found) == 1 else 's'}"

        def part(label, note, found):
            return dict(label=label, note=note, bytes=sum(p.stat().st_size for p in found))

        thumbs, downloads, backups = files("*", "thumbs"), files("*", "downloads"), files("*", "backups")
        parts = [
            part("Main database", "Articles, search index, settings", files("app.sqlite*")),
            part(
                "Feed parser's database",
                "Recent entries, to tell new posts from seen ones",
                files("reader.sqlite*"),
            ),
            part("YouTube thumbnails", count(thumbs, "image"), thumbs),
            part("Downloaded episodes", count(downloads, "file"), downloads),
            part("Feed-list backups", count(backups, "file") + ", written weekly", backups),
        ]
        return dict(bytes=sum(p["bytes"] for p in parts), downloads=len(downloads), parts=parts)

    def youtube_sync(self, playlists):
        """The extension sends every playlist of the signed-in YouTube account.

        Saved videos are kept for good: one that leaves its playlist, or that
        YouTube takes down, keeps everything stored about it and is only marked.
        """
        stamp = now()
        synced = new = 0
        for p in playlists:
            if not PLAYLIST_ID.fullmatch(str(p.get("id") or "")):
                continue
            videos = [
                dict(
                    v,
                    guid="yt:video:" + v["id"],
                    url="https://www.youtube.com/watch?v=" + v["id"],
                    author=str(v.get("channel") or ""),
                    meta={"video_id": v["id"]},
                )
                for v in p.get("videos") or []
                if VIDEO_ID.fullmatch(str(v.get("id") or ""))
            ]

            def preserve(meta, v):  # Runs inside the video's write transaction.
                if "checked" not in meta and not v.get("unavailable"):
                    self._enqueue("video", {"video_id": v["id"]})

            added = self._keep_playlist(
                PLAYLIST + p["id"], "youtube:playlist:" + p["id"], p, videos, stamp, preserve
            )
            if added is not None:
                synced += 1
                new += added
        return {"playlists": synced, "new": new}

    def _keep_playlist(self, feed_id, source, playlist, videos, stamp, kept=None):
        """Keep one synced playlist as a feed in the playlists folder, a video an article.

        Returns how many videos were new, or None for a playlist removed here.
        kept(meta, video) may add to a video's meta, inside the transaction that writes it.
        """
        title = str(playlist.get("title") or "").strip() or playlist["id"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("INSERT OR IGNORE INTO folders(id,name) VALUES (?,?)", (YOUTUBE, "Playlists"))
            self.db.execute(
                "INSERT OR IGNORE INTO feeds(id,url,title,folder_id,created) VALUES(?,?,?,?,?)",
                (feed_id, source, title, YOUTUBE, stamp),
            )
            if self.one("SELECT deleted FROM feeds WHERE id=?", (feed_id,))["deleted"]:
                return None  # Removed here, so a later sync leaves it out.
            self.db.execute("UPDATE feeds SET title=?,checked=? WHERE id=?", (title, stamp, feed_id))
        new = 0
        listed = set()
        for position, v in enumerate(videos):
            guid = v["guid"]
            listed.add(guid)
            stored = self.rows("SELECT id,meta FROM articles WHERE feed_id=? AND guid=?", (feed_id, guid))
            if not stored:
                if v.get("unavailable"):
                    continue  # Gone before it was ever seen: there is nothing to keep.
                id, added = self.ingest_new(
                    feed_id,
                    guid,
                    str(v.get("title") or ""),
                    v["url"],
                    body=str(v.get("body") or ""),
                    author=v["author"],
                    published=v.get("published"),
                    duration=v.get("duration") or 0,
                )
                if not id:
                    continue  # Deleted here for good.
                new += added
            # Read and written in one transaction, so a delete in between is kept.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                stored = self.rows(
                    "SELECT id,url,meta FROM articles WHERE feed_id=? AND guid=? AND deleted=0",
                    (feed_id, guid),
                )
                if not stored:
                    continue
                a = stored[0]
                # A video's address can change (Vimeo adds a hash when it goes
                # unlisted); the stored one must still play.
                url = clean_url(v["url"])
                if url != a["url"] and not v.get("unavailable"):
                    self.db.execute("UPDATE articles SET url=? WHERE id=?", (url, a["id"]))
                meta = dict(a["meta"], **v["meta"], position=position)
                meta.setdefault("saved", stamp)
                if kept:
                    kept(meta, v)
                meta.pop("left_playlist", None)
                if v.get("unavailable"):
                    meta.setdefault("unavailable", stamp)
                else:
                    meta.pop("unavailable", None)
                if meta != a["meta"]:
                    self.db.execute("UPDATE articles SET meta=? WHERE id=?", (json.dumps(meta), a["id"]))
        # The whole playlist was sent, so a video missing from it has left it.
        # (One that could be read only in part says nothing about that.)
        if not playlist.get("partial"):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for a in self.rows(
                    "SELECT id,guid,meta FROM articles WHERE feed_id=? AND deleted=0", (feed_id,)
                ):
                    if a["guid"] not in listed and "left_playlist" not in a["meta"]:
                        meta = dict(a["meta"], left_playlist=stamp)
                        self.db.execute("UPDATE articles SET meta=? WHERE id=?", (json.dumps(meta), a["id"]))
        return new

    # Vimeo accounts are kept as a list in settings (vimeo_accounts), tokens
    # included, and never sent to the app. The first account ever connected
    # (vimeo_primary) owns the plain vm-watchlater feed; each other account's
    # Watch Later is vm-<user id>-watchlater. Showcase ids are Vimeo-wide.

    def _vimeo_accounts(self):
        """The connected accounts. A token stored the first version's way (vimeo_token,
        also in older backups) joins the list once, under the write lock."""
        if self._stored("vimeo_token") is not None:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                token, old = self._stored("vimeo_token"), self._stored("vimeo", {})
                accounts = self._stored("vimeo_accounts", [])
                if token and all(a["token"] != token for a in accounts):
                    name, synced = old.get("account") or "", old.get("synced") or ""
                    accounts.append({"id": "", "name": name, "token": token, "synced": synced})
                    if self._stored("vimeo_primary") is None:
                        self._setting("vimeo_primary", "")  # Its id is learnt at its next read.
                self._setting("vimeo_accounts", accounts)
                self.db.execute("DELETE FROM settings WHERE key='vimeo_token'")
        return self._stored("vimeo_accounts", [])

    def _vimeo_update(self, token, **fields):
        """Change one account, found by its token, without losing one connected meanwhile."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            accounts = self._stored("vimeo_accounts", [])
            for a in accounts:
                if a["token"] == token:
                    if "id" in fields and not a["id"] and self._stored("vimeo_primary") == "":
                        self._setting("vimeo_primary", fields["id"])
                    a.update(fields)
            self._setting("vimeo_accounts", accounts)

    def vimeo_status(self):
        accounts = self._vimeo_accounts()
        return {
            "connected": bool(accounts),
            "accounts": [{k: a.get(k) or "" for k in ("id", "name", "synced", "error")} for a in accounts],
        }

    def vimeo_connect(self, token):
        """Connect a Vimeo account by its personal access token, checked before it is kept.

        Connecting an account that is already connected replaces its token.
        """
        token = str(token or "").strip()
        if not token:
            raise ValueError("Paste a Vimeo personal access token.")
        id, name = vimeo.account(lambda path: vimeo.request(token, path))
        for account in self._vimeo_accounts():
            if not account["id"]:  # Learn which account a moved-over token is, so it is not added twice.
                try:
                    known = vimeo.account(lambda path, t=account["token"]: vimeo.request(t, path))
                except (httpx.HTTPError, ValueError) as error:
                    raise ValueError(
                        f"Vimeo did not accept the token of {account['name'] or 'your first Vimeo account'} ({error}),"
                        " so it cannot tell whether this is the same account. Disconnect it first; the account"
                        " connected next then keeps its Watch Later."
                    ) from None
                self._vimeo_update(account["token"], id=known[0], name=known[1])
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            accounts = [
                a for a in self._stored("vimeo_accounts", []) if a["id"] != id and a["token"] != token
            ]
            accounts.append({"id": id, "name": name, "token": token, "synced": "", "error": ""})
            self._setting("vimeo_accounts", accounts)
            if self._stored("vimeo_primary") is None:
                self._setting("vimeo_primary", id)
            self._setting("vimeo", {"queued": now()})
            self._enqueue("vimeo", {})
        return self.vimeo_status()

    def vimeo_disconnect(self, id=""):
        """Forget one account's token. Its playlists and their videos stay until removed."""
        self._vimeo_accounts()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            accounts = self._stored("vimeo_accounts", [])
            self._setting("vimeo_accounts", [a for a in accounts if a["id"] != str(id or "")])
            if not id and self._stored("vimeo_primary") == "":
                # The first version's account, never identified: whichever account is
                # connected next takes over its Watch Later (usually its new token).
                self.db.execute("DELETE FROM settings WHERE key='vimeo_primary'")
        return self.vimeo_status()

    def vimeo_refresh(self):
        if not self._vimeo_accounts():
            raise ValueError("Connect a Vimeo account first.")
        with self.db:
            return self._enqueue("vimeo", {})

    def vimeo_sync(self):
        """Read every connected account's Watch Later and showcases, as youtube_sync keeps YouTube's.

        One account failing does not stop the others; the job fails afterwards
        so it can be retried, and each account shows its own error.
        """
        accounts = self._vimeo_accounts()
        stamp = now()
        synced = new = 0
        failed = []
        for account in accounts:
            token = account["token"]

            def get(path, token=token):
                return vimeo.request(token, path)

            try:
                if not account["id"]:  # Moved over from the first version.
                    account["id"], account["name"] = vimeo.account(get)
                    self._vimeo_update(token, id=account["id"], name=account["name"])
                playlists = vimeo.collect(get)
            except Exception as error:
                self._vimeo_update(token, error=str(error))
                failed.append(f"{account['name'] or 'Vimeo'}: {error}")
                continue
            prefix = "" if account["id"] == self._stored("vimeo_primary") else account["id"] + "-"
            for p in playlists:
                own = p["id"] == "watchlater"
                if own and len(accounts) > 1:
                    p = dict(p, title=f"{p['title']} · {account['name']}")
                videos = [
                    dict(
                        v,
                        guid=VIMEO_GUID + v["id"],
                        meta={
                            "vimeo_id": v["id"],
                            "picture": v["picture"],
                            "password_protected": v["password"],
                        },
                    )
                    for v in p["videos"]
                ]
                feed = VIMEO + (prefix if own else "") + p["id"]
                added = self._keep_playlist(feed, "vimeo:" + feed.removeprefix(VIMEO), p, videos, stamp)
                if added is not None:
                    synced += 1
                    new += added
            partial = [p for p in playlists if p.get("error")]
            error = f"Could not read all of {partial[0]['title']}: {partial[0]['error']}" if partial else ""
            self._vimeo_update(token, synced=stamp, error=error)
            if error:
                failed.append(f"{account['name']}: {error}")
        if failed:
            raise ValueError("; ".join(failed))
        return {"playlists": synced, "new": new}

    def video_password(self, article_id, password):
        """Keep the password a Vimeo video asks for, for every playlist it is in."""
        guid = self.one("SELECT guid FROM articles WHERE id=?", (article_id,))["guid"]
        if not guid.startswith(VIMEO_GUID):
            raise ValueError("Only Vimeo videos take a password.")
        password = str(password or "").strip()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            passwords = self._stored("video_passwords", {})
            if password:
                passwords[guid.removeprefix(VIMEO_GUID)] = password
            else:
                passwords.pop(guid.removeprefix(VIMEO_GUID), None)
            self._setting("video_passwords", passwords)
        return {"ok": True}

    def thumbnail_path(self, video_id):
        if not VIDEO_ID.fullmatch(video_id or ""):
            raise ValueError("Not a YouTube video.")
        return self.root / "thumbs" / f"{video_id}.jpg"

    def preserve_video(self, video_id):
        """Keep what YouTube says about a saved video, for when it is gone.

        Run once when a video is saved and weekly after. What is stored is only
        ever filled in, never emptied: once YouTube stops serving the video,
        the copy here is all there is, and it is only marked unavailable.
        """
        guid = "yt:video:" + video_id
        options = {}
        video = probe_video("https://www.youtube.com/watch?v=" + video_id, options)
        if not video["title"] and video["status"] not in GONE:
            # A consent or bot-check page says nothing about the video; try later.
            raise ValueError("YouTube did not describe this video; it will be tried again.")
        stored = self.rows(
            f"SELECT a.transcript {ARTICLES} WHERE a.guid=? AND f.folder_id=? AND a.transcript!='' LIMIT 1",
            (guid, YOUTUBE),
        )
        transcript = stored[0]["transcript"] if stored else ""
        if video["title"] and not transcript:
            try:
                transcript = video_captions(video_id, video["api_key"], options)
            except (httpx.HTTPError, ValueError):
                pass
            if not transcript and video["captions"]:
                try:  # The page's own link, for when the app's is refused.
                    raw, _, _ = fetch(video["captions"], options)
                    transcript = caption_text(raw.decode("utf-8", errors="replace"))
                except (httpx.HTTPError, ValueError):
                    pass
        thumbnail = self.thumbnail_path(video_id)
        if video["title"] and not thumbnail.exists():
            for url in filter(None, (video["thumbnail"], f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")):
                try:
                    data, _, headers = fetch(url, options, max_bytes=THUMBNAIL_BYTES)
                except (httpx.HTTPError, ValueError):
                    continue
                if headers.get("content-type", "").startswith("image/"):
                    partial = thumbnail.with_suffix(".part")
                    partial.write_bytes(data)
                    partial.replace(thumbnail)
                    break
        stamp = now()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for a in self.rows(f"SELECT a.* {ARTICLES} WHERE a.guid=? AND f.folder_id=?", (guid, YOUTUBE)):
                meta = dict(a["meta"], checked=stamp, captions=CAPTIONS)
                if not video["title"]:  # Removed, private or blocked: keep the copy.
                    meta.setdefault("unavailable", stamp)
                else:
                    meta.pop("unavailable", None)
                    for key in ("keywords", "category", "chapters", "channel_url"):
                        if video[key]:
                            meta[key] = video[key]
                    if thumbnail.exists():
                        meta["thumbnail"] = True
                    a.update(
                        title=video["title"],
                        author=video["author"] or a["author"],
                        published=not_future(video["published"]) or a["published"],
                        duration=video["duration"] or a["duration"],
                        transcript=transcript or a["transcript"],
                        extracted=1,
                    )
                    if video["description"]:
                        a["body"] = sanitize(text_html(video["description"]), a["url"])
                    a["text"] = plain(a["body"])
                    a["words"] = len(a["text"].split()) + len(a["transcript"].split())
                    if video["short"]:
                        a["tags"] = sorted(set(a["tags"] + ["short"]))
                a["meta"] = meta
                self._write_article(
                    a,
                    "title author published duration transcript body text words tags extracted meta".split(),
                )
        return {"video_id": video_id, "available": bool(video["title"])}

    def chrome_sync(self, entries):
        feed_id = READING_LIST
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO feeds(id,url,title,folder_id,created) VALUES('chrome','chrome:reading-list','Chrome Reading List','inbox',?)",
                (now(),),
            )
        result, remove = [], []
        for e in entries:
            url = e["url"]
            if urlsplit(url).scheme not in ("http", "https"):
                continue
            # Deleted here while Chrome still has it: Chrome removes it too.
            # (A page removed in Chrome loses its sync state, so adding it back
            # there brings it back here.)
            if self.rows(
                "SELECT 1 FROM articles a JOIN chrome_state c ON c.url=a.guid"
                " WHERE a.feed_id=? AND a.guid=? AND a.deleted=1",
                (feed_id, url),
            ):
                remove.append(url)
                continue
            # Preserve exact Chrome URLs for synchronization; cleaning only affects the article URL.
            # A page is dated when it was added to the list, so the view reads
            # newest first like any stream (and an import is not one moment).
            added = e.get("creationTime")
            published = datetime.fromtimestamp(added / 1000, timezone.utc).isoformat() if added else None
            id = self.ingest(feed_id, url, e.get("title") or url, url, published=published)
            if not id:
                continue
            # State sync needs a few columns, not the rendered article; the list
            # is resent every minute.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.rows(
                    "SELECT 1 FROM articles a JOIN chrome_state c ON c.url=a.guid"
                    " WHERE a.id=? AND a.deleted=1",
                    (id,),
                ):
                    remove.append(url)
                    continue
                # Added back to Chrome after it was removed there.
                self.db.execute("UPDATE articles SET deleted=0 WHERE id=?", (id,))
                a = self.one(
                    "SELECT read,read_at,state_changed,body='' empty FROM articles WHERE id=?", (id,)
                )
                previous = self.rows("SELECT chrome_updated FROM chrome_state WHERE url=?", (url,))
                changed = not previous or e["lastUpdateTime"] > previous[0]["chrome_updated"]
                local_time = (
                    datetime.fromisoformat(a["state_changed"]).timestamp() * 1000 if a["state_changed"] else 0
                )
                if changed and e["lastUpdateTime"] > local_time:
                    stamp = datetime.fromtimestamp(e["lastUpdateTime"] / 1000, timezone.utc).isoformat()
                    self.db.execute(
                        "UPDATE articles SET read=?,read_at=?,state_changed=? WHERE id=?",
                        (int(e["hasBeenRead"]), stamp if e["hasBeenRead"] else a["read_at"], stamp, id),
                    )
                    a["read"] = e["hasBeenRead"]
                self.db.execute(
                    "INSERT OR REPLACE INTO chrome_state VALUES (?,?)", (url, e["lastUpdateTime"])
                )
                if a["empty"] and not self.rows(
                    "SELECT id FROM jobs WHERE kind='extract' AND json_extract(payload,'$.article_id')=?",
                    (id,),
                ):
                    self._enqueue("extract", {"article_id": id})
            result.append({"url": url, "hasBeenRead": bool(a["read"])})
        # The extension sends the whole list, so what is gone was removed in Chrome.
        kept = [e["url"] for e in entries]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            gone = self.rows(
                "SELECT id,guid FROM articles WHERE feed_id=? AND guid NOT IN (SELECT value FROM json_each(?))",
                (feed_id, json.dumps(kept)),
            )
            for a in gone:
                self.db.execute("UPDATE articles SET deleted=1 WHERE id=?", (a["id"],))
                self.db.execute("DELETE FROM chrome_state WHERE url=?", (a["guid"],))
        return {"entries": result, "remove": remove}

    def execute(self, action, payload):
        actions = {
            "subscribe",
            "discover",
            "save_folder",
            "delete_folder",
            "edit_feed",
            "bulk_feeds",
            "change_articles",
            "mark_all",
            "undo",
            "save_settings",
            "save_rule",
            "delete_rule",
            "enqueue",
            "control_backfill",
            "import_opml",
            "restore",
            "chrome_sync",
            "youtube_sync",
            "vimeo_connect",
            "vimeo_disconnect",
            "vimeo_refresh",
            "video_password",
            "delete_download",
        }
        if action not in actions:
            raise ValueError("Unknown action.")
        return getattr(self, action)(**payload)
