"""Vimeo: Watch Later and showcases kept beside the YouTube playlists, with saved video passwords."""

import pytest

from feedelio.core import PLAYLIST, VIMEO, YOUTUBE, content, now, vimeo


def item(n, **extra):
    return {
        "uri": f"/videos/{n}",
        "name": f"Clip {n}",
        "description": "About it",
        "link": f"https://vimeo.com/{n}",
        "duration": 90,
        "release_time": "2026-01-02T03:04:05+00:00",
        "user": {"name": "A maker"},
        "pictures": {
            "sizes": [
                {"width": 295, "link": "https://i.vimeocdn.com/s"},
                {"width": 640, "link": "https://i.vimeocdn.com/m"},
            ]
        },
        "privacy": {"view": "anybody"},
        **extra,
    }


def page(items, next=None):
    return {"data": items, "paging": {"next": next}}


def api(routes):
    """A stand-in for Vimeo's API: each path (without its query) maps to its pages in order."""
    calls = []

    def get(token, path):
        calls.append(path)
        key = path.split("?")[0]
        pages = routes[key]
        if isinstance(pages, Exception):
            raise pages
        number = int(dict(p.split("=") for p in path.split("?")[1].split("&")).get("page", 1))
        return pages[number - 1]

    get.calls = calls
    return get


ROUTES = {
    "/me": [{"uri": "/users/1", "name": "Me"}],
    "/me/watchlater": [page([item(1), item(2)], next="/me/watchlater?page=2"), page([item(3)])],
    "/me/albums": [page([{"uri": "/users/9/albums/77", "name": "Talks"}])],
    "/me/albums/77/videos": [page([item(4, privacy={"view": "password"})])],
}


def saved(core, feed_id):
    return core.rows(
        "SELECT guid,title,author,url,duration,meta FROM articles WHERE feed_id=? ORDER BY json_extract(meta,'$.position')",
        (feed_id,),
    )


def test_collect_reads_watch_later_and_every_showcase_page_by_page():
    get = api(ROUTES)
    playlists = vimeo.collect(lambda path: get("token", path))
    assert [(p["id"], p["title"], len(p["videos"])) for p in playlists] == [
        ("watchlater", "Watch later", 3),
        ("album-77", "Talks", 1),
    ]
    first = playlists[0]["videos"][0]
    assert first == {
        "id": "1",
        "title": "Clip 1",
        "url": "https://vimeo.com/1",
        "author": "A maker",
        "body": "About it",
        "duration": 90,
        "published": "2026-01-02T03:04:05+00:00",
        "picture": "https://i.vimeocdn.com/m",
        "password": False,
    }
    assert playlists[1]["videos"][0]["password"] is True
    assert any(c.startswith("/me/watchlater?page=2") for c in get.calls)


def test_a_showcase_that_fails_is_sent_as_partial():
    get = api(dict(ROUTES, **{"/me/albums/77/videos": ValueError("boom")}))
    playlists = vimeo.collect(lambda path: get("token", path))
    assert playlists[1]["partial"] and playlists[1]["error"] == "boom"


