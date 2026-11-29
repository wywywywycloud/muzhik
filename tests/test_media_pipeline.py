from threading import Event
from types import SimpleNamespace

import pytest

from muzhik.web import variants


def test_album_audio_match_publishes_wav_after_primary_failure(mocker):
    shown = Event()
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=video, explicit=False, duration=180,
                            name="Song", author="Artist") for video in ("blocked", "album")]
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="apple")])
    mocker.patch.object(variants, "WebSearch")

    def pages(refs, *, deep=False, cache, primary_only=False, audio_check=False):
        if primary_only:
            yield hits[:1]
        elif not deep:
            yield hits

    def match(result, song, reference):
        return None if result == hits[0] else (({}, b"source"), True)

    def prepare(result, evidence, song, reference):
        assert shown.wait(3), "preview waited for MP3"
        return variants.Variant(result.result_id, "Song", "Artist", "audio", evidence["clip"], b"mp3")

    def progress(stage, item):
        if stage == "preview_ready":
            assert item.id == "album" and item.clip == b"clip" and not item.download_ready
            shown.set()

    mocker.patch.object(variants, "candidate_batches", side_effect=pages)
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants.audio, "features", return_value="fingerprint")
    inspect = mocker.patch.object(variants, "inspect")
    downloads = mocker.patch.object(variants, "direct_match", side_effect=match)
    mocker.patch.object(variants, "prepare", side_effect=prepare)
    mocker.patch.object(variants, "preview", return_value=b"clip")
    assert [v.id for v in variants.find_variants("us", 123, on_progress=progress)] == ["album"]
    assert [call.args[0].result_id for call in downloads.call_args_list] == ["blocked", "album"]
    inspect.assert_not_called()


def test_album_match_finishes_while_primary_download_is_stalled(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    stalled, album = [SimpleNamespace(result_id=k, explicit=False, duration=180,
                                      name="Song", author="Artist") for k in ("stalled", "album")]
    release, started = Event(), Event()
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="apple")])
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants.audio, "features", return_value=b"fingerprint")
    mocker.patch.object(variants, "preview", return_value=b"clip")

    def pages(refs, *, cache, primary_only=False, deep=False, audio_check=False):
        assert not deep
        yield [stalled] if primary_only else [stalled, album]

    def match(item, song, reference):
        if item is stalled:
            started.set()
            assert release.wait(5), "The backup waited for the stalled primary download"
            return None
        assert started.is_set() and not release.is_set()
        return ({}, b"data"), True

    mocker.patch.object(variants, "candidate_batches", side_effect=pages)
    mocker.patch.object(variants, "direct_match", side_effect=match)
    mocker.patch.object(variants, "prepare", return_value=variants.Variant(
        "album", "Song", "Artist", "audio", b"clip", b"full"))
    try:
        assert [v.id for v in variants.find_variants("us", 123)] == ["album"]
        assert not release.is_set()
    finally:
        release.set()


@pytest.mark.parametrize("ordinary", [1, 2])
def test_player_unavailable_is_a_last_resort_across_all_pages(mocker, ordinary):
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=str(i), explicit=False, duration=180)
            for i in range(ordinary + 1)]
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview=None)])
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(
        variants, "candidate_batches",
        side_effect=lambda refs, *, deep=False, cache, primary_only=False:
            [] if primary_only else [hits[1:]] if deep else [hits[:1]],
    )
    mocker.patch.object(variants, "inspect", side_effect=lambda client, item, refs: {
        "flags": ["player", "source"] if item.result_id == "0" else ["source"]
    })
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants.audio, "features", return_value="fingerprint")
    download = mocker.patch.object(variants, "prepare", side_effect=lambda item, *_: variants.Variant(
        item.result_id, "song", "artist", "audio", b"clip", item.result_id.encode()
    ))
    actual = variants.find_variants("us", 123)
    assert [v.id for v in actual] == (["1", "0"] if ordinary == 1 else ["1", "2"])
    attempts = [call.args[0].result_id for call in download.call_args_list]
    if ordinary == 1:
        assert attempts == ["1", "0"]
    else:
        assert "0" not in attempts


def test_failed_second_transfer_does_not_block_next_attempt(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=i, explicit=False, duration=180) for i in range(3)]
    next_started = Event()

    def prepare(item, *_):
        if item.result_id == 0:
            assert next_started.wait(3)
        elif item.result_id == 1:
            return None
        else:
            next_started.set()
        return variants.Variant(str(item.result_id), "song", "artist", "metadata",
                                b"clip", bytes([item.result_id]))

    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview=None)])
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(variants, "candidate_batches", return_value=[hits])
    mocker.patch.object(variants, "inspect", return_value={"flags": []})
    mocker.patch.object(variants, "prepare", side_effect=prepare)
    assert [v.id for v in variants.find_variants("us", 123)] == ["0", "2"]


