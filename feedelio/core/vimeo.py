"""Reads the connected Vimeo account's Watch Later and showcases with Vimeo's API.

This is the only file that knows Vimeo's formats. The account is connected with
a personal access token (developer.vimeo.com/apps, Public and Private scopes),
which stays on this server.
"""

import re

import httpx

from .content import USER_AGENT
from .network import http_client

API = "https://api.vimeo.com"
FIELDS = "uri,name,description,link,duration,release_time,user.name,pictures.sizes,privacy.view"
MAX_PAGES = 50  # 100 videos a page.
THUMB_WIDTH = 640


def request(token, path):
    """One API call; path is everything after the host, query included."""
    headers = {
        "Authorization": "bearer " + token,
        "Accept": "application/vnd.vimeo.*+json;version=3.4",
        "User-Agent": USER_AGENT,
    }
    with http_client(timeout=30) as client:
        response = client.get(API + path, headers=headers)
    if response.status_code in (401, 403):
        raise ValueError("Vimeo refused the access token. Make a new one with the Public and Private scopes.")
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError:
        raise ValueError(f"Vimeo returned {response.status_code}.") from None
    return response.json()


def listing(get, path, fields=FIELDS):
    """Every item of a paged listing, following Vimeo's own next links."""
    url = f"{path}?per_page=100&fields={fields}&page=1"
    for _ in range(MAX_PAGES):
        data = get(url)
        yield from data.get("data") or []
        url = (data.get("paging") or {}).get("next")
        if not url:
            return
        if "fields=" not in url:
            url += "&fields=" + fields
    raise ValueError("Too many pages.")


def account(get):
    """The account a token reads: its user id and name."""
    me = get("/me?fields=uri,name")
    id = (me.get("uri") or "").rsplit("/", 1)[-1]
    if not id.isdigit():
        raise ValueError("Vimeo did not say which account this token belongs to.")
    return id, me.get("name") or "Vimeo account " + id


def playable_link(link, id):
    """vimeo.com/<id>, or vimeo.com/<id>/<hash> for an unlisted video: the forms its
    player can be found from. A custom link (vimeo.com/<user>/<name>) becomes the first."""
    if re.fullmatch(rf"https://vimeo\.com/{id}(/[0-9a-f]+)?/?", link):
        return link.rstrip("/")
    return f"https://vimeo.com/{id}"


def video(item):
    """What is kept of a video, or None for an item that is not one."""
    id = (item.get("uri") or "").rsplit("/", 1)[-1].split(":")[0]
    if not id.isdigit():
        return None
    sizes = sorted((item.get("pictures") or {}).get("sizes") or [], key=lambda s: s.get("width") or 0)
    picture = next((s for s in sizes if (s.get("width") or 0) >= THUMB_WIDTH), sizes[-1] if sizes else {})
    return {
        "id": id,
        "title": item.get("name") or "",
        "url": playable_link(item.get("link") or "", id),
        "author": (item.get("user") or {}).get("name") or "",
        "body": item.get("description") or "",
        "duration": int(item.get("duration") or 0),
        "published": item.get("release_time"),
        "picture": picture.get("link") or "",
        "password": (item.get("privacy") or {}).get("view") == "password",
    }


def collect(get):
    """Watch Later and every showcase, each with its videos in Vimeo's order.

    A showcase that fails part way is sent as partial, so nothing in it is
    taken to have left it.
    """
    playlists = [{"id": "watchlater", "title": "Watch later", "path": "/me/watchlater"}]
    for album in listing(get, "/me/albums", "uri,name"):
        id = (album.get("uri") or "").rsplit("/", 1)[-1]
        if id.isdigit():
            playlists.append(
                {"id": "album-" + id, "title": album.get("name") or id, "path": f"/me/albums/{id}/videos"}
            )
    result = []
    for p in playlists:
        playlist = {"id": p["id"], "title": p["title"], "videos": []}
        try:
            # Kept as read, so a page that fails keeps the pages before it.
            for item in listing(get, p["path"]):
                if kept := video(item):
                    playlist["videos"].append(kept)
        except (httpx.HTTPError, ValueError) as error:
            if p["id"] == "watchlater":
                raise  # Nothing can be read: say so rather than sync half an account.
            playlist.update(partial=True, error=str(error))
        result.append(playlist)
    return result
