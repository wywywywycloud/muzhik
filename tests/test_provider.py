from dataclasses import replace

import pytest
from requests.exceptions import Timeout
from spotdl.types.result import Result
from spotdl.types.song import Song

from muzhik._spotdl.ytmusic import YouTubeMusic, matches_recording


@pytest.fixture(autouse=True)
def offline_provider(mocker, tmp_path):
    mocker.patch.object(YouTubeMusic, "_create_client")
    mocker.patch("muzhik._spotdl.base.get_temp_path", return_value=tmp_path)


def recording(name="Boston", artist="STELLA LEFTY"):
    song = Song.from_missing_data(
        name=name,
        artist=artist,
        artists=[artist],
        duration=171,
        album_name=f"{name} - Single",
    )
    result = Result(
        source="YouTubeMusic",
        url="catalog",
        verified=True,
        name=name,
        duration=171,
        author=artist,
        artists=(artist,),
        result_id="catalog",
    )
    return song, result


@pytest.mark.parametrize(
    "title,channel,duration,accepted",
    [
        ("STELLA LEFTY – Boston", "Jimmy Kimmel Live", 171, False),
        ("Boston", "karaoke SESH", 171, False),
        ("Boston (Live Lounge)", "STELLA LEFTY", 171, False),
        ("STELLA LEFTY – Boston (J.VonMix)", "J Von", 171, False),
        ("STELLA LEFTY – Boston (Official Video)", "Someone Else", 171, False),
        ("STELLA LEFTY – Boston (Official Video)", "StellaLeftyVEVO", 171, True),
        ("STELLA LEFTY – Boston (Lyrics)", "Sunset Sounds", 176, True),
        ("STELLA LEFTY – Boston (Lyrics)", "Sunset Sounds", 177, False),
        ("Boston (Lyrics)", "Sunset Sounds", 171, False),
    ],
)
def test_video_recording(title, channel, duration, accepted):
    song, result = recording()
    video = replace(
        result, verified=False, name=title, author=channel, duration=duration
    )
    assert matches_recording(song, video) is accepted


def test_requested_live_recording():
    song, result = recording("Boston (Live)")
    assert matches_recording(song, replace(result, verified=False))
    assert not matches_recording(song, replace(result, name="Boston"))


def test_search_retries_catalog_before_video(mocker):
    provider = YouTubeMusic()
    song, result = recording()
    song.isrc = "GB2LD2210007"
    catalog = replace(result, album="The Full Album")
    search = mocker.patch.object(
        provider,
        "get_results",
        side_effect=[[replace(result, name="Boston (Karaoke)")], [], [catalog]],
    )
    assert provider.search(song, only_verified=True) == catalog.url
    assert [(c.args[0], c.kwargs.get("filter")) for c in search.call_args_list] == [
        (song.isrc, None),
        ("stella lefty - boston", "songs"),
        ("stella lefty boston", "songs"),
    ]


def test_search_skips_videos_with_wrong_version_and_retries_lyrics(mocker):
    provider = YouTubeMusic()
    song, result = recording()
    wrong = replace(result, verified=False, author="Jimmy Kimmel Live", url="live")
    lyrics = replace(
        result,
        verified=False,
        name="STELLA LEFTY – Boston (Lyrics)",
        author="Sunset Sounds",
        artists=("Sunset Sounds",),
        url="lyrics",
    )
    search = mocker.patch.object(
        provider, "get_results", side_effect=[[], [], [wrong], [lyrics]]
    )
    assert provider.search(song) == "lyrics"
    assert search.call_args.args[0] == "stella lefty - boston lyrics"


def test_unfiltered_search_keeps_first_result(mocker):
    provider = YouTubeMusic(filter_results=False)
    song, result = recording()
    search = mocker.patch.object(
        provider, "get_results", return_value=[replace(result, name="Boston (Karaoke)")]
    )
    assert provider.search(song) == result.url
    search.assert_called_once()


def test_catalog_retry_timeout_still_tries_video(mocker):
    provider = YouTubeMusic()
    song, result = recording()
    video = replace(result, verified=False, url="video")
    mocker.patch.object(provider, "get_results", side_effect=[[], Timeout(), [video]])
    assert provider.search(song) == video.url