def test_vimeo_playlists_sit_beside_youtube_ones(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")
    core.youtube_sync([{"id": "WL", "title": "Watch later", "videos": [{"id": "video000001", "title": "Y"}]}])
    result = core.vimeo_sync()
    assert result == {"playlists": 2, "new": 4}
    ids = {p["id"]: p["folder_id"] for p in core.overview()["playlists"]}
    assert ids == {PLAYLIST + "WL": YOUTUBE, VIMEO + "watchlater": YOUTUBE, VIMEO + "album-77": YOUTUBE}
    clips = saved(core, VIMEO + "watchlater")
    assert [c["guid"] for c in clips] == ["vimeo:video:1", "vimeo:video:2", "vimeo:video:3"]
    assert clips[0]["author"] == "A maker" and clips[0]["duration"] == 90
    assert clips[0]["meta"]["vimeo_id"] == "1" and clips[0]["meta"]["picture"] == "https://i.vimeocdn.com/m"
    assert saved(core, VIMEO + "album-77")[0]["meta"]["password_protected"] is True
    # Vimeo playlists show in the playlists view, with the YouTube ones.
    assert core.articles(view="youtube")["all"] == 5


def test_the_token_never_reaches_the_app_and_the_status_does(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")
    overview = core.overview()
    assert "secret-token" not in str(overview)
    assert overview["vimeo"]["connected"] and overview["vimeo"]["accounts"][0]["name"] == "Me"
    core.vimeo_disconnect("1")
    assert core.overview()["vimeo"]["connected"] is False


def test_a_refused_token_is_not_kept(core, monkeypatch):
    def refuse(token, path):
        raise ValueError("Vimeo refused the access token.")

    monkeypatch.setattr(vimeo, "request", refuse)
    with pytest.raises(ValueError):
        core.vimeo_connect("bad")
    assert core.overview()["vimeo"]["connected"] is False


def test_a_failed_sync_is_reported(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")
    monkeypatch.setattr(vimeo, "request", api(dict(ROUTES, **{"/me/watchlater": ValueError("down")})))
    with pytest.raises(ValueError):
        core.vimeo_sync()
    assert core.overview()["vimeo"]["accounts"][0]["error"] == "down"


def test_a_video_password_is_kept_per_video_and_shown_in_the_reader(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")
    core.vimeo_sync()
    id = core.rows("SELECT id FROM articles WHERE guid='vimeo:video:4'")[0]["id"]
    core.execute("video_password", {"article_id": id, "password": "  open sesame "})
    assert core.article(id)["video_password"] == "open sesame"
    # The list does not carry it, and a resync keeps it.
    assert "open sesame" not in str(core.articles(view="youtube"))
    core.vimeo_sync()
    assert core.article(id)["video_password"] == "open sesame"
    core.execute("video_password", {"article_id": id, "password": ""})
    assert core.article(id)["video_password"] == ""


def test_a_password_is_only_for_vimeo_videos(core):
    core.youtube_sync([{"id": "WL", "title": "Watch later", "videos": [{"id": "video000001", "title": "Y"}]}])
    id = core.rows("SELECT id FROM articles")[0]["id"]
    with pytest.raises(ValueError):
        core.execute("video_password", {"article_id": id, "password": "x"})


def test_vimeo_links_play_in_vimeos_player():
    assert content.embed_url("https://vimeo.com/123") == "https://player.vimeo.com/video/123"
    assert content.embed_url("https://vimeo.com/123/abc9f") == "https://player.vimeo.com/video/123?h=abc9f"
    assert content.embed_url("https://vimeo.com/channels/x/123") is None


def test_a_connected_account_is_synced_every_half_hour(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")  # Queues the first read.
    with core.db:
        core.db.execute("DELETE FROM jobs")
    core.schedule()
    assert core.rows("SELECT count(*) n FROM jobs WHERE kind='vimeo'")[0]["n"] == 0
    with core.db:
        core.db.execute("DELETE FROM jobs")
        core._setting("vimeo", {"queued": now(minutes=-31)})
    core.schedule()
    core.schedule()
    assert core.rows("SELECT count(*) n FROM jobs WHERE kind='vimeo'")[0]["n"] == 1


def test_a_showcase_that_fails_part_way_keeps_the_pages_before(core, monkeypatch):
    def failing_second_page(token, path):
        if path.startswith("/me/albums/77/videos?page=2"):
            raise ValueError("boom")
        return api(
            dict(ROUTES, **{"/me/albums/77/videos": [page([item(4)], next="/me/albums/77/videos?page=2")]})
        )(token, path)

    playlists = vimeo.collect(lambda path: failing_second_page("token", path))
    assert playlists[1]["partial"] and [v["id"] for v in playlists[1]["videos"]] == ["4"]


def test_a_video_that_goes_unlisted_plays_from_its_new_address(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", api(ROUTES))
    core.vimeo_connect("secret-token")
    core.vimeo_sync()
    moved = [
        page([item(1, link="https://vimeo.com/1/abc123"), item(2)], next="/me/watchlater?page=2"),
        page([item(3)]),
    ]
    monkeypatch.setattr(vimeo, "request", api(dict(ROUTES, **{"/me/watchlater": moved})))
    core.vimeo_sync()
    id = core.rows(
        "SELECT id FROM articles WHERE feed_id=? AND guid='vimeo:video:1'", (VIMEO + "watchlater",)
    )[0]["id"]
    assert core.article(id)["embed"] == "https://player.vimeo.com/video/1?h=abc123"


def test_a_failed_vimeo_sync_can_be_retried_from_the_job_log(core):
    assert core.execute("enqueue", {"kind": "vimeo"})["id"]


def test_vimeo_articles_are_not_probed_as_youtube_videos():
    assert content.video_id("https://vimeo.com/123") is None
    assert content.video_id("https://www.youtube.com/watch?v=video000001") == "video000001"


def accounts(by_token):
    """Vimeo's API for several accounts: each token sees its own routes."""
    apis = {token: api(routes) for token, routes in by_token.items()}

    def get(token, path):
        if token not in apis:
            raise ValueError("Vimeo refused the access token.")
        return apis[token](token, path)

    return get


SECOND = {
    "/me": [{"uri": "/users/2", "name": "Other"}],
    "/me/watchlater": [page([item(7), item(1)])],
    "/me/albums": [page([])],
}


def test_each_account_keeps_its_own_watch_later(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"secret-one": ROUTES, "secret-two": SECOND}))
    core.vimeo_connect("secret-one")
    core.vimeo_connect("secret-two")
    assert core.vimeo_sync() == {"playlists": 3, "new": 6}
    titles = {p["id"]: p["title"] for p in core.overview()["playlists"]}
    assert titles == {
        VIMEO + "watchlater": "Watch later · Me",
        VIMEO + "2-watchlater": "Watch later · Other",
        VIMEO + "album-77": "Talks",
    }
    assert [c["guid"] for c in saved(core, VIMEO + "2-watchlater")] == ["vimeo:video:7", "vimeo:video:1"]
    names = [a["name"] for a in core.overview()["vimeo"]["accounts"]]
    assert names == ["Me", "Other"] and "secret-" not in str(core.overview())


def test_connecting_an_account_again_replaces_its_token(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"one": ROUTES, "renewed": ROUTES}))
    core.vimeo_connect("one")
    core.vimeo_connect("renewed")
    assert [a["token"] for a in core._stored("vimeo_accounts")] == ["renewed"]


def test_one_account_failing_does_not_stop_the_other(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"one": ROUTES, "two": SECOND}))
    core.vimeo_connect("one")
    core.vimeo_connect("two")
    monkeypatch.setattr(vimeo, "request", accounts({"two": SECOND}))
    with pytest.raises(ValueError, match="Me: Vimeo refused"):
        core.vimeo_sync()
    status = {a["name"]: a for a in core.overview()["vimeo"]["accounts"]}
    assert "refused" in status["Me"]["error"] and status["Other"]["synced"] and not status["Other"]["error"]
    assert len(saved(core, VIMEO + "2-watchlater")) == 2