def test_first_page_downloads_together_and_publishes_before_slow_candidate(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=key, name="Song", author="Artist",
                            verified=(key == "slow"), explicit=False, duration=180)
            for key in ("slow", "wrong", "fast")]
    started, published = Event(), Event()
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="apple")])
    mocker.patch.object(variants, "WebSearch")
    pages = mocker.patch.object(variants, "candidate_batches", return_value=[hits])
    inspect = mocker.patch.object(variants, "inspect")

    def download(url, **opts):
        key = url.split("=")[-1]
        if key == "slow":
            started.set()
            assert published.wait(3)
        else:
            assert started.wait(3)
        return {"id": key, "duration": 180}, key.encode()

    def progress(stage, item):
        if stage == "first_ready":
            assert item.id == "fast" and item.confidence == "audio"
            published.set()

    mocker.patch.object(variants.audio, "youtube_audio", side_effect=download)
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants.audio, "features", side_effect=lambda data: data[:1] * 8999)
    mocker.patch.object(variants.audio, "compare", side_effect=lambda fp, data: {"match": not data.startswith(b"w")})
    encode = mocker.patch.object(variants, "encode_mp3", side_effect=lambda data: data)
    mocker.patch.object(variants, "MP3", return_value=SimpleNamespace(info=SimpleNamespace(length=180)))
    mocker.patch.object(variants, "preview", return_value=b"clip")
    assert [v.id for v in variants.find_variants("us", 123, on_progress=progress)] == ["fast"]
    assert pages.call_count == 1 and pages.call_args.kwargs["primary_only"]
    assert [call.args[0] for call in encode.call_args_list] == [b"fast"]
    inspect.assert_not_called()


def test_missing_apple_audio_reuses_download_for_metadata_fallback(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    hit = SimpleNamespace(result_id="one", name="Song", author="Artist", verified=True,
                          explicit=False, duration=180)
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="unavailable")])
    mocker.patch.object(variants, "candidate_batches", return_value=[[hit]])
    mocker.patch.object(variants, "WebSearch")
    inspect = mocker.patch.object(variants, "inspect", return_value={"flags": []})
    source = mocker.patch.object(variants.audio, "youtube_audio",
                                 return_value=({"id": "one", "duration": 180}, b"data"))
    mocker.patch.object(variants.audio, "read_audio", side_effect=OSError("Apple unavailable"))
    mocker.patch.object(variants, "encode_mp3", return_value=b"mp3")
    mocker.patch.object(variants, "MP3", return_value=SimpleNamespace(info=SimpleNamespace(length=180)))
    mocker.patch.object(variants, "preview", return_value=b"clip")
    item, = variants.find_variants("us", 123)
    assert (item.id, item.confidence) == ("one", "metadata")
    inspect.assert_called_once()
    source.assert_called_once()


def test_preview_publishes_before_encode_and_is_retracted_if_encode_fails(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=k, name="Song", author="Artist",
                            explicit=False, duration=180, verified=k == "a") for k in ("a", "b")]
    early, retracted = Event(), Event()
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="apple")])
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(variants, "candidate_batches", return_value=[hits])
    mocker.patch.object(variants.audio, "features", return_value=b"apple")
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants, "preview", side_effect=lambda data, duration: data + b"-clip")

    def match(result, song, reference):
        if result.result_id == "b":
            assert early.wait(3)
        return ({}, result.result_id.encode()), True

    def prepare(result, evidence, song, reference):
        if result.result_id == "a":
            assert early.wait(3)
            return None
        assert retracted.wait(3)
        return variants.Variant("b", "Song", "Artist", "audio", evidence["clip"], b"full")

    def progress(stage, item):
        if stage == "preview_ready" and item.id == "a":
            assert item.clip == b"a-clip" and not item.download_ready
            early.set()
        if stage == "preparing" and early.is_set():
            retracted.set()
        if stage == "first_ready":
            assert item.id == "b" and item.clip == b"b-clip" and item.download_ready

    mocker.patch.object(variants, "direct_match", side_effect=match)
    mocker.patch.object(variants, "prepare", side_effect=prepare)
    assert [v.id for v in variants.find_variants("us", 123, on_progress=progress)] == ["b"]
    assert retracted.is_set()


def test_primary_consumes_available_unique_hits_up_to_ten_before_extra_queries(mocker):
    song = SimpleNamespace(explicit=False, duration=180)
    hits = [SimpleNamespace(result_id=str(i), explicit=False, duration=180) for i in range(14)]
    mocker.patch.object(variants.apple, "recordings",
                        return_value=[SimpleNamespace(song=song, preview="apple")])
    pages = mocker.patch.object(variants, "candidate_batches", return_value=[hits[:12], hits[12:]])
    mocker.patch.object(variants.audio, "read_audio", return_value=b"apple")
    mocker.patch.object(variants.audio, "features", return_value=b"features")
    inspect = mocker.patch.object(variants, "inspect")
    downloads = mocker.patch.object(variants, "direct_match", return_value=None)
    assert variants.find_variants("us", 123) == []
    assert len({call.args[0].result_id for call in downloads.call_args_list}) == 10
    pages.assert_called_once()
    inspect.assert_not_called()
