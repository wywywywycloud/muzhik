"""Telegram launch, personal playlists and batch actions through mobile Chrome."""

import importlib.util
import os
from pathlib import Path
import sys
from threading import Thread
from urllib.parse import urlencode, urljoin
from uuid import uuid4
from zipfile import ZipFile

import pytest
from werkzeug.serving import make_server

from test_telegram_access import TEST_TOKEN, signed_init


pytestmark = pytest.mark.skipif(not (
    os.getenv("MUZHIK_UI_TEST") == "1" and os.getenv("MUZHIK_TEST_DATABASE_URL")
), reason="requires Chrome and a test PostgreSQL database")


@pytest.fixture
def personal_web(tmp_path, monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from muzhik.web import mp3_tags

    schema = "ui_" + uuid4().hex
    dsn = os.environ["MUZHIK_TEST_DATABASE_URL"]
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            monkeypatch.setenv("MUZHIK_DATABASE_URL", make_conninfo(dsn, options=f"-c search_path={schema}"))
            monkeypatch.setenv("MUZHIK_CACHE_DB", str(tmp_path / "audio.sqlite3"))
            monkeypatch.setenv("BOT_TOKEN", TEST_TOKEN)
            monkeypatch.setenv("PUBLIC_HOST", "127.0.0.1")
            # Simulate the previous deployment's environment and ensure it stays private.
            monkeypatch.setenv("MUSICDL_PUBLIC_MODE", "1")
            path = Path(mp3_tags.__file__).with_name("app.py")
            spec = importlib.util.spec_from_file_location("muzhik.web._ui_app", path)
            web = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, spec.name, web)
            with monkeypatch.context() as profile:
                profile.setenv("USERPROFILE", str(tmp_path))
                profile.setenv("HOME", str(tmp_path))
                spec.loader.exec_module(web)
            # This fixture stores its synthetic catalogue and audio under the US storefront.
            monkeypatch.setattr(web, "FEATURED", web.FEATURED.replace("/ru/", "/us/"))
            from muzhik.web.variants import Variant
            songs = [dict(id=i, title=title, artist="Каталог", album="Альбом", kind="song", artwork="")
                     for i, title in enumerate(("Первый", "Второй", "Третий"), 101)]
            monkeypatch.setattr(web, "read_page", lambda *args: ("Каталог", "", "", songs))
            monkeypatch.setattr(web.apple, "prefetch_visible", lambda *args: None)
            for song in songs:
                track = song["id"]
                tag = mp3_tags.catalogue_tags(dict(trackName=song["title"], artistName=song["artist"],
                                                   collectionName=song["album"]), "us", track)
                mp3 = mp3_tags.tagged_mp3(f"audio-{track}".encode(), tag)
                web.variant_store(web.app.config["VARIANT_DB"]).save(("us", track), [
                    Variant(f"yt{track}", "Upload", "Channel", "audio", b"clip", mp3)])
            with make_server("127.0.0.1", 0, web.app, threaded=True) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    yield f"http://127.0.0.1:{server.server_port}"
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_personal_library_on_mobile(personal_web):
    from playwright.sync_api import expect, sync_playwright

    url = personal_web
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 375, "height": 800}, is_mobile=True, has_touch=True,
                                accept_downloads=True)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        assert page.goto(url + "/").status == 403
        assert page.request.get(url + "/api/playlists").status == 403
        signed_url = url + "/#" + urlencode({"tgWebAppData": signed_init(700001)})
        page.goto("about:blank")
        page.goto(signed_url)
        first = page.locator('.track[data-id="101"]')
        expect(first).to_be_visible()
        for width in (320, 375, 768, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            controls = first.locator(".play, .track-actions button").evaluate_all(
                "(buttons) => buttons.map(b => b.getBoundingClientRect().toJSON())")
            assert len(controls) == 4
            assert all(b["width"] >= 44 and b["height"] >= 44 for b in controls)
            assert max(b["y"] for b in controls) - min(b["y"] for b in controls) <= 2
            assert all(a["right"] <= b["left"] for a, b in zip(controls, controls[1:]))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_viewport_size({"width": 375, "height": 800})
        first.locator(".play").click()
        expect(page.locator("#player")).to_be_visible()
        page.locator("#stop").click()
        expect(page.locator("#player")).to_be_hidden()
        first.locator(".variants").click()
        expect(page.locator("#choices audio")).to_have_count(1)
        page.keyboard.press("Escape")
        expect(page.locator("#choices")).to_be_hidden()
        geometry = page.locator(".top-nav a, .profile-link").evaluate_all(
            "(items) => items.map(a => [a.getBoundingClientRect().x, a.getBoundingClientRect().right])")
        assert len(geometry) >= 3 and geometry[0][0] < geometry[1][0] < geometry[-1][0]
        assert all(right <= 375 for _, right in geometry)
        assert page.locator("#settings, #prefs").count() == 0
        fresh = page.request.get(url + "/api/playlists").json()["playlists"]
        assert [(p["name"], p["count"]) for p in fresh] == [("Downloads", 0)]

        # Hold an actual touch contact on the song title, then select another track by tap.
        tap_target = first.locator(".name")
        tap_target.scroll_into_view_if_needed()
        box = tap_target.bounding_box()
        point = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        cdp = page.context.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
        expect(page.locator("#selection-bar")).to_be_visible(timeout=3000)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.locator('.track[data-id="102"] .name').tap()
        page.locator("#add-selected").tap()
        expect(page.locator("#playlist-dialog")).to_be_visible()
        page.locator("#playlist-name").fill("Дорога")
        page.locator("#create-playlist").click()
        expect(page.locator("#playlist-dialog")).to_be_hidden()
        lists = page.request.get(url + "/api/playlists").json()["playlists"]
        assert [(p["name"], p["count"]) for p in lists] == [("Downloads", 0), ("Дорога", 2)]
        custom = str(lists[1]["id"])

        # A playlist can also be filled through its own search entry point.
        page.goto(url + "/playlists?id=" + custom)
        page.locator("#search-songs").click()
        page.get_by_role("textbox", name="Поиск музыки").fill("artist")
        page.get_by_role("button", name="Найти").click()
        page.locator(".filters").get_by_text("Треки", exact=True).click()
        assert "add_to=" + custom in page.url
        page.locator('.track[data-id="101"] .add-track').click()
        expect(page.locator("#notice")).to_be_visible()
        page.locator("#target-playlist").click()
        expect(page.locator(".track")).to_have_count(2)

        # Add one new track to an existing playlist from a search page.
        page.goto(url + "/?q=artist")
        page.locator('.track[data-id="103"] .select-track').click()
        page.locator("#add-selected").click()
        page.locator("#playlist-dialog").get_by_role("button", name="Дорога", exact=False).click()
        expect(page.locator("#playlist-dialog")).to_be_hidden()
        assert {t["id"] for t in page.request.get(url + "/api/playlists/" + custom).json()["tracks"]} == {101,102,103}

        page.locator(".top-nav a[href='/playlists']").click()
        page.get_by_text("Дорога", exact=True).click()
        expect(page.locator(".track")).to_have_count(3)
        page.locator('.track[data-id="103"] .select-track').click()
        page.locator("#cancel-selection").click()
        expect(page.locator("#selection-bar")).to_be_hidden()
        pending = page.request.post(url + "/api/downloads/batch", data={
            "tracks": [{"region": "us", "id": 103, "video": "yt103"}]})
        assert pending.ok
        pending_url = pending.json()["url"]
        assert page.request.get(url + "/api/playlists/downloads").json()["tracks"] == []
        page.locator('.track[data-id="101"] .select-track').click()
        page.locator('.track[data-id="102"] .name').click()
        with page.expect_download() as started:
            page.locator("#batch-download").tap()
        archive = started.value
        assert archive.url.startswith(url + "/") and archive.suggested_filename.endswith(".zip")
        with ZipFile(archive.path()) as bundle:
            assert set(bundle.namelist()) == {"Каталог - Первый.mp3", "Каталог - Второй.mp3"}
            for name, track in (("Первый",101), ("Второй",102)):
                assert bundle.read(f"Каталог - {name}.mp3").endswith(f"audio-{track}".encode())
        downloads = page.request.get(url + "/api/playlists/downloads").json()["tracks"]
        assert {t["id"] for t in downloads} == {101,102}
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator(".profile-link").click()
        expect(page.locator("main")).to_contain_text("Вера")
        expect(page.locator("main")).to_contain_text("700001")

        # The same WebView can be relaunched by a different signed Telegram account.
        next_launch = url + "/profile#" + urlencode({"tgWebAppData": signed_init(700002, "Анна")})
        page.goto(next_launch)
        expect(page.locator("main")).to_contain_text("700002")
        assert page.request.get(url + "/api/playlists/" + custom).status == 404
        assert page.request.get(urljoin(url, pending_url)).status in (403, 404)
        assert page.request.get(url + "/api/playlists/downloads").json()["tracks"] == []
        assert not errors
        browser.close()


def test_playlist_summary_is_ready_before_open_and_details_need_no_second_request(personal_web):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        url = personal_web
        page.goto(url + "/#" + urlencode({"tgWebAppData": signed_init(700003)}))
        page.wait_for_function("!!sessionStorage.getItem('musicdl.playlists.v1')")
        created = page.request.post(url + "/api/playlists", data={"name": "From another device"})
        assert created.ok
        held = []
        page.route("**/api/playlists", lambda route: held.append(route))
        page.locator(".top-nav a[href='/playlists']").click()
        expect(page.locator("#playlist-list")).to_contain_text("Downloads")
        assert len(held) == 1
        held.pop().continue_()
        expect(page.locator("#playlist-list")).to_contain_text("From another device")
        page.unroute("**/api/playlists")
        page.wait_for_function("id => playlistPages.has(detailURL(id, 1))", arg=created.json()["id"])
        details = []
        page.on("request", lambda r: details.append(r.url) if "/api/playlists/" in r.url else None)
        page.get_by_text("From another device", exact=True).click()
        expect(page.locator("#library-title")).to_have_text("From another device")
        assert not details
        browser.close()


def test_playlist_pagination_warms_after_render_and_reuses_pages(personal_web):
    from time import perf_counter
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.goto(personal_web + "/#" + urlencode({"tgWebAppData": signed_init(700004)}))
        page.wait_for_function("!!document.body.dataset.telegramUser")
        tracks = [{"id": n, "region": "us", "title": f"Track {n}"} for n in range(1, 31)]
        created = page.request.post(personal_web + "/api/playlists", data={"name":"Pages", "tracks":tracks})
        assert created.ok
        pid = created.json()["id"]
        prefix = "/api/playlists/" + pid + "?page="
        timings = {}
        page.route("**/api/variants/**", lambda route: route.fulfill(json={"stage":"done", "variants":[]}))
        reads = []
        page.on("request", lambda r: reads.append(r.url) if prefix in r.url else None)
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.emulateNetworkConditions", {"offline":False, "latency":120,
                 "downloadThroughput":2_000_000, "uploadThroughput":1_000_000})
        start = perf_counter()
        page.goto(personal_web + "/playlists")
        expect(page.locator("#playlist-list")).to_contain_text("Pages")
        timings["list"] = perf_counter() - start
        page.wait_for_function("id => playlistPages.has(detailURL(id, 1))", arg=pid)
        clock = "performance.now()"
        with page.expect_response(lambda r: prefix + "3" in r.url):
            start = perf_counter()
            page.get_by_text("Pages", exact=True).evaluate("(e) => e.click()")
            expect(page.locator(".track").first).to_contain_text("Track 1")
            timings["open"] = perf_counter() - start
        page.wait_for_function("id => playlistPages.has(detailURL(id, 3))", arg=pid)
        for n in (2,3):
            start = page.evaluate(clock)
            page.locator("#playlist-pages a").last.evaluate("(a) => a.click()")
            page.wait_for_function("n => document.querySelector('.track').dataset.id === String(n)", arg=(n-1)*12+1)
            timings[f"page{n}"] = (page.evaluate(clock) - start)/1000
        page.go_back()
        expect(page.locator(".track").first).to_contain_text("Track 13")
        page.go_back()
        expect(page.locator(".track").first).to_contain_text("Track 1")
        assert sorted(reads) == [personal_web + prefix + str(i) for i in (1,2,3)]
        start = perf_counter()
        page.locator(".track .add-track").first.evaluate("(b) => b.click()")
        expect(page.locator("#playlist-options")).to_contain_text("Pages")
        timings["picker"] = perf_counter() - start
        print("library UI (ms, 120ms emulated latency)", {k:round(v*1000) for k,v in timings.items()})
        browser.close()
