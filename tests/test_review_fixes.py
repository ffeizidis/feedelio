"""Deterministic regressions for the independent whole-codebase review."""

import base64
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from conftest import assert_write_locked, local_client
from fastapi.testclient import TestClient

from feedelio.api import app
from feedelio.core import Core
from feedelio.core.content import extract, fetch


def item(core, site, **kwargs):
    feed = core.subscribe(site[0] + "/rss")["id"]
    return feed, core.ingest(feed, "one", "Original article", site[0] + "/article", **kwargs)


def test_extraction_preserves_edits_made_during_fetch(core, site, monkeypatch):
    _, article = item(core, site)

    def delayed_extract(*args):
        with Core(core.root) as ui:
            ui.change_articles([article], read=True, starred=True, deleted=True, tags=["mine"])
        return dict(body="<p>Full text</p>", url=site[0] + "/canonical", transcript="", paywall=True)

    monkeypatch.setattr("feedelio.core.extract", delayed_extract)
    core.extract_article(article)
    saved = core.article(article)
    assert saved["read"] and saved["starred"] and saved["deleted"]
    assert saved["tags"] == ["mine", "paywall"]
    assert "Full text" in saved["body"]


def test_refresh_preserves_rename_and_interval_edits(core, site, monkeypatch):
    feed, _ = item(core, site)
    original = core.reader

    @contextmanager
    def reader(*args, **kwargs):
        with original(*args, **kwargs) as reader:
            update = reader.update_feed

            def delayed_update(*args, **kwargs):
                result = update(*args, **kwargs)
                with Core(core.root) as ui:
                    ui.edit_feed(feed, title="User title", options={"interval": 17})
                return result

            reader.update_feed = delayed_update
            yield reader

    monkeypatch.setattr(core, "reader", reader)
    core.refresh(feed)
    saved = core.feeds()[0]
    assert saved["title"] == "User title" and saved["interval"] == 17
    remaining = (datetime.fromisoformat(saved["next_check"]) - datetime.now(timezone.utc)).total_seconds()
    assert 16 * 60 < remaining <= 17 * 60


@pytest.mark.parametrize("operation", ["ingest", "reapply", "purge"])
def test_state_sensitive_selection_holds_write_lock(core, site, monkeypatch, operation):
    feed, article = item(core, site)
    core.change_articles([article], read=True)
    core.save_settings({"retention_days": 90})  # Retention is off by default.
    with core.db:
        core.db.execute(
            "UPDATE articles SET added=?", ((datetime.now(timezone.utc) - timedelta(days=100)).isoformat(),)
        )
    rows = core.rows
    checked = []

    def check(sql, params=()):
        if "SELECT * FROM articles" in sql or "SELECT id,guid FROM articles" in sql:
            assert_write_locked(core, "UPDATE articles SET starred=1 WHERE id=?", (article,))
            checked.append(True)
        return rows(sql, params)

    monkeypatch.setattr(core, "rows", check)
    if operation == "ingest":
        core.ingest(feed, "one", "Publisher correction", site[0] + "/article")
    elif operation == "reapply":
        core.reapply_rules()
    else:
        core.purge()
    assert checked


def test_opposing_folder_moves_remain_a_tree(core):
    a, b = [core.save_folder(name)["id"] for name in ("A", "B")]
    barrier = threading.Barrier(2)

    def move(id, parent):
        with Core(core.root) as connection:
            barrier.wait(timeout=5)
            try:
                connection.save_folder(id, parent, id)
                return True
            except ValueError:
                return False

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(move, a, b), pool.submit(move, b, a)]
        assert sorted(f.result(timeout=10) for f in futures) == [False, True]
    assert len(core.descendants(a)) <= 2 and len(core.descendants(b)) <= 2


@pytest.mark.parametrize(
    "scope", [{"q": "target"}, {"tag": "target"}, {"view": "starred"}, {"view": "history"}]
)
def test_mark_stream_respects_filters_and_undo(core, site, scope):
    feed, unrelated = item(core, site)
    target = core.ingest(feed, "target", "Target", site[0] + "/target", tags=["target"])
    core.change_articles([target], read=True, opened=True, starred=True)
    core.change_articles([target], read=False)
    result = core.mark_all(**scope)
    assert result["count"] == 1
    assert core.article(target)["read"] and not core.article(unrelated)["read"]
    core.undo(result["undo"])
    assert not core.article(target)["read"] and not core.article(unrelated)["read"]


