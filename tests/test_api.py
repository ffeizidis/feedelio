from conftest import local_client
from fastapi.testclient import TestClient

from feedelio.api import app


def test_api_state_and_exports(core, site):
    with local_client() as client:
        result = client.post("/api/actions/subscribe", json={"payload": {"url": site[0] + "/rss"}})
        assert result.status_code == 200, result.text
        core.refresh(result.json()["id"])
        assert client.get("/api/overview").json()["counts"]["unread"] == 0  # New feeds start read.
        articles = client.get("/api/articles?q=independent").json()
        assert articles["total"] == 1
        id = articles["items"][0]["id"]
        assert client.get("/api/articles/" + id).status_code == 200
        assert (
            client.post(
                "/api/actions/change_articles", json={"payload": {"ids": [id], "read": False}}
            ).status_code
            == 200
        )
        unread = client.get("/api/articles?unread=true").json()
        assert unread["total"] == 1 and len(unread["items"]) == 1
        # Hiding read articles doesn't change how many the heading says there are.
        assert unread["all"] == client.get("/api/articles").json()["total"]
        assert client.get("/api/export/opml").headers["content-type"].startswith("application/xml")
        assert client.get("/api/export/json").json()["format"] == "feedelio"
        assert client.get("/api/articles/" + id + "/obsidian").status_code == 200


def test_local_extension_and_rebinding_guard(core):
    with local_client() as client:
        assert (
            client.post(
                "/api/actions/chrome_sync",
                json={"payload": {"entries": []}},
                headers={"Origin": "chrome-extension://test-id"},
            ).status_code
            == 200
        )
        assert client.get("/api/overview", headers={"Host": "untrusted.example"}).status_code == 403


def test_explicit_no_login_docker_mode(core, monkeypatch):
    monkeypatch.setenv("FEEDELIO_NO_AUTH", "1")
    monkeypatch.delenv("FEEDELIO_TOKEN", raising=False)
    with TestClient(app, base_url="http://localhost:8000", client=("172.17.0.1", 40000)) as client:
        assert client.get("/api/overview").status_code == 200
        assert (
            client.post(
                "/api/actions/save_settings",
                json={"payload": {"values": {"theme": "dark"}}},
                headers={"Origin": "http://localhost:8000"},
            ).status_code
            == 200
        )
        assert not client.cookies
        assert client.post("/api/login", json={"payload": {}}).status_code == 200
        assert not client.cookies
        assert client.get("/api/overview", headers={"Host": "evil.example"}).status_code == 403
        assert (
            client.post(
                "/api/actions/mark_all",
                json={"payload": {}},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )


def test_token_precedence_extension_csrf_chunked_limit_and_thumb_cache(core, monkeypatch):
    # F1: FEEDELIO_TOKEN always takes precedence over FEEDELIO_NO_AUTH=1.
    monkeypatch.setenv("FEEDELIO_NO_AUTH", "1")
    monkeypatch.setenv("FEEDELIO_TOKEN", "strong-secret")
    with TestClient(app, base_url="http://localhost:8000", client=("172.17.0.1", 40000)) as client:
        assert client.get("/api/overview").status_code == 401
        monkeypatch.setenv("FEEDELIO_SECURE_COOKIE", "1")
        secure_login = client.post("/api/login", json={"payload": {"token": "strong-secret"}})
        assert secure_login.status_code == 200
        assert "secure" in secure_login.headers.get("set-cookie", "").lower()
        monkeypatch.delenv("FEEDELIO_SECURE_COOKIE", raising=False)
        assert client.post("/api/login", json={"payload": {"token": "strong-secret"}}).status_code == 200
        # F3: Cookie auth does not satisfy chrome-extension:// CSRF exemption; Bearer does.
        assert (
            client.post(
                "/api/actions/chrome_sync",
                json={"payload": {"entries": []}},
                headers={"Origin": "chrome-extension://untrusted-ext"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/actions/chrome_sync",
                json={"payload": {"entries": []}},
                headers={
                    "Origin": "chrome-extension://feedelio-ext",
                    "Authorization": "Bearer strong-secret",
                },
            ).status_code
            == 200
        )
        # F8: Thumbnail Cache-Control is preserved instead of overwritten to no-store.
        thumb = core.thumbnail_path("dQw4w9WgXcQ")
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"\xff\xd8\xff\xd9")
        resp = client.get("/api/thumbs/dQw4w9WgXcQ")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "private, max-age=604800"
        # F4: Chunked body (no Content-Length) still enforces FEEDELIO_MAX_IMPORT_MB.
        monkeypatch.setenv("FEEDELIO_MAX_IMPORT_MB", "0")

        def body_chunks():
            yield b'{"payload":{"entries":[]}}'

        assert (
            client.post(
                "/api/actions/chrome_sync",
                content=body_chunks(),
                headers={
                    "Content-Type": "application/json",
                    "Origin": "http://localhost:8000",
                },
            ).status_code
            == 413
        )


def test_auth_csrf_and_command_allowlist(core, monkeypatch):
    monkeypatch.setenv("FEEDELIO_TOKEN", "private-test-token")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/overview").status_code == 401
        assert client.post("/api/login", json={"payload": {"token": "wrong"}}).status_code == 401
        assert client.post("/api/login", json={"payload": {"token": "private-test-token"}}).status_code == 200
        assert client.get("/api/overview").status_code == 200
        assert (
            client.post(
                "/api/actions/save_settings",
                json={"payload": {"values": {"theme": "dark"}}},
                headers={"Origin": "https://evil.test"},
            ).status_code
            == 403
        )
        assert client.post("/api/actions/reader", json={"payload": {}}).status_code == 400
        assert client.post("/api/actions/subscribe", json={"payload": {}}).status_code == 422
        assert client.get("/api/overview").headers["X-Frame-Options"] == "DENY"
    with TestClient(app) as extension:
        assert (
            extension.get("/api/overview", headers={"Authorization": "Bearer private-test-token"}).status_code
            == 200
        )


def test_page_addresses_serve_the_app_and_files_still_404(core):
    import pytest

    if not (app.routes and any(getattr(r, "name", "") == "web" for r in app.routes)):
        pytest.skip("Build the frontend with npm run build --prefix web first.")
    with TestClient(app) as client:
        home = client.get("/").text
        assert client.get("/f/abc123").text == home and client.get("/a/abc123").text == home
        assert client.get("/starred").text == home
        assert client.get("/missing.js").status_code == 404
