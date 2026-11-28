from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier
from types import SimpleNamespace

import pytest

from muzhik.web import store


def recording(video, confidence="metadata"):
    return SimpleNamespace(
        id=video, title=f"title-{video}", channel="artist", confidence=confidence,
        clip=f"clip-{video}".encode(), full=f"full-{video}".encode(),
    )


def test_complete_selection_reopens_and_is_never_replaced(tmp_path):
    path = tmp_path / "cache" / "variants.sqlite"
    key = ("jp", 123)
    first = store.VariantStore(path)
    first.save(key, [recording("b"), recording("a")])
    second = store.VariantStore(path)
    second.save(key, [recording("c")])
    assert [v.id for v in second.summary(key)] == ["b", "a"]
    assert second.summary(("us", 123)) == ()
    assert second.partial(key) == ()
    assert second.media(key, "b", "preview") == ("title-b", b"clip-b")
    assert second.media(key, "a", "download") == ("title-a", b"full-a")
    assert second.media(key, "c", "download") is None
    assert not second.claim(key, "new")


@pytest.mark.parametrize("confidence", [("audio", "audio"), ("metadata", "audio")])
def test_existing_pair_returns_first_audio_match(tmp_path, confidence):
    db = store.VariantStore(tmp_path / "cache.sqlite")
    key = ("us", 123)
    db.save(key, [recording("a", confidence[0]), recording("b", confidence[1])])
    selected, = db.summary(key)
    assert selected.id == ("a" if confidence[0] == "audio" else "b")
    assert db.media(key, selected.id, "download")[1] == f"full-{selected.id}".encode()


def test_concurrent_independent_writers_publish_one_whole_selection(tmp_path):
    db = store.VariantStore(tmp_path / "cache.sqlite")
    key = ("us", 123)
    barrier = Barrier(2)

    def save(prefix):
        barrier.wait(4)
        db.save(key, [recording(prefix + "1"), recording(prefix + "2")])

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(save, ["a", "b"]))
    assert [v.id for v in db.summary(key)] in (["a1", "a2"], ["b1", "b2"])


def test_media_write_error_rolls_back_whole_selection(tmp_path):
    db = store.VariantStore(tmp_path / "cache.sqlite")
    key = ("us", 123)
    broken = recording("b")
    broken.full = b""
    with pytest.raises(sqlite3.IntegrityError):
        db.save(key, [recording("a"), broken])
    assert db.summary(key) == ()
    assert db.media(key, "a", "preview") is None
    db.save(key, [recording("a")])
    assert db.media(key, "a", "download") == ("title-a", b"full-a")


def test_lease_renewal_takeover_and_partial_visibility(tmp_path, monkeypatch):
    path = tmp_path / "cache.sqlite"
    a, b = store.VariantStore(path), store.VariantStore(path)
    key = ("us", 123)
    now = 100
    monkeypatch.setattr(store, "time", lambda: now)
    assert a.claim(key, "old", ttl=5)
    a.stage_first(key, "old", recording("a"))
    a.stage_first(key, "old", recording("a"))
    assert b.summary(key) == ()
    assert [v.id for v in b.partial(key)] == ["a"]
    assert b.media(key, "a", "preview") == ("title-a", b"clip-a")
    assert not b.claim(key, "new")
    now += 4
    assert a.claim(key, "old", ttl=5)
    now += 2
    assert not b.claim(key, "new")
    now += 3
    assert b.partial(key) == ()
    assert b.media(key, "a", "download") is None
    assert b.claim(key, "new")
    with pytest.raises(store.LeaseLost):
        a.save(key, [recording("a")], owner="old")
    b.stage_first(key, "new", recording("b"))
    a.release(key, "old")
    assert b.media(key, "a", "preview") is None
    assert [v.id for v in a.partial(key)] == ["b"]
    b.save(key, [recording("b"), recording("c")], owner="new")
    b.release(key, "new")
    assert [v.id for v in a.summary(key)] == ["b", "c"]
    assert a.partial(key) == ()
    assert a.media(key, "b", "download") == ("title-b", b"full-b")


@pytest.mark.parametrize("publish_with", ["stage_first", "save"])
def test_publish_mp3_reuses_previously_served_preview(tmp_path, publish_with):
    key = ("us", 2)
    path = tmp_path / "cache.sqlite"
    writer, reader = store.VariantStore(path), store.VariantStore(path)
    writer.claim(key, "worker")
    early = recording("first")
    early.full = None
    writer.stage_preview(key, "worker", early)
    assert reader.summary(key) == ()
    assert reader.partial(key)[0].download_ready is False
    assert reader.media(key, "first", "preview")[1] == early.clip
    assert reader.media(key, "first", "download") is None
    final = recording("first")
    final.clip = b"different"
    if publish_with == "stage_first":
        writer.stage_first(key, "worker", final)
        writer.stage_first(key, "worker", final)
        writer.clear_preview(key, "worker")
        assert reader.partial(key)[0].download_ready is True
    writer.save(key, [final], owner="worker")
    assert reader.summary(key)[0].download_ready is True
    assert reader.media(key, "first", "preview")[1] == early.clip
    assert reader.media(key, "first", "download")[1] == final.full


def test_only_owner_can_clear_or_replace_provisional_preview(tmp_path):
    key = ("us", 3)
    db = store.VariantStore(tmp_path / "cache.sqlite")
    db.claim(key, "owner")
    db.stage_preview(key, "owner", recording("first"))
    with pytest.raises(store.LeaseLost):
        db.clear_preview(key, "other")
    db.clear_preview(key, "owner")
    assert db.partial(key) == ()
    assert db.media(key, "first", "preview") is None
    db.stage_preview(key, "owner", recording("first"))
    broken = recording("first")
    broken.full = b""
    with pytest.raises(sqlite3.IntegrityError):
        db.save(key, [broken], owner="owner")
    assert db.summary(key) == ()
    assert db.partial(key)[0].download_ready is False
    db.stage_first(key, "owner", recording("replacement"))
    assert db.media(key, "first", "preview") is None
    assert db.media(key, "replacement", "download")[1] == b"full-replacement"
