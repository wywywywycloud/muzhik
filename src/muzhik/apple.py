"""Public Apple catalogue search and recording lookup."""

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

import requests
from spotdl.types.song import Song


@dataclass
class Recording:
    song: Song
    preview: str | None


def track_id(value: str, country: str | None = None) -> tuple[str, str]:
    if value.isascii() and value.isdigit():
        return value, country or "us"
    url = urlparse(value)
    parts = url.path.strip("/").split("/")
    if url.scheme == "https" and url.hostname == "music.apple.com" and len(parts) >= 3:
        item = parse_qs(url.query).get("i", [""])[0]
        if parts[1] == "song":
            item = parts[-1]
        if item.isascii() and item.isdigit() and re.fullmatch("[a-z]{2}", parts[0]):
            return item, country or parts[0]
    raise ValueError("Укажите числовой Apple ID или ссылку Apple Music на трек.")


def query(endpoint, **params):
    response = requests.get(
        f"https://itunes.apple.com/{endpoint}", params=params, timeout=15
    )
    response.raise_for_status()
    return response.json()["results"]


def search(term, country, limit):
    return [
        {
            "id": row["trackId"],
            "title": row["trackName"],
            "artist": row["artistName"],
            "url": row["trackViewUrl"],
        }
        for row in query(
            "search", term=term, country=country, entity="song", limit=limit
        )
        if row.get("kind") == "song"
    ]


def recordings(item, country):
    refs = []
    # iTunes exposes English and Japanese localized metadata for the same track ID.
    languages = ["en_us", "ja_jp"] if country == "jp" else ["en_us"]
    for language in languages:
        try:
            rows = query("lookup", id=item, country=country, lang=language)
        except requests.RequestException:
            if refs:
                break
            raise
        for row in rows:
            if str(row.get("trackId")) != item or row.get("kind") != "song":
                continue
            artist = row["artistName"]
            # Keep the full credit as an alias for bands with '&' in their name.
            names = re.split(r", | & ", artist)
            for credits in [names, [artist]] if len(names) > 1 else [names]:
                explicit = {
                    "explicit": True,
                    "cleaned": False,
                    "notExplicit": False,
                }.get(row.get("trackExplicitness"))
                song = Song.from_missing_data(
                    song_id=item,
                    name=row["trackName"],
                    artists=credits,
                    artist=credits[0],
                    duration=row["trackTimeMillis"] / 1000,
                    album_name=row.get("collectionName") or "",
                    explicit=explicit,
                )
                if not any(
                    r.song.name == song.name and r.song.artists == credits for r in refs
                ):
                    refs.append(Recording(song, row.get("previewUrl")))
    if not refs:
        raise ValueError(f"Apple Music не вернул трек {item} для региона {country}.")
    return refs
