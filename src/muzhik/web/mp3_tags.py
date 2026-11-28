"""Apple catalogue metadata for downloaded MP3s."""

from io import BytesIO
import re
from urllib.parse import urlsplit

import requests
from mutagen.id3 import (
    APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TXXX,
)


def cover(url):
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not (parts.hostname or "").endswith(".mzstatic.com"):
        raise ValueError("Unrecognized Apple artwork URL")
    large = re.sub(r"/\d+x\d+(?=bb\.)", "/600x600", url)
    for candidate in dict.fromkeys((large, url)):
        try:
            with requests.get(candidate, stream=True, timeout=(4, 8)) as response:
                response.raise_for_status()
                data = bytearray()
                for block in response.iter_content(65536):
                    data.extend(block)
                    if len(data) > 5_000_000:
                        raise ValueError("Artwork exceeds 5 MB")
                if data.startswith(b"\xff\xd8\xff"):
                    return APIC(mime="image/jpeg", type=3, data=bytes(data))
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return APIC(mime="image/png", type=3, data=bytes(data))
                raise ValueError("Apple artwork is not a JPEG or PNG")
        except (requests.RequestException, ValueError):
            if candidate == url:
                raise


def catalogue_tags(row, region, track_id):
    tags = ID3()
    tags.add(TXXX(encoding=1, desc="Apple Music Track", text=f"{region}/{track_id}"))
    for frame, value in (
        (TIT2, row["trackName"]), (TPE1, row["artistName"]),
        (TALB, row.get("collectionName")), (TPE2, row.get("collectionArtistName")),
        (TCON, row.get("primaryGenreName")), (TDRC, (row.get("releaseDate") or "")[:10]),
    ):
        if value:
            tags.add(frame(encoding=1, text=value))
    for frame, prefix in ((TRCK, "track"), (TPOS, "disc")):
        number, total = row.get(prefix + "Number"), row.get(prefix + "Count")
        if number:
            tags.add(frame(encoding=1, text=f"{number}/{total}" if total else str(number)))
    artwork = row.get("artworkUrl100") or row.get("artworkUrl60") or row.get("artworkUrl30")
    picture = cover(artwork)
    if picture is not None:
        tags.add(picture)
        tags.add(TXXX(encoding=1, desc="Apple Music Artwork", text=artwork))
    tags.update_to_v23()
    return tags


def tagged_mp3(data, tags):
    stream = BytesIO(data)
    tags.save(stream, v2_version=3)
    return stream.getvalue()


def track_details(data, region, track_id):
    try:
        tags = ID3(BytesIO(data))
    except ID3NoHeaderError:
        return None
    if str(tags.get("TXXX:Apple Music Track", "")) != f"{region}/{track_id}":
        return None
    artist, title = str(tags["TPE1"]), str(tags["TIT2"])
    return dict(id=track_id, region=region, artist=artist, title=title,
                album=str(tags.get("TALB", "")), artwork=str(tags.get("TXXX:Apple Music Artwork", "")))


def download_filename(track):
    artist, title = track["artist"], track["title"]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", f"{artist} - {title}")
    # Keep the full text in the tags even when the filesystem needs a shorter name.
    name = " ".join(name.split()).encode("utf-8")[:240].decode("utf-8", "ignore").strip(" .")
    return f"{name}.mp3"


def file_name(data, region, track_id):
    track = track_details(data, region, track_id)
    return download_filename(track) if track else None