def test_toggling_rule_preserves_dependent_order(core, site):
    feed, _ = item(core, site)
    first = core.save_rule("Tag", "title", "match", "tag", "flag")["id"]
    second = core.save_rule("Read tagged", "tags", "flag", "read")["id"]
    for enabled in (False, True):
        core.save_rule("Tag", "title", "match", "tag", "flag", enabled=enabled, id=first)
    assert [r["id"] for r in core.rules()] == [first, second]
    article = core.ingest(feed, "matched", "match", site[0] + "/match")
    assert core.article(article)["read"]


def test_enclosures_update_without_body_change_and_keep_canonical(core, site):
    feed, article = item(core, site, enclosures=[{"href": site[0] + "/old.mp3", "type": "audio/mpeg"}])
    enclosures = [{"href": site[0] + "/new.mp3", "type": "audio/mpeg"}]
    core.ingest(feed, "one", "Original article", site[0] + "/changed", enclosures=enclosures)
    assert core.article(article)["enclosures"] == enclosures
    assert core.article(article)["url"] == site[0] + "/changed"
    with core.db:
        core.db.execute("UPDATE articles SET extracted=1,url=? WHERE id=?", (site[0] + "/canonical", article))
    core.ingest(feed, "one", "Original article", site[0] + "/changed-again", enclosures=[])
    assert core.article(article)["url"] == site[0] + "/canonical"
    assert core.article(article)["enclosures"] == []


