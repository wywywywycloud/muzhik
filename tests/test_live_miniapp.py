"""Opt-in end-to-end check against an already running muzhik-web."""

import os
from threading import Thread

import pytest
from mutagen.mp3 import MP3


@pytest.fixture
def live_url(tmp_path, monkeypatch):
    if os.getenv("MUZHIK_COLD_BENCH") == "1":
        from werkzeug.serving import make_server
        with monkeypatch.context() as profile:
            # spotDL initializes its user cache on import. Keep the browser's real profile.
            profile.setenv("USERPROFILE", str(tmp_path))
            profile.setenv("HOME", str(tmp_path))
            from muzhik.web import app as web

        db = tmp_path / "cold.sqlite3"
        assert not db.exists() and not web.prepared
        monkeypatch.setitem(web.app.config, "VARIANT_DB", db)
        with make_server("127.0.0.1", 0, web.app, threaded=True) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                print(f"Cold browser run on {server.server_port}, backend {web.__file__}", flush=True)
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join()
    elif os.getenv("MUZHIK_LIVE_WEB"):
        yield os.environ["MUZHIK_LIVE_WEB"]
    else:
        pytest.skip("requires local server and live media")


def test_search_preview_and_download(tmp_path, live_url):
    from playwright.sync_api import sync_playwright

    track = os.getenv("MUZHIK_TEST_TRACK", "585972803")
    expected = os.getenv("MUZHIK_EXPECT_VARIANTS", "auto")
    assert expected in ("1", "2", "auto")
    query = os.getenv(
        "MUZHIK_TEST_QUERY", "Mariah Carey All I Want for Christmas Is You"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chrome", args=["--autoplay-policy=no-user-gesture-required"]
        )
        page = browser.new_page(
            viewport={"width": 420, "height": 850}, accept_downloads=True
        )
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(live_url, wait_until="domcontentloaded")
        page.get_by_role("textbox", name="Поиск музыки").fill(query)
        page.get_by_role("button", name="Найти").click()
        button = page.locator(f'.variants[data-url$="/{track}"]').first
        page.evaluate("""() => {
            document.addEventListener('click', event => {
                if (event.target.closest('.variants')) {
                    window.choiceTimes = {click: performance.now()};
                }
            }, true);
            document.addEventListener('loadedmetadata', event => {
                if (event.target.matches('#choice-list audio') && event.target.duration > 0) {
                    window.choiceTimes.firstPreviewMs ??= performance.now() - window.choiceTimes.click;
                }
            }, true);
            document.addEventListener('timeupdate', ({target}) => {
                if (target.matches('#choice-list audio') && target.currentTime > 0 && !target.paused) {
                    window.choiceTimes.firstAudioMs ??= performance.now() - window.choiceTimes.click;
                    window.choiceTimes.firstAudioId ??= target.closest('.choice').dataset.video;
                }
            }, true);
            new MutationObserver(() => {
                const times = window.choiceTimes;
                const first = document.querySelector('#choice-list audio');
                if (times && first && !first.dataset.benchmarkStarted) {
                    first.dataset.benchmarkStarted = '1';
                    first.play().catch(error => {
                        if (first.isConnected) times.playError = error.message;
                    });
                }
            }).observe(document.querySelector('#choice-list'), {subtree: true, childList: true});
            const status = document.querySelector('#choice-status');
            new MutationObserver(() => {
                if (status.dataset.stage === 'done') {
                    window.choiceTimes.doneMs ??= performance.now() - window.choiceTimes.click;
                }
            }).observe(status, {attributes: true, attributeFilter: ['data-stage']});
        }""")
        button.click()
        cards = page.locator("#choice-list .choice")
        page.wait_for_function(
            """window.choiceTimes.firstAudioMs != null || window.choiceTimes.playError ||
                document.querySelector('#choice-status').dataset.stage === 'error' ||
                (document.querySelector('#choice-status').dataset.stage === 'done' &&
                 !document.querySelector('#choice-list audio'))""",
            timeout=250000,
        )
        assert page.evaluate("window.choiceTimes.firstAudioMs") is not None, (
            page.evaluate("window.choiceTimes"), page.locator("#choice-status").inner_text()
        )
        first = cards.first
        page.wait_for_function(
            """document.querySelector('#choice-list .choice a[href]') ||
                ['done', 'error'].includes(document.querySelector('#choice-status').dataset.stage)""",
            timeout=250000,
        )
        assert first.get_by_role("link", name="Скачать вариант 1").count() == 1
        with page.expect_download(timeout=250000) as downloaded:
            first.get_by_role("link", name="Скачать вариант 1").click(timeout=250000)
        first_mp3 = tmp_path / "0.mp3"
        first_id = first.get_attribute("data-video")
        assert downloaded.value.url.endswith(f"/{first_id}/download")
        downloaded.value.save_as(first_mp3)
        download_ms = page.evaluate("performance.now() - window.choiceTimes.click")
        page.wait_for_function(
            "['done', 'error'].includes(document.querySelector('#choice-status').dataset.stage)",
            timeout=250000,
        )
        assert page.locator("#choice-status").get_attribute("data-stage") == "done"
        count = cards.count()
        assert count in (1, 2), page.locator("#choice-status").inner_text()
        if cards.filter(has_text="совпало аудиопревью").count():
            assert count == 1
        if expected != "auto":
            assert count == int(expected)
        ids, files = [], []
        for i in range(count):
            card = cards.nth(i)
            ids.append(card.get_attribute("data-video"))
            player = card.locator("audio")
            assert player.get_attribute("src").endswith(f"/{ids[-1]}/preview")
            if i:
                player.evaluate("a => a.play()")
            assert player.evaluate("a => a.duration") == pytest.approx(10, abs=0.015)
            page.wait_for_function(
                "i => document.querySelectorAll('#choice-list audio')[i].ended",
                arg=i,
                timeout=18000,
            )
            target = tmp_path / f"{i}.mp3"
            if i:
                with page.expect_download() as downloaded:
                    card.get_by_role("link").click()
                download = downloaded.value
                assert download.url.endswith(f"/{ids[-1]}/download")
                download.save_as(target)
            else:
                assert ids[-1] == first_id
            recording = MP3(target)
            assert recording.info.length > 10
            assert recording.tags["TIT2"] and recording.tags["TPE1"] and recording.tags["TALB"]
            files.append(target.read_bytes())
        assert len(set(ids)) == len(set(files)) == count
        times = page.evaluate("window.choiceTimes")
        page.get_by_role("button", name="Закрыть варианты").click()
        button.click()
        page.wait_for_function(
            "window.choiceTimes.doneMs != null && window.choiceTimes.firstAudioMs != null"
        )
        assert cards.count() == count
        warm = page.evaluate("window.choiceTimes")
        print(
            f"Apple {track} ({count} variants; YouTube {', '.join(ids)}): "
            f"first audio timeupdate {times['firstAudioMs']/1000:.2f}s ({times['firstAudioId']}), "
            f"first MP3 downloaded {download_ms/1000:.2f}s, "
            f"all variants {times['doneMs']/1000:.2f}s; "
            f"reopen playback {warm['firstAudioMs']/1000:.2f}s"
        )
        assert not errors
        browser.close()
