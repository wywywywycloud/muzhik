from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from muzhik import apple, audio, matcher


def test_album_link_uses_song_id():
    assert apple.track_id("https://music.apple.com/jp/album/test/123?i=456") == (
        "456",
        "jp",
    )
    with pytest.raises(ValueError):
        apple.track_id("https://music.apple.com/jp/album/test/123")


def test_localized_lookup_uses_same_id(mocker):
    row = dict(
        trackId=456,
        trackName="Happy End",
        kind="song",
        artistName="back number",
        trackTimeMillis=314000,
        trackExplicitness="notExplicit",
        collectionName="Album",
    )
    mocker.patch.object(
        apple,
        "query",
        side_effect=[
            [row],
            [
                dict(row, trackName="ハッピーエンド"),
                dict(row, trackId=123, trackName="Other"),
            ],
        ],
    )
    refs = apple.recordings("456", "jp")
    assert [r.song.name for r in refs] == ["Happy End", "ハッピーエンド"]


def test_fingerprint_offsets_and_negative_control():
    rng = np.random.default_rng(42)
    preview = rng.normal(size=(1500, 32)).astype("float32")
    other = rng.normal(size=(1800, 32)).astype("float32")
    result = audio.compare(preview, np.vstack((other[:250], preview * 0.8)))
    assert result["match"] and result["offsets"] == [5.0, 5.0]
    assert not audio.compare(preview, other)["match"]
    assert not audio.compare(
        preview, np.vstack((preview[:750], other[:200], preview[750:]))
    )["match"]


@pytest.mark.parametrize(
    "uploader,handle,expected",
    [
        ("HarryStylesVEVO", "@HarryStylesVEVO", "metadata"),
        ("BBCRadio1VEVO", "@BBCRadio1VEVO", "review"),
    ],
)
def test_real_uploader_decides(mocker, uploader, handle, expected):
    ref = apple.Recording(
        SimpleNamespace(
            name="American Girls",
            artists=["Harry Styles"],
            explicit=False,
            duration=213,
        ),
        None,
    )
    provider = Mock()
    provider.candidates.return_value = [
        SimpleNamespace(result_id="example", explicit=False)
    ]
    provider.client.get_song.return_value = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "musicVideoType": "MUSIC_VIDEO_TYPE_OMV",
            "lengthSeconds": "213",
            "channelId": "channel",
            "author": "Harry Styles",
        },
    }
    response = mocker.patch.object(matcher.requests, "get").return_value
    response.json.return_value = {
        "author_name": uploader,
        "author_url": "https://www.youtube.com/" + handle,
        "title": "Harry Styles - American Girls (Official Video)",
    }
    assert matcher.resolve([ref], provider=provider)["status"] == expected


@pytest.mark.parametrize(
    "flags,expected", [(["source"], "audio"), (["source", "explicit"], "review")]
)
def test_audio_fallback_respects_hard_conflicts(mocker, flags, expected):
    ref = apple.Recording(Mock(), "preview")
    provider = Mock()
    provider.candidates.return_value = [SimpleNamespace(result_id="example")]
    mocker.patch.object(
        matcher, "inspect", return_value={"url": "test", "flags": flags}
    )
    mocker.patch.object(audio, "read_audio")
    mocker.patch.object(audio, "features")
    fetch = mocker.patch.object(audio, "youtube_features")
    mocker.patch.object(audio, "compare", return_value={"match": True})
    assert matcher.resolve([ref], provider=provider)["status"] == expected
    assert fetch.call_count == int(expected == "audio")
