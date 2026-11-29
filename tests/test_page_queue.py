"""Real Chrome integration with a deterministic catalogue and temporary server."""

import os
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from werkzeug.serving import make_server


@pytest.fixture
def queue_server(tmp_path, monkeypatch):
    with monkeypatch.context() as profile:
        profile.setenv("USERPROFILE", str(tmp_path))
        profile.setenv("HOME", str(tmp_path))
        from muzhik.web import app as web
        from muzhik.web.variants import Variant

    # This fixture stores its synthetic catalogue and audio under the US storefront.
    monkeypatch.setattr(web, "FEATURED", web.FEATURED.replace("/ru/", "/us/"))
    calls, requests = [], []
    started, last_started, release_first, release_last = Event(), Event(), Event(), Event()
    rows = [
        {"kind": "song", "title": "First", "id": 101},
        {"kind": "album", "title": "Album", "id": 999},
        {"kind": "song", "title": "Unavailable", "id": 102},
        {"kind": "song", "title": "Last", "id": 103},
    ]

    def find(region, track, on_progress):
        calls.append(("start", track))
        try:
            if track == 101:
                started.set()
                assert release_first.wait(15)
            elif track == 102:
                raise ValueError("Upstream failed")
            elif track == 103:
                last_started.set()
                assert release_last.wait(15)
            return [
                Variant(f"video-{track}-{i}", f"Song {track}", "Artist", "metadata",
                        b"preview", f"file from {track}/{i}".encode())
                for i in (1, 2)
            ]
        finally:
            calls.append(("end", track))

    monkeypatch.setitem(web.app.config, "VARIANT_DB", tmp_path / "queue.sqlite3")
    monkeypatch.setattr(web, "prepared", web.OrderedDict())
    monkeypatch.setattr(web, "read_page", lambda url, term, epoch: ("Catalogue", "", "", rows))
    monkeypatch.setattr(web.apple, "prefetch_visible", lambda *args: None)
    monkeypatch.setattr(web.apple, "recordings", lambda item, region: [
        SimpleNamespace(catalogue={"artistName": "Apple Artist", "trackName": f"Song {item}"})])
    monkeypatch.setattr(web, "find_variants", find)
    def record_request(environ, start_response):
        requests.append(urlsplit(environ["PATH_INFO"] + "?" + environ.get("QUERY_STRING", "")))
        return web.app(environ, start_response)

    with make_server("127.0.0.1", 0, record_request, threaded=True) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(
                url=f"http://127.0.0.1:{server.server_port}", calls=calls, requests=requests,
                started=started, last_started=last_started, release_first=release_first,
                release_last=release_last,
            )
        finally:
            release_first.set()
            release_last.set()
            server.shutdown()
            thread.join()


@pytest.mark.skipif(os.getenv("MUZHIK_UI_TEST") != "1", reason="opt-in Chrome regression")
@pytest.mark.parametrize("path", ["/", "/?q=test"], ids=["home", "search"])
def test_page_prepares_songs_in_order_and_downloads_first(path, queue_server):
    from playwright.sync_api import sync_playwright

    srv = queue_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(accept_downloads=True)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(srv.url + path, wait_until="domcontentloaded")
        buttons = page.locator(".download-first")
        assert buttons.count() == 3
        assert srv.started.wait(5)
        assert srv.calls == [("start", 101)]
        assert not [r for r in srv.requests if r.path.startswith("/media/")]
        with page.expect_download(timeout=12000) as early:
            buttons.first.click(timeout=5000)
            srv.release_first.set()
        assert early.value.suggested_filename == "Apple Artist - Song 101.mp3"
        assert early.value.path().read_bytes().endswith(b"file from 101/1")
        with page.expect_response(
            lambda response: "/api/variants/us/103" in response.url
            and "background=1" in response.url and response.status == 200,
            timeout=12000,
        ):
            srv.release_last.set()
        assert srv.calls == [(action, track) for track in (101, 102, 103) for action in ("start", "end")]
        assert [r.path for r in srv.requests if "background=1" in r.query] == [
            f"/api/variants/us/{track}" for track in (101, 102, 103)
        ]
        assert [r.path for r in srv.requests if r.path.startswith("/media/")] == [
            "/media/us/101/video-101-1/download"
        ]
        with page.expect_download() as ready:
            buttons.last.click()
        assert ready.value.path().read_bytes().endswith(b"file from 103/1")
        assert ready.value.suggested_filename == "Apple Artist - Song 103.mp3"
        assert not page.locator("#choices").evaluate("dialog => dialog.open")
        assert not errors
        browser.close()


