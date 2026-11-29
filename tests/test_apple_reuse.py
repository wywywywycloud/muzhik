from collections import OrderedDict

import pytest
import requests

from muzhik import apple
from muzhik.web import app as web


def song(item, **extra):
    return dict(
        kind="song", trackId=int(item), trackName="Song", artistName="One & Two",
        trackExplicitness="notExplicit", collectionName="Album", trackTimeMillis=120000,
        trackViewUrl="https://music.apple.com/us/song/one", previewUrl="https://example.com/clip.m4a",
    ) | extra


@pytest.fixture
def batch(monkeypatch):
    jobs = []
    class Pool:
        submit = staticmethod(jobs.append)
    monkeypatch.setattr(apple, "_cached_rows", OrderedDict())
    monkeypatch.setattr(apple, "_pending", {})
    monkeypatch.setattr(apple, "_prefetch_pool", Pool())
    return jobs


def test_visible_rows_share_one_lookup_and_keep_japanese_aliases(batch, mocker):
    api = mocker.patch.object(apple, "query", side_effect=[
        [song(1), song(2)], [song(1, trackName="日本語")]
    ])
    apple.prefetch_visible("jp", ["1", "2", "1"])
    apple.prefetch_visible("jp", ["2"])
    assert len(batch) == 1
    batch.pop()()
    refs = apple.recordings("1", "jp")
    assert [r.song.name for r in refs] == ["Song", "Song", "日本語", "日本語"]
    assert [(c.kwargs["id"], c.kwargs["lang"]) for c in api.call_args_list] == [
        ("1,2", "en_us"), ("1", "ja_jp"),
    ]
    apple.prefetch_visible("jp", ["1", "2"])
    assert not batch


@pytest.mark.parametrize("failure", [None, requests.Timeout()])
def test_partial_or_failed_batch_falls_back_to_individual_lookup(batch, mocker, failure):
    api = mocker.patch.object(apple, "query", side_effect=[
        failure or [song(1, previewUrl=None)], [song(1)]
    ])
    apple.prefetch_visible("us", ["1", "2"])
    batch.pop()()
    assert apple.recordings("1", "us")[0].preview.endswith("clip.m4a")
    assert [call.kwargs["id"] for call in api.call_args_list] == ["1,2", "1"]


def test_itunes_search_does_not_refetch_full_rows_or_cross_storefront(batch, mocker):
    api = mocker.patch.object(apple, "query", return_value=[song(1)])
    assert apple.search("song", "us", 10)[0]["id"] == 1
    assert apple.recordings("1", "us")[0].song.album_name == "Album"
    apple.recordings("1", "gb")
    assert [(c.args[0], c.kwargs["country"]) for c in api.call_args_list] == [
        ("search", "us"), ("lookup", "gb")
    ]


def test_background_preparation_only_for_visible_search_results(mocker):
    rows = [dict(kind="song", id=i, title="Song", artist="Artist", album="Album",
                 artwork="", url="") for i in range(1, 16)]
    mocker.patch.object(web, "read_page", return_value=("Search", "", "", rows))
    requests_seen = []
    mocker.patch.object(apple, "prefetch_visible",
                        side_effect=lambda region, ids: requests_seen.append((region, list(ids))))
    with web.app.test_client() as client:
        assert client.get("/?q=artist&page=2").status_code == 200
        assert client.get("/?q=artist&page=2", headers={"X-Muzhik-Prefetch": "1"}).status_code == 200
        assert client.get("/").status_code == 200
    assert requests_seen == [("us", [13, 14, 15])]

def test_catalogue_cache_coalesces_overlapping_searches_and_retries_failures():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    entered, release = Event(), Event()
    ready = Barrier(3)
    calls = []

    @web.catalogue_cache
    def search(term):
        calls.append(term)
        entered.set()
        assert release.wait(2)
        if term == "failure":
            raise ValueError(term)
        return term

    def reader():
        ready.wait(2)
        return search("track")

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(reader) for _ in range(2)]
        ready.wait(2)
        assert entered.wait(2)
        release.set()
        assert [task.result() for task in futures] == ["track", "track"]
    assert search("track") == "track"
    for _ in range(2):
        with pytest.raises(ValueError):
            search("failure")
    assert calls == ["track", "failure", "failure"]
