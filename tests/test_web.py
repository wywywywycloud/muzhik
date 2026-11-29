from io import BytesIO
from threading import Event
from types import SimpleNamespace
import wave

import pytest

from muzhik.web import app as web
from muzhik.web.variants import Variant, convert, preview


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(web.app.config, "VARIANT_DB", tmp_path / "variants.sqlite3")
    monkeypatch.setattr(web.apple, "recordings", lambda item, region: [
        SimpleNamespace(catalogue={"trackName": "Apple Song", "artistName": "Apple Artist"})])
    web.prepared.clear()
    with web.app.test_client() as client:
        yield client
    web.prepared.clear()


def test_variant_links_deliver_the_selected_file(client, mocker):
    catalogue = mocker.patch.object(web.apple, "recordings", return_value=[
        SimpleNamespace(catalogue={"artistName": "Apple Artist", "trackName": "Apple Song",
                                   "collectionName": "Apple Album"})])
    items = [
        Variant(
            str(i),
            f"Song {i}",
            "Artist",
            "metadata",
            f"clip-{i}".encode(),
            f"full-{i}".encode(),
        )
        for i in (1, 2)
    ]
    search = mocker.patch.object(web, "find_variants", return_value=items)
    url = "/api/variants/us/123"
    choices = client.get(url).json["variants"]
    assert len(choices) == 2
    for i, choice in enumerate(choices, 1):
        assert client.get(choice["preview"]).data == f"clip-{i}".encode()
        response = client.get(choice["download"])
        assert response.data.endswith(f"full-{i}".encode())
        assert "Apple Artist - Apple Song.mp3" in response.headers["Content-Disposition"]
        assert "attachment" in response.headers["Content-Disposition"]
    assert client.get(url).json["variants"] == choices
    search.assert_called_once()
    assert client.get("/media/us/123/unknown/download").status_code == 410

    # A fresh process has no in-memory lookup and a second user has no cookies.
    web.prepared.clear()
    web.variant_store.cache_clear()
    with web.app.test_client(use_cookies=False) as second:
        result = second.get(url + "?progress=1")
        assert result.status_code == 200
        assert result.json["variants"] == choices
        assert second.get(choices[0]["preview"]).data == b"clip-1"
        catalogue.side_effect = AssertionError("A tagged download must work offline")
        assert second.get(choices[1]["download"]).data.endswith(b"full-2")
        assert second.get("/media/gb/123/1/download").status_code == 410
    search.assert_called_once()


@pytest.mark.parametrize("count", [0, 1])
def test_no_placeholder_for_missing_match(client, mocker, count):
    mocker.patch.object(
        web,
        "find_variants",
        return_value=[Variant("one", "Song", "Artist", "audio", b"preview", b"full")][
            :count
        ],
    )
    assert len(client.get("/api/variants/us/123").json["variants"]) == count


def test_empty_lookup_retries_and_persists_first_success(client, mocker):
    item = Variant("one", "Song", "Artist", "audio", b"clip", b"full")
    search = mocker.patch.object(web, "find_variants", side_effect=[[], [item]])
    url = "/api/variants/us/123"
    assert client.get(url).json["variants"] == []
    assert client.get(url).json["variants"] == []
    search.assert_called_once()
    web.prepared[("us", 123)].finished_at -= 11
    assert client.get(url).json["variants"][0]["id"] == "one"
    web.prepared.clear()
    assert client.get(url).json["variants"][0]["id"] == "one"
    assert search.call_count == 2


def test_disk_hit_is_served_while_both_search_slots_are_busy(client, mocker):
    item = Variant("one", "Song", "Artist", "audio", b"clip", b"full")
    web.variant_store(web.app.config["VARIANT_DB"]).save(("us", 123), [item])
    submit = mocker.patch.object(web.workers, "submit")
    web.prepared.update({("us", 10): web.Lookup(), ("us", 11): web.Lookup()})
    assert client.get("/api/variants/us/123?progress=1").status_code == 200
    assert client.get("/api/variants/us/124?progress=1").status_code == 429
    submit.assert_not_called()


