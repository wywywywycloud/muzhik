"""Replay identical Apple and YouTube search responses through the web matcher."""

import pytest
from requests.exceptions import Timeout
from ytmusicapi import YTMusic

from muzhik.web import variants


def test_soundtrack_guest_credits_reach_audio_verification_only(mocker):
    from muzhik.apple import Recording, Song
    from muzhik.web.search import WebSearch, candidate_batches

    title = "Flower In A Hurricane [From GTAVI: Original Score]"
    song = Song.from_missing_data(song_id="6819802968", name=title, artist="Justice",
                                  artists=["Justice", "Tame Impala", "SZA", "King Gizzard",
                                           "The Lizard Wizard"], duration=225, album_name=title)
    row = hit("official", title=title + " (mit King Gizzard & the Lizard Wizard)", artist="Justice")
    row.update(duration="3:45", artists=[{"name": n} for n in
               ("Justice", "Tame Impala", "SZA", "Grand Theft Auto VI")])
    rows = [row, dict(row, videoId="cover", artists=[{"name": "Other artist"}]),
            dict(row, videoId="alternate", title=title + " (Live)")]
    provider = WebSearch.__new__(WebSearch)
    parsed = provider.parse_results(title, rows)
    mocker.patch("muzhik.web.search.fetch", return_value=(parsed, len(rows)))
    refs = [Recording(song, "preview")]
    assert list(candidate_batches(refs)) == []
    assert [r.result_id for batch in candidate_batches(refs, audio_check=True)
            for r in batch] == ["official"]


def hit(video, *, title="Boston", artist="STELLA LEFTY", kind="song", explicit=False):
    return dict(
        videoId=video, title=title, artists=[{"name": artist}], duration="2:51",
        resultType=kind, isExplicit=explicit,
    )


@pytest.mark.parametrize(
    "case,expected",
    [
        ("catalogue_then_video", ["catalog", "official"]),
        ("duplicate_audio", ["catalog"]),
        ("lyrics_only", ["lyrics"]),
        ("album_only", ["album"]),
        ("partial_timeout", ["official"]),
        ("blocked_media_then_lyrics", ["lyrics"]),
        ("album_catalog_before_unverified", ["album", "lyric-a"]),
        ("larger_page_fallback", ["catalog"]),
        ("localized_full_artist", ["jp"]),
        ("wrong_version_only", []),
    ],
)
def test_ranked_uploads_from_replayed_catalogues(case, expected, mocker, tmp_path):
    regional = case == "localized_full_artist"
    region = "jp" if regional else "us"
    artist = "Echo & Light" if regional else "STELLA LEFTY"

    def apple_lookup(endpoint, *, id, country, lang):
        assert endpoint == "lookup" and id == "123" and country == region
        title = "冬の朝" if lang == "ja_jp" else "Boston"
        return [
            dict(
                trackId=123, kind="song", artistName=artist, trackName=title,
                trackTimeMillis=171000, trackExplicitness="notExplicit",
                collectionName="Debut Album",
            )
        ]

    official = hit("official", title="STELLA LEFTY - Boston (Official Video)", kind="video")
    wrong = hit("wrong", title="Boston (Live)")

    def youtube_search(query, *, filter, **options):
        q = query.casefold()
        if regional:
            if filter == "songs" and "冬の朝" in q and "echo & light" in q:
                return [hit("jp", title="冬の朝", artist=artist)]
            return []
        if case in ("catalogue_then_video", "duplicate_audio"):
            if filter == "songs":
                return [wrong, hit("catalog"), hit("explicit", explicit=True)]
            return [hit("catalog", kind="video"), official]
        if case == "blocked_media_then_lyrics" and filter == "songs":
            return [hit("blocked-a"), hit("blocked-b")]
        if case == "larger_page_fallback":
            if filter == "songs" and " - " in q:
                page = [hit(str(i), title="Boston (Live)") for i in range(15)]
                return (page + [hit("catalog")])[:options["limit"]]
            return []
        if case == "album_catalog_before_unverified":
            if filter == "songs" and "debut album" in q:
                return [hit("album")]
            if filter == "videos":
                return [
                    hit(video, title="STELLA LEFTY - Boston (Lyrics)", kind="video", artist="Lyric Club")
                    for video in ("lyric-a", "lyric-b")
                ]
            return []
        if case in ("lyrics_only", "blocked_media_then_lyrics") and "lyrics" in q and filter == "videos":
            return [hit("lyrics", kind="video", title="STELLA LEFTY - Boston (Lyrics)",
                        artist="Lyric Club")]
        if case == "album_only" and "debut album" in q and filter == "songs":
            return [hit("album")]
        if case == "partial_timeout":
            if filter == "songs" and q == "stella lefty boston":
                raise Timeout("alternate catalogue search timed out")
            if filter == "videos":
                return [official]
        if case == "wrong_version_only":
            return [wrong, hit("wrong-explicit", explicit=True)]
        return []

    mocker.patch.object(variants.apple, "query", side_effect=apple_lookup)
    mocker.patch("muzhik._spotdl.base.get_temp_path", return_value=tmp_path)
    mocker.patch.object(YTMusic, "__init__", return_value=None)
    mocker.patch.object(YTMusic, "search", side_effect=youtube_search)
    def check_metadata(client, result, refs):
        return {"flags": ["source"] if result.result_id.startswith("lyric-") else []}

    mocker.patch.object(variants, "inspect", side_effect=check_metadata)

    def ready(r, *_):
        if r.result_id.startswith("blocked"):
            return None
        contents = b"same" if case == "duplicate_audio" else r.result_id.encode()
        return variants.Variant(r.result_id, r.name, r.author, "metadata", b"clip", contents)

    make = mocker.patch.object(variants, "prepare", side_effect=ready)
    assert [v.id for v in variants.find_variants(region, 123)] == expected
    tried = [call.args[0].result_id for call in make.call_args_list]
    assert len(tried) == len(set(tried))
    assert not {"wrong", "explicit", "wrong-explicit"}.intersection(tried)