def test_disconnecting_one_account_keeps_the_other_and_the_videos(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"one": ROUTES, "two": SECOND}))
    core.vimeo_connect("one")
    core.vimeo_connect("two")
    core.vimeo_sync()
    core.vimeo_disconnect("1")
    assert [a["name"] for a in core.overview()["vimeo"]["accounts"]] == ["Other"]
    assert len(saved(core, VIMEO + "watchlater")) == 3


def test_the_first_versions_account_keeps_its_playlist(core, monkeypatch):
    """A single token stored before accounts were a list keeps vm-watchlater and its state."""
    monkeypatch.setattr(vimeo, "request", accounts({"old": ROUTES, "two": SECOND}))
    with core.db:
        core._setting("vimeo_token", "old")
        core._setting("vimeo", {"account": "Me", "queued": now()})
    assert core.overview()["vimeo"]["accounts"] == [{"id": "", "name": "Me", "synced": "", "error": ""}]
    core.vimeo_sync()
    first = saved(core, VIMEO + "watchlater")
    assert len(first) == 3 and core._stored("vimeo_primary") == "1"
    core.vimeo_connect("two")
    core.vimeo_sync()
    assert len(saved(core, VIMEO + "watchlater")) == 3 and len(saved(core, VIMEO + "2-watchlater")) == 2
    assert core._stored("vimeo_token") is None


def test_a_moved_over_account_connected_again_is_not_added_twice(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"old": ROUTES, "new": ROUTES}))
    with core.db:
        core._setting("vimeo_token", "old")
    core.vimeo_connect("new")
    assert [(a["id"], a["token"]) for a in core._stored("vimeo_accounts")] == [("1", "new")]
    core.vimeo_sync()
    assert {p["id"] for p in core.overview()["playlists"]} == {VIMEO + "watchlater", VIMEO + "album-77"}