def test_background_saves_preview_and_mp3_while_foreground_has_its_own_worker(client, mocker):
    early, finish_background, finish_manual = Event(), Event(), Event()
    first = Variant("first", "Song", "Artist", "audio", b"clip", b"mp3")

    def search(region, track, on_progress):
        if track == 100:
            on_progress("preview_ready", Variant("first", "Song", "Artist", "audio", b"clip", None))
            early.set()
            assert finish_background.wait(5)
        if track == 200:
            assert finish_manual.wait(5)
        on_progress("first_ready", first)
        return [first]

    jobs = mocker.patch.object(web, "find_variants", side_effect=search)
    base = "/api/variants/us/"
    store = web.VariantStore(web.app.config["VARIANT_DB"])
    try:
        assert client.get(base + "100?background=1&progress=1").status_code == 202
        assert early.wait(5)
        assert store.media(("us", 100), "first", "preview") == ("Song", b"clip")
        assert client.get(base + "100?progress=1").json["stage"] == "preview_ready"
        assert client.get(base + "101?background=1&progress=1").status_code == 429
        assert client.get(base + "200?progress=1").status_code == 202
        finish_background.set()
        assert client.get(base + "100?background=1").json["stage"] == "done"
        assert store.media(("us", 100), "first", "download") == ("Song", b"mp3")
        assert store.summary(("us", 100))[0].id == "first"
        assert client.get(base + "200?background=1").status_code == 202
        assert client.get(base + "101?background=1").json["stage"] == "done"
        assert store.summary(("us", 101))
    finally:
        finish_background.set()
        finish_manual.set()
        client.get(base + "200")
    assert sorted(call.args[1] for call in jobs.call_args_list) == [100, 101, 200]


def test_clip_contains_exactly_ten_seconds():
    wav = BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(8000 * 2 * 24))
    mp3 = convert(wav.getvalue(), "-c:a", "libmp3lame", "-f", "mp3")
    with wave.open(BytesIO(preview(mp3, 24))) as clip:
        assert clip.getnframes() == 10 * clip.getframerate()


def test_waiting_browser_is_notified_on_first_ready(client, mocker):
    listening, allow_finish = Event(), Event()
    first = Variant("one", "Song", "Artist", "audio", b"clip", b"mp3")
    wait_for = web.cache_lock.wait_for

    def wait_for_update(predicate, timeout):
        listening.set()
        return wait_for(predicate, timeout)

    def search(region, track_id, on_progress):
        assert listening.wait(3)
        on_progress("first_ready", first)
        assert allow_finish.wait(3)
        return [first]

    mocker.patch.object(web.cache_lock, "wait_for", side_effect=wait_for_update)
    mocker.patch.object(web, "find_variants", side_effect=search)
    url = "/api/variants/us/123"
    assert client.get(url + "?progress=1").json["stage"] == "searching"
    try:
        response = client.get(url + "?progress=1&after=searching")
        assert response.status_code == 202
        assert response.json["variants"][0]["id"] == "one"
    finally:
        allow_finish.set()
    assert client.get(url).json["stage"] == "done"


def test_verified_clip_can_play_while_mp3_is_encoding(client, mocker):
    preview_ready, encode = Event(), Event()
    early = Variant("song", "Song", "Artist", "audio", b"clip", None)
    full = Variant("song", "Song", "Artist", "audio", b"clip", b"full")

    def search(region, track_id, on_progress):
        on_progress("preview_ready", early)
        preview_ready.set()
        assert encode.wait(5)
        on_progress("first_ready", full)
        return [full]

    mocker.patch.object(web, "find_variants", side_effect=search)
    url = "/api/variants/us/123"
    try:
        client.get(url + "?progress=1")
        assert preview_ready.wait(5)
        early_reply = client.get(url + "?progress=1")
        row, = early_reply.json["variants"]
        assert early_reply.json["stage"] == "preview_ready"
        assert row["download"] is None
        assert client.get(row["preview"]).data == b"clip"
    finally:
        encode.set()
    row2, = client.get(url).json["variants"]
    assert row2["preview"] == row["preview"]
    assert client.get(row2["download"]).data.endswith(b"full")