@pytest.mark.skipif(os.getenv("MUZHIK_UI_TEST") != "1", reason="opt-in Chrome regression")
def test_manual_lookup_and_background_queue_run_with_dialog_open(queue_server):
    from playwright.sync_api import sync_playwright

    srv = queue_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.goto(srv.url, wait_until="domcontentloaded")
        assert srv.started.wait(5)
        page.locator(".variants").last.click()
        assert srv.last_started.wait(5)
        assert srv.calls == [("start", 101), ("start", 103)]
        with page.expect_response(
            lambda response: "/api/variants/us/102" in response.url and "background=1" in response.url,
        ):
            srv.release_first.set()
        assert page.locator("#choices").evaluate("dialog => dialog.open")
        srv.release_last.set()
        page.wait_for_function("document.querySelector('#choice-status').dataset.stage === 'done'")
        assert page.locator("#choice-list .choice").count() == 2
        assert srv.calls.count(("start", 103)) == 1
        browser.close()


@pytest.mark.skipif(os.getenv("MUZHIK_UI_TEST") != "1", reason="opt-in Chrome regression")
@pytest.mark.parametrize('embedded', [True, False], ids=['telegram-web', 'telegram-native'])
def test_download_actions_inside_telegram_frame(queue_server, monkeypatch, embedded):
    from playwright.sync_api import expect, sync_playwright
    from muzhik.web.app import app

    srv = queue_server
    srv.release_first.set()
    srv.release_last.set()
    monkeypatch.setitem(app.config, "SECRET_KEY", "ui-fixture")
    cookie = app.session_interface.get_signing_serializer(app).dumps({"uid": 123, "telegram_client": not embedded})
    delivered = []

    def deliver(route):
        assert route.request.method == "POST"
        assert route.request.headers["x-muzhik-delivery"] == "telegram"
        delivered.append(urlsplit(route.request.url).path)
        if delivered[-1].startswith("/preview/"):
            route.fulfill(status=502, json={"error": "Ошибка отправки превью"})
        else:
            route.fulfill(json={"ok": True})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.context.add_cookies([{"name": "session", "value": cookie, "url": srv.url}])
        page.route("**/embed", lambda route: route.fulfill(content_type="text/html", body=
                   '<iframe sandbox="allow-scripts allow-same-origin allow-forms" src="/"></iframe>'))
        page.route("**/download", deliver)
        page.route("**/preview/us/*", deliver)
        page.route("**/api/downloads/batch", lambda route: route.fulfill(json={"url": "/api/downloads/batch?ticket=ok"}))
        page.route("**/api/downloads/batch?ticket=ok", deliver)
        page.goto(srv.url + ("/embed" if embedded else "/"))
        frame = page.frame_locator("iframe") if embedded else page
        frame.get_by_role("button", name="Получить в Telegram First", exact=True).click()
        expect(frame.locator("#notice")).to_have_text("Файл отправлен в чат с ботом.")
        frame.locator(".variants").first.click()
        frame.get_by_role("link", name="Получить в Telegram · вариант 2").click()
        expect(frame.locator("#delivery-status")).to_have_text("Файл отправлен в чат с ботом.")
        frame.locator("#apple-preview").click()
        expect(frame.locator("#delivery-status")).to_have_text("Ошибка отправки превью")
        frame.locator("#close-choices").click()
        frame.locator(".select-track").first.click()
        frame.get_by_role("button", name="Получить ZIP в Telegram").click()
        expect(frame.locator("#notice")).to_have_text("Архив отправлен в чат с ботом.")
        assert delivered == ["/media/us/101/video-101-1/download", "/media/us/101/video-101-2/download",
                             "/preview/us/101", "/api/downloads/batch"]
        browser.close()
