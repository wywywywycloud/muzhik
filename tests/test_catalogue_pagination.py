"""Catalogue pagination in real Chrome with a controlled upstream delay."""

import os
from threading import Thread
from time import perf_counter

import pytest
from werkzeug.serving import make_server


@pytest.mark.skipif(os.getenv("MUZHIK_UI_TEST") != "1", reason="requires Chrome")
@pytest.mark.parametrize("query", ["", "?q=album"])
def test_page_one_then_cached_pages(monkeypatch, query):
    from playwright.sync_api import expect, sync_playwright
    from muzhik.web import app as web

    rows = [{"id": str(i), "kind": "album", "title": f"Album {i}"} for i in range(30)]
    monkeypatch.setattr(web, "read_page", lambda *args: ("Result", "", "", rows))
    monkeypatch.setattr(web.apple, "search", lambda *args, **kwargs: [])
    monkeypatch.setattr(web.apple, "prefetch_visible", lambda *args: None)
    with make_server("127.0.0.1", 0, web.app, threaded=True) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome")
                page = browser.new_page()
                delayed, prefetches = [], []
                def hold(route):
                    if route.request.headers.get("x-muzhik-prefetch") == "1":
                        prefetches.append(route.request.url)
                        if len(prefetches) == 1:
                            delayed.append(route)
                            return
                    route.continue_()
                page.route("**/*", hold)
                with page.expect_request(lambda r: r.headers.get("x-muzhik-prefetch") == "1"):
                    page.goto(f"http://127.0.0.1:{server.server_port}/{query}")
                # The network request is held while the first page remains interactive.
                expect(page.locator("#tracks article").first).to_contain_text("Album 0")
                assert delayed
                delayed.pop().continue_()
                page.wait_for_function("""performance.getEntriesByType('resource').some(e =>
                    e.name.includes('page=3') && e.responseEnd > 0)""")
                # Mouse and history must both use the warmed data, even offline.
                page.context.set_offline(True)
                start = perf_counter()
                page.locator('#search-pages [rel=next]').click()
                expect(page.locator('#tracks article').first).to_contain_text("Album 12")
                print(f"Cached pagination {query or 'home'} click + browser check: {(perf_counter()-start)*1000:.0f} ms")
                page.locator('#search-pages [rel=next]').click()
                expect(page.locator('#tracks article').first).to_contain_text("Album 24")
                page.go_back()
                expect(page.locator('#tracks article').first).to_contain_text("Album 12")
                page.go_back()
                expect(page.locator('#tracks article').first).to_contain_text("Album 0")
                assert len(prefetches) == 2
                browser.close()
        finally:
            server.shutdown()
            worker.join()