def test_an_older_backups_token_is_taken_up_after_the_app_was_opened(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"old": ROUTES}))
    assert core.overview()["vimeo"]["connected"] is False
    with core.db:
        core._setting("vimeo_token", "old")  # As a previous version's backup restores it.
    assert core.overview()["vimeo"]["connected"] is True
    core.vimeo_sync()
    assert len(saved(core, VIMEO + "watchlater")) == 3


def test_a_first_account_whose_token_stopped_working_is_replaced_explicitly(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"new": ROUTES}))  # "old" is now refused.
    with core.db:
        core._setting("vimeo_token", "old")
    with pytest.raises(ValueError, match="Disconnect it first"):
        core.vimeo_connect("new")
    core.vimeo_disconnect("")
    core.vimeo_connect("new")
    core.vimeo_sync()
    assert [a["id"] for a in core._stored("vimeo_accounts")] == ["1"]
    assert {p["id"] for p in core.overview()["playlists"]} == {VIMEO + "watchlater", VIMEO + "album-77"}


def test_an_account_connected_during_a_sync_is_read_after_it(core, monkeypatch):
    monkeypatch.setattr(vimeo, "request", accounts({"one": ROUTES, "two": SECOND}))
    core.vimeo_connect("one")
    with core.db:
        core.db.execute("UPDATE jobs SET status='running' WHERE kind='vimeo'")
    core.vimeo_connect("two")
    statuses = sorted(j["status"] for j in core.rows("SELECT status FROM jobs WHERE kind='vimeo'"))
    assert statuses == ["queued", "running"]


def test_a_showcase_read_in_part_keeps_its_videos_and_fails_the_job(core, monkeypatch):
    def failing_second_page(token, path):
        if path.startswith("/me/albums/77/videos?page=2"):
            raise ValueError("boom")
        routes = dict(
            ROUTES, **{"/me/albums/77/videos": [page([item(4)], next="/me/albums/77/videos?page=2")]}
        )
        return api(routes)(token, path)

    monkeypatch.setattr(vimeo, "request", failing_second_page)
    core.vimeo_connect("one")
    with pytest.raises(ValueError, match="Could not read all of Talks"):
        core.vimeo_sync()
    assert len(saved(core, VIMEO + "album-77")) == 1 and len(saved(core, VIMEO + "watchlater")) == 3


def test_the_playlist_order_names_each_site_once(core):
    assert core.save_settings({"playlist_order": ["vm-", "yt-"]})["playlist_order"] == ["vm-", "yt-"]
    for bad in (["yt-"], ["yt-", "yt-"], "yt-vm-", ["yt-", "vm-", "x-"]):
        with pytest.raises(ValueError):
            core.save_settings({"playlist_order": bad})


def test_a_custom_vimeo_link_is_kept_as_one_its_player_is_found_from():
    assert (
        vimeo.video(item(128674604, link="https://vimeo.com/someone/null"))["url"]
        == "https://vimeo.com/128674604"
    )
    assert vimeo.video(item(5, link="https://vimeo.com/5/abc123"))["url"] == "https://vimeo.com/5/abc123"
    assert vimeo.video(item(5, link="https://vimeo.com/6"))["url"] == "https://vimeo.com/5"


def test_a_video_saved_under_a_custom_link_plays_after_the_next_sync(core, monkeypatch):
    custom = [page([item(1, link="https://vimeo.com/someone/null")])]
    monkeypatch.setattr(vimeo, "request", api(dict(ROUTES, **{"/me/watchlater": custom})))
    core.vimeo_connect("token")
    core.vimeo_sync()
    with core.db:  # As the previous version stored it.
        changed = core.db.execute(
            "UPDATE articles SET url='https://vimeo.com/someone/null' WHERE guid='vimeo:video:1'"
        ).rowcount
    assert changed == 1
    id = core.rows("SELECT id FROM articles WHERE guid='vimeo:video:1'")[0]["id"]
    assert core.article(id)["embed"] is None  # The custom link alone finds no player.
    core.vimeo_sync()
    id = core.rows("SELECT id FROM articles WHERE guid='vimeo:video:1'")[0]["id"]
    assert core.article(id)["embed"] == "https://player.vimeo.com/video/1"