def test_forged_local_host_cannot_authorize_remote_peer(core, monkeypatch):
    monkeypatch.delenv("FEEDELIO_TOKEN", raising=False)
    with TestClient(app, base_url="http://localhost", client=("198.51.100.10", 40000)) as remote:
        assert remote.get("/api/overview").status_code == 403
        assert remote.post("/api/actions/mark_all", json={"payload": {}}).status_code == 403
        assert remote.get("/api/overview", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    with local_client() as local:
        assert local.get("/api/overview").status_code == 200


def test_fetch_cookies_stay_at_subscription_origin(core, site):
    base, routes, requests = site
    other = base.replace("127.0.0.1", "localhost")
    fetch(base + "/article", {"cookie": "secret=one", "cookie_origin": base})
    assert requests[-1][1]["Cookie"] == "secret=one"
    fetch(other + "/article", {"cookie": "secret=one", "cookie_origin": base})
    assert "Cookie" not in requests[-1][1]
    fetch(base + "/article", {"cookie": "secret=one", "cookie_origin": base.replace("http:", "https:")})
    assert "Cookie" not in requests[-1][1]


def test_feed_transcript_and_migration_do_not_leak_cookies(core, site):
    base, routes, requests = site
    other = base.replace("127.0.0.1", "localhost")
    routes["/transcript"] = (200, {}, "Provided transcript")
    routes["/with-track"] = (
        200,
        {"Content-Type": "application/rss+xml"},
        f'''<rss version="2.0"><channel><title>Feed</title><description>Test</description><item><guid>track</guid><title>Track</title><enclosure url="{other}/transcript" type="text/plain"/></item></channel></rss>''',
    )
    feed = core.subscribe(base + "/with-track", options={"cookie": "secret=one"})["id"]
    core.refresh(feed)
    assert "Cookie" not in next(headers for path, headers in requests if path == "/transcript")
    routes["/moved"] = (301, {"Location": other + "/rss"}, "")
    moved = core.subscribe(base + "/moved", options={"cookie": "secret=two"})["id"]
    core.refresh(moved)
    core.refresh(moved)
    assert "Cookie" not in [headers for path, headers in requests if path == "/rss"][-1]
    assert not next(f for f in core.feeds() if f["id"] == moved)["options"].get("cookie")


def test_canonical_does_not_change_resource_base_and_bad_track_is_optional(core, site):
    base, routes, requests = site
    routes["/amp/story"] = (
        200,
        {},
        '<link rel="canonical" href="/story"><article><p>Usable body</p><img src="photo.jpg"><a href="related">Related</a></article><track kind="captions" src="captions.vtt">',
    )
    routes["/amp/captions.vtt"] = (200, {}, "Provided captions")
    result = extract(base + "/amp/story", {"selector": "article"})
    assert result["url"] == base + "/story"
    assert base + "/amp/photo.jpg" in result["body"]
    assert base + "/amp/related" in result["body"]
    assert result["transcript"] == "Provided captions"
    routes["/amp/captions.vtt"] = (404, {}, "Missing")
    result = extract(base + "/amp/story", {"selector": "article"})
    assert "Usable body" in result["body"] and result["transcript"] == ""


def test_plain_text_backfill_preserves_literal_html(core, site):
    base, routes, _ = site
    routes["/archive"] = (
        200,
        {"Content-Type": "application/feed+json"},
        json.dumps(
            {
                "version": "https://jsonfeed.org/version/1.1",
                "title": "Archive",
                "items": [{"id": "archive", "content_text": "Use <widget> here & enjoy."}],
            }
        ),
    )
    feed = core.subscribe(base + "/rss")["id"]
    core.backfill(feed, base + "/archive")
    article = core.article(core.articles()["items"][0]["id"])
    assert article["text"] == "Use <widget> here & enjoy."


def test_restore_checks_empty_library_under_write_lock(core, site, monkeypatch):
    with Core(core.root / "source") as source:
        source.subscribe(site[0] + "/rss")
        backup = source.backup()
    rows = core.rows
    checked = []

    def check(sql, params=()):
        if sql.startswith("SELECT id FROM feeds WHERE id!='chrome'"):
            assert_write_locked(core, "INSERT INTO settings VALUES('concurrent','1')")
            checked.append(True)
        return rows(sql, params)

    monkeypatch.setattr(core, "rows", check)
    core.chrome_sync([])  # The extension's empty feed does not count as a library.
    core.restore(backup)
    assert checked


def test_restore_commit_failure_cleans_new_media(core, site):
    with Core(core.root / "source") as source:
        source.subscribe(site[0] + "/rss")
        job = source.enqueue("download", {"article_id": "test", "url": site[0] + "/audio"})["id"]
        with source.db:
            source.db.execute("UPDATE jobs SET status='done' WHERE id=?", (job,))
        (source.root / "downloads" / job).write_bytes(b"audio")
        backup = source.backup()
    connection = core.db

    class FailCommit:
        def __getattr__(self, name):
            return getattr(connection, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            connection.rollback()
            raise sqlite3.OperationalError("simulated commit failure")

    core.db = FailCommit()
    try:
        with pytest.raises(sqlite3.OperationalError, match="simulated"):
            core.restore(backup)
    finally:
        core.db = connection
    assert core.feeds() == [] and list((core.root / "downloads").iterdir()) == []
    assert backup["media"][job] == base64.b64encode(b"audio").decode()


@pytest.mark.parametrize("operation", ["backup", "delete"])
def test_media_export_and_deletion_hold_same_write_lock(core, site, monkeypatch, operation):
    _, article = item(core, site)
    job = core.enqueue("download", {"article_id": article, "url": site[0] + "/audio"})["id"]
    with core.db:
        core.db.execute("UPDATE jobs SET status='done' WHERE id=?", (job,))
    path = core.root / "downloads" / job
    path.write_bytes(b"audio")
    original = core.download_path
    checked = []

    def check(id):
        assert_write_locked(core, "UPDATE jobs SET status='removed' WHERE id=?", (id,))
        checked.append(True)
        return original(id)

    monkeypatch.setattr(core, "download_path", check)
    if operation == "backup":
        assert core.backup()["media"][job] == base64.b64encode(b"audio").decode()
    else:
        core.delete_download(job)
        assert not path.exists()
    assert checked


@pytest.mark.parametrize("operation", ["extract", "backfill"])
def test_secondary_requests_do_not_receive_feed_cookie(core, site, operation):
    base, _, requests = site
    other = base.replace("127.0.0.1", "localhost")
    feed = core.subscribe(base + "/rss", options={"cookie": "private=secret", "selector": "article"})["id"]
    if operation == "extract":
        article = core.ingest(feed, "external", "External article", other + "/article")
        core.extract_article(article)
    else:
        core.backfill(feed, other + "/json")
    assert requests
    assert all("Cookie" not in headers for _, headers in requests)


@pytest.mark.parametrize("metadata", ['"captionTracks":not-json', '"captionTracks":[null]'])
def test_malformed_caption_metadata_does_not_discard_body(monkeypatch, metadata):
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    html = "<article><p>Usable body</p></article><script>" + metadata + "</script>"
    monkeypatch.setattr("feedelio.core.content.fetch", lambda *a: (html.encode(), url, {}))
    result = extract(url, {"selector": "article"})
    assert "Usable body" in result["body"] and result["transcript"] == ""


def test_multiline_and_bad_escape_rewrite_rules_rejected(core):
    import pytest

    # F2: Multi-line rewrite referencing a group missing on line 2 must be rejected.
    with pytest.raises(ValueError, match="group 1"):
        core.save_rule("Multi", "body", "(foo)\nbar", "rewrite", r"\1")
    assert core.validate_rule("(foo)\nbar", True, "rewrite", r"\1", "body")["value_error"]
    with pytest.raises(ValueError, match="group 1"):
        core.preview_rules(
            {"field": "body", "pattern": "(foo)\nbar", "action": "rewrite", "value": r"\1", "is_regex": True}
        )
    # Trailing backslash / invalid escape must also be rejected.
    with pytest.raises(ValueError, match="Invalid replacement"):
        core.save_rule("BadEscape", "body", "baz", "rewrite", "\\")
    assert core.validate_rule("baz", True, "rewrite", "\\", "body")["value_error"]


def test_substack_only_founding_paywall_tag():
    import json

    from feedelio.core.backfill import substack_page

    pending, _ = substack_page(
        json.dumps([{"id": 1, "canonical_url": "https://a.substack.com/p/x", "audience": "only_founding"}]),
        "https://a.substack.com/feed",
        0,
    )
    assert pending[0]["tags"] == ["paywall"]


def test_save_settings_rejects_bool_for_numeric_fields(core):
    import pytest

    with pytest.raises(ValueError, match="retention_days"):
        core.save_settings({"retention_days": True})


def test_locked_storage_holds_lock_across_generator_iteration(core):
    import threading

    from reader._storage._sql_utils import Query

    from feedelio.core import READER_LOCK

    observed = []

    def probe_lock():
        other = threading.Thread(target=lambda: observed.append(READER_LOCK.acquire(blocking=False)))
        other.start()
        other.join()
        return Query().SELECT("1"), {}

    with core.reader() as reader:
        gen = reader._storage.paginated_query(probe_lock, limit=1, row_factory=lambda row: row[0])
        assert list(gen) == [1]
    assert observed == [False]
    assert READER_LOCK.acquire(blocking=False)
    READER_LOCK.release()


def test_host_slots_released_if_tick_fails_before_run(core, monkeypatch):
    import pytest

    from feedelio.core import HostSlots

    feed_id = core.subscribe("https://example.com/feed.xml")["id"]
    slots = HostSlots(limit=1)
    orig_run = core._run

    def boom(job):
        raise RuntimeError("boom")

    monkeypatch.setattr(core, "_run", boom)
    with pytest.raises(RuntimeError, match="boom"):
        core.tick(refreshes="only", slots=slots)
    assert slots.busy.get("example.com", 0) == 0
    monkeypatch.setattr(core, "_run", orig_run)
    assert feed_id


def test_a_post_that_redirects_to_a_paywall_keeps_its_feed_teaser(core, site):
    base, routes, _ = site
    routes["/posts/locked"] = (302, {"Location": "/upgrade"}, "")
    routes["/upgrade"] = (
        200,
        {"Content-Type": "text/html"},
        "<html><head><title>Upgrade</title></head><body><article><h1>Unlock Content</h1>"
        "<p>For a yearly subscription you can access locked content. " * 5 + "</p></article></body></html>",
    )
    feed = core.subscribe(base + "/rss")["id"]
    article = core.ingest(
        feed,
        "locked",
        "Locked post",
        base + "/posts/locked",
        "<p>The rest of this is for paying members.</p>",
    )
    core.extract_article(article)
    saved = core.article(article)
    assert "paying members" in saved["body"] and "Unlock" not in saved["body"]
    assert saved["url"] == base + "/posts/locked"
    assert "paywall" in saved["tags"]
    assert saved["extracted"]


@pytest.mark.parametrize(
    ("asked", "landed", "gated"),
    [
        ("https://x.test/posts/a", "https://x.test/upgrade", True),
        ("https://x.test/blog/a", "https://x.test/us/user/login?next=/blog/a", True),
        ("https://x.test/p/a", "https://x.test/subscribe/", True),
        ("http://x.test/posts/a", "https://www.x.test/posts/a", False),
        ("https://x.test/?p=12", "https://x.test/2026/12/how-to-upgrade-your-bike", False),
        ("https://x.test/login", "https://x.test/login/", False),
        ("https://x.test/membership/posts/locked", "https://x.test/login", True),
        ("https://x.test/?p=12", "https://x.test/membership/posts/public", False),
    ],
)
def test_only_a_redirect_to_a_sign_in_or_subscription_page_counts_as_a_paywall(asked, landed, gated):
    page = (
        b"<html><body><article>"
        + b"<p>Enough words to make an article body here.</p>" * 5
        + b"</article></body></html>"
    )
    if gated:
        with pytest.raises(ValueError, match="sign-in or subscription"):
            extract(asked, document=(page, landed, {}), transcripts=False)
    else:
        assert extract(asked, document=(page, landed, {}), transcripts=False)["body"]
