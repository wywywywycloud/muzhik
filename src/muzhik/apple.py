"""Public Apple catalogue search and recording lookup."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
from threading import Event, Lock
from time import monotonic
from urllib.parse import parse_qs, urlparse

import requests
from spotdl.types.song import Song


@dataclass
class Recording:
    song: Song
    preview: str | None
    catalogue: dict | None = None


# Only Apple-supplied catalogue rows are shared. HTML cards lack the preview URL.
_cached_rows = OrderedDict()
_pending = {}
_cache_lock = Lock()
_prefetch_pool = ThreadPoolExecutor(1, thread_name_prefix="muzhik-apple")


def _cached(key):
    entry = _cached_rows.get(key)
    if entry is not None:
        expires, row = entry
        if expires > monotonic():
            _cached_rows.move_to_end(key)
            return row
        del _cached_rows[key]
    return None


def _remember(rows, country):
    with _cache_lock:
        for row in rows:
            duration = row.get("trackTimeMillis")
            if (
                row.get("kind") != "song"
                or not all(row.get(k) for k in ("trackName", "artistName", "trackId", "previewUrl", "collectionName"))
                or row.get("trackExplicitness") not in ("notExplicit", "explicit", "cleaned")
                or not isinstance(duration, (int, float)) or duration <= 0
            ):
                continue
            key = country, "en_us", str(row["trackId"])
            _cached_rows[key] = monotonic() + 300, row
            _cached_rows.move_to_end(key)
        while len(_cached_rows) > 512:
            _cached_rows.popitem(last=False)


def prefetch_visible(country, ids):
    """Warm a single batch of visible songs without queueing obsolete searches."""
    ids = list(dict.fromkeys(str(item) for item in ids if str(item).isascii() and str(item).isdigit()))[:12]
    with _cache_lock:
        if _pending:
            return
        missing = [item for item in ids if _cached((country, "en_us", item)) is None]
        if not missing:
            return
        ready = Event()
        for item in missing:
            _pending[country, "en_us", item] = ready

    def fetch():
        try:
            rows = query("lookup", id=",".join(missing), country=country, lang="en_us")
            _remember(rows, country)
        except (requests.RequestException, ValueError, KeyError):
            pass  # Opening a track still performs the ordinary lookup.
        finally:
            with _cache_lock:
                for item in missing:
                    _pending.pop((country, "en_us", item), None)
                ready.set()

    _prefetch_pool.submit(fetch)


def _lookup(item, country, language):
    key = country, language, item
    with _cache_lock:
        row = _cached(key)
        pending = _pending.get(key)
    # An immediate click can meet a batch that is already about to complete.
    # A slow batch should not hold the interactive request for its network timeout.
    if row is None and pending and pending.wait(0.15):
        with _cache_lock:
            row = _cached(key)
    if row is not None:
        return [row]
    return query("lookup", id=item, country=country, lang=language)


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


def query(endpoint, *, timeout=15, **params):
    response = requests.get(
        f"https://itunes.apple.com/{endpoint}", params=params, timeout=timeout
    )
    response.raise_for_status()
    return response.json()["results"]


def search(term, country, limit, *, timeout=15):
    rows = query("search", term=term, country=country, entity="song", limit=limit, timeout=timeout)
    if country == "us":
        _remember(rows, country)
    return [
        {
            "id": row["trackId"],
            "title": row["trackName"],
            "artist": row["artistName"],
            "url": row["trackViewUrl"],
        }
        for row in rows
        if row.get("kind") == "song"
    ]


def recordings(item, country):
    refs = []
    # iTunes exposes English and Japanese localized metadata for the same track ID.
    languages = ["en_us", "ja_jp"] if country == "jp" else ["en_us"]
    for language in languages:
        try:
            rows = _lookup(item, country, language)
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
                    refs.append(Recording(song, row.get("previewUrl"), row))
    if not refs:
        raise ValueError(f"Apple Music не вернул трек {item} для региона {country}.")
    return refs
