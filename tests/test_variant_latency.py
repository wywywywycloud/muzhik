from collections import namedtuple
from threading import Event
from types import SimpleNamespace
from requests.exceptions import Timeout

from muzhik.web import variants
from muzhik.web import search


def test_primary_queries_overlap_and_slow_video_does_not_block_catalogue(mocker):
    song = SimpleNamespace(name="Song", artists=["Artist"], artist="Artist", album_name="Album")
    hit = namedtuple("Hit", "result_id verified")("catalog", True)
    video_started, release_video = Event(), Event()
    calls = []

    def fetch(query, kind, limit):
        calls.append(kind)
        if kind == "videos":
            video_started.set()
            assert release_video.wait(3)
            return [], 0
        assert video_started.wait(3), "primary queries ran sequentially"
        return [hit], 1

    mocker.patch.object(search, "fetch", side_effect=fetch)
    mocker.patch.object(search, "matches_recording", return_value=True)
    mocker.patch.object(search, "order_results", side_effect=lambda rows, _: dict.fromkeys(rows, 100))
    batches = search.candidate_batches([SimpleNamespace(song=song)])
    try:
        assert next(batches) == [hit]
    finally:
        release_video.set()
        batches.close()
    assert sorted(calls) == ["songs", "videos"]


def test_first_ready_while_lower_ranked_metadata_is_pending(mocker):
    song = SimpleNamespace(artist="Artist", name="Song", explicit=False, duration=100)
    mocker.patch.object(
        variants.apple, "recordings", return_value=[SimpleNamespace(song=song, preview=None)]
    )
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(variants, "candidate_batches", return_value=[[
        SimpleNamespace(result_id=i, explicit=False, duration=100) for i in range(3)
    ]])
    published = Event()
    stages = []

    def inspect(client, candidate, refs):
        if candidate.result_id == 2:
            assert published.wait(3), "slow metadata delayed the first playable upload"
        return {"flags": ["source"] if candidate.result_id == 0 else []}

    def progress(stage, first):
        stages.append(stage)
        if stage == "first_ready":
            assert first.id == 1
            published.set()

    mocker.patch.object(variants, "inspect", side_effect=inspect)
    make = mocker.patch.object(
        variants,
        "prepare",
        side_effect=lambda r, *_: variants.Variant(
            r.result_id, "Song", "Artist", "metadata", b"clip", bytes([r.result_id])
        ),
    )
    result = variants.find_variants("us", 123, on_progress=progress)
    assert stages == ["checking", "preparing", "first_ready"]
    assert [v.id for v in result] == [1, 2]
    assert make.call_count == 2


def test_youtube_download_can_start_while_apple_preview_is_pending(mocker):
    song = SimpleNamespace(artist="Artist", name="Song", explicit=False, duration=100)
    mocker.patch.object(
        variants.apple,
        "recordings",
        return_value=[SimpleNamespace(song=song, preview="apple-preview")],
    )
    mocker.patch.object(variants, "WebSearch")
    candidate = SimpleNamespace(result_id="other", explicit=False, duration=100)
    mocker.patch.object(variants, "candidate_batches", return_value=[[candidate]])
    mocker.patch.object(variants, "inspect", return_value={"flags": ["source"]})
    started = Event()

    def read_preview(url):
        assert started.wait(3), "preview blocked the YouTube download"
        return b"apple"

    def download(url, *, single_attempt):
        assert single_attempt
        started.set()
        return {"id": "other", "duration": 100}, b"youtube"

    mocker.patch.object(variants.audio, "read_audio", side_effect=read_preview)
    mocker.patch.object(variants.audio, "youtube_audio", side_effect=download)
    # Feature frames have a 20 ms hop; decoded media duration must match Apple.
    recording = bytes(4999)
    mocker.patch.object(variants.audio, "features", side_effect=lambda data: recording if data == b"youtube" else data)
    compare = mocker.patch.object(variants.audio, "compare", return_value={"match": False})
    assert variants.find_variants("us", 123) == []
    compare.assert_called_once_with(b"apple", recording)


def test_two_playable_normal_candidates_skip_deep_pages(mocker):
    song = SimpleNamespace(explicit=False, duration=100)
    mocker.patch.object(variants.apple, "recordings", return_value=[SimpleNamespace(song=song, preview=None)])
    mocker.patch.object(variants, "WebSearch")
    candidates = [SimpleNamespace(result_id=str(i), explicit=False, duration=100) for i in range(2)]
    pages = mocker.patch.object(variants, "candidate_batches", return_value=[candidates])
    mocker.patch.object(variants, "inspect", return_value={"flags": ["source"]})
    mocker.patch.object(variants, "prepare", side_effect=lambda r, *_: variants.Variant(
        r.result_id, "Song", "Artist", "audio", b"clip", r.result_id.encode()
    ))
    assert len(variants.find_variants("us", 123)) == 2
    assert [call.kwargs["deep"] for call in pages.call_args_list] == [False]


def test_lookup_checks_at_most_ten_unique_credible_candidates(mocker):
    song = SimpleNamespace(explicit=False, duration=100)
    mocker.patch.object(variants.apple, "recordings", return_value=[SimpleNamespace(song=song, preview=None)])
    mocker.patch.object(variants, "WebSearch")
    candidates = [SimpleNamespace(result_id=i, explicit=False, duration=100) for i in range(30)]
    batches = [candidates[i:i + 3] for i in range(0, len(candidates), 3)]
    mocker.patch.object(variants, "candidate_batches", return_value=batches)
    inspect = mocker.patch.object(variants, "inspect", return_value={"flags": ["source"]})
    prepare = mocker.patch.object(variants, "prepare", return_value=None)
    assert variants.find_variants("us", 123) == []
    assert inspect.call_count == prepare.call_count == 10
    assert len({call.args[1].result_id for call in inspect.call_args_list}) == 10


def test_fourth_normal_upload_survives_deep_search_outage(mocker):
    song = SimpleNamespace(explicit=False, duration=100)
    mocker.patch.object(variants.apple, "recordings", return_value=[SimpleNamespace(song=song, preview=None)])
    mocker.patch.object(variants, "WebSearch")
    candidates = [SimpleNamespace(result_id=str(i), explicit=False, duration=100) for i in range(4)]

    def pages(refs, *, deep, cache):
        if deep:
            raise Timeout("deep search unavailable")
        yield candidates

    mocker.patch.object(variants, "candidate_batches", side_effect=pages)
    mocker.patch.object(variants, "inspect", return_value={"flags": []})
    found = variants.Variant("3", "Song", "Artist", "metadata", b"clip", b"full")
    mocker.patch.object(variants, "prepare", side_effect=lambda r, *_: found if r.result_id == "3" else None)
    assert variants.find_variants("us", 123) == [found]
