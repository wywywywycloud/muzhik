from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

from mutagen.id3 import ID3
import requests

from muzhik.web import mp3_tags, variants


def test_background_selection_publishes_apple_tags_and_art_before_download(mocker):
    row = dict(trackName="Песня: Live", artistName="Группа & Artist", collectionName="Альбом",
               trackNumber=2, trackCount=11, discNumber=1, discCount=2,
               releaseDate="2024-04-17T12:00:00Z", primaryGenreName="Pop",
               artworkUrl100="https://is1-ssl.mzstatic.com/cover/100x100bb.jpg")
    cover = b"\xff\xd8\xffcover"
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [cover]
    get = mocker.patch.object(mp3_tags.requests, "get", side_effect=[
        requests.HTTPError("600px unavailable"), response])
    hit = SimpleNamespace(result_id="yt", explicit=False, duration=100)
    song = SimpleNamespace(explicit=False, duration=100)
    mocker.patch.object(variants.apple, "recordings", return_value=[
        SimpleNamespace(song=song, preview=None, catalogue=row)])
    mocker.patch.object(variants, "WebSearch")
    mocker.patch.object(variants, "candidate_batches", return_value=[[hit]])
    mocker.patch.object(variants, "inspect", return_value={"flags": []})
    mocker.patch.object(variants, "prepare", return_value=variants.Variant(
        "yt", "wrong (Lyrics)", "YT Channel", "metadata", b"clip", b"original audio"))
    published = []
    variants.find_variants("us", 123, on_progress=lambda stage, v: published.append(v) if v else None)
    full = published[0].full
    tags = ID3(BytesIO(full))
    assert (str(tags["TIT2"]), str(tags["TPE1"]), str(tags["TALB"])) == (
        row["trackName"], row["artistName"], row["collectionName"])
    assert (str(tags["TRCK"]), str(tags["TPOS"]), str(tags["TDRC"])) == ("2/11", "1/2", "2024-04-17")
    assert tags.getall("APIC")[0].data == cover
    assert full[tags.size:] == b"original audio"
    assert mp3_tags.file_name(full, "us", 123) == "Группа & Artist - Песня Live.mp3"
    assert [call.args[0].split("/")[-1] for call in get.call_args_list] == ["600x600bb.jpg", "100x100bb.jpg"]