def test_reopen_joins_lookup_and_can_play_before_second_finishes(client, mocker):
    first = Variant("one", "Song", "Artist", "audio", b"clip", b"mp3")
    published, release = Event(), Event()

    def search(region, track_id, on_progress):
        on_progress("first_ready", first)
        published.set()
        assert release.wait(5)
        return [first]

    lookup = mocker.patch.object(web, "find_variants", side_effect=search)
    url = "/api/variants/us/123"
    try:
        assert client.get(url + "?progress=1").status_code == 202
        assert published.wait(5)
        partial = client.get(url + "?progress=1")
        assert partial.status_code == 202
        assert partial.json["stage"] == "first_ready"
        choice, = partial.json["variants"]
        assert client.get(choice["preview"]).data == b"clip"
        assert client.get(choice["download"]).data.endswith(b"mp3")
    finally:
        release.set()
    assert client.get(url).json == {"stage": "done", "variants": [choice]}
    lookup.assert_called_once()


@pytest.mark.parametrize(
    "files, expected, attempts",
    [
        ([b"a", b"a", b"b"], ["0"], 2),
        ([b"a", b"b", b"c"], ["0", "1"], 2),
        ([None, b"a", b"a"], ["1"], 3),
        ([b"a", None, b"b"], ["0", "2"], 3),
    ],
)
def test_first_two_playable_uploads(mocker, files, expected, attempts):
    from muzhik.web import variants

    song = SimpleNamespace(artist="Artist", name="Song", explicit=False, duration=100)
    mocker.patch.object(
        variants.apple,
        "recordings",
        return_value=[SimpleNamespace(song=song, preview=None)],
    )
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(variants, "candidate_batches", return_value=[[
        SimpleNamespace(result_id=str(i), explicit=False, duration=100)
        for i in range(3)
    ]])
    mocker.patch.object(variants, "inspect", return_value={"flags": []})
    prepare = mocker.patch.object(
        variants,
        "prepare",
        side_effect=lambda r, *_: Variant(
            r.result_id,
            "Song",
            "Artist",
            "metadata",
            b"clip",
            files[int(r.result_id)],
        ) if files[int(r.result_id)] is not None else None,
    )
    assert [v.id for v in variants.find_variants("us", 123)] == expected
    assert prepare.call_count == attempts

def test_home_uses_russian_chart_and_preserves_search_storefront(client, mocker):
    read = mocker.patch.object(web, "read_page", return_value=(
        "Top 100: Russia", "Apple Music", "", [{"kind": "song", "id": "123", "title": "Track"}]))
    html = client.get("/").get_data(as_text=True)
    assert "/ru/playlist/top-100-russia/" in read.call_args.args[0]
    assert "Популярное в России" in html
    assert "/api/variants/ru/123" in html
    assert 'name="region" type="hidden" value="us"' in html


def test_scheduled_chart_is_stable_until_next_successful_refresh(client, mocker, tmp_path, monkeypatch):
    path = tmp_path / "chart.json"
    monkeypatch.setitem(web.app.config, "CHART_FILE", str(path))
    rows = [{"id": str(i), "title": f"Track {i}", "kind": "song"} for i in range(1, 101)]
    upstream = mocker.patch.object(web, "read_page", return_value=("Chart", "", "", rows))
    refresh = lambda: web.app.test_cli_runner().invoke(args=["refresh-chart"])
    assert refresh().exit_code == 0
    first = path.read_bytes()
    assert "Track 1" in client.get("/").get_data(as_text=True)
    assert "Track 13" in client.get("/?page=2").get_data(as_text=True)
    assert upstream.call_count == 1
    upstream.return_value = ("Chart", "", "", rows[:50])
    assert refresh().exit_code != 0
    assert path.read_bytes() == first
    upstream.return_value = ("Chart", "", "", list(reversed(rows)))
    assert refresh().exit_code == 0
    assert "Track 100" in client.get("/").get_data(as_text=True)
