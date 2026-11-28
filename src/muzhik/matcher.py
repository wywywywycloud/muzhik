"""Find a recording, corroborate its source, then try preview comparison if needed."""

import re
import subprocess
import unicodedata
from urllib.parse import unquote, urlparse

import requests
from spotdl.utils.formatter import slugify
from yt_dlp.utils import DownloadError
from ytmusicapi.exceptions import YTMusicError

from . import audio
from ._spotdl.matching import order_results
from ._spotdl.ytmusic import YouTubeMusic, matches_recording


def fold(text):
    return "".join(
        c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum()
    )


def title(text):
    return re.sub(
        r"[\[(](?:feat\.?|ft\.?|featuring|with)\s+[^\])]*[\])]", " ", text, flags=re.I
    ).strip()


def same_title(name, song):
    candidate, target = slugify(title(name)), slugify(title(song.name))
    if candidate == target:
        return True
    padded = f"-{candidate}-"
    for artist in sorted(song.artists, key=len, reverse=True):
        padded = padded.replace(f"-{slugify(artist)}-", "-")
    for label in (
        "official-music-video",
        "official-video",
        "official-audio",
        "official-lyric-video",
        "lyric-video",
        "official-visualizer",
        "visualizer",
        "lyrics",
    ):
        padded = padded.replace(f"-{label}-", "-")
    return padded.strip("-") == target


def inspect(client, result, refs):
    player = client.get_song(result.result_id)
    return inspect_public(player, result, refs)


def inspect_web(client, result, refs):
    player = client.get_song(result.result_id)
    details = player.get("videoDetails") or {}
    flags = []
    if player.get("playabilityStatus", {}).get("status") != "OK":
        flags.append("player")
    if not details.get("channelId") or details.get("musicVideoType") not in (
        "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"
    ):
        flags.append("source")
    # oEmbed can corroborate a catalogue track, but cannot change either condition.
    if flags:
        return {"flags": flags}
    return inspect_public(player, result, refs)


def inspect_public(player, result, refs):
    details = player.get("videoDetails", {})
    url = f"https://www.youtube.com/watch?v={result.result_id}"
    response = requests.get(
        "https://www.youtube.com/oembed", params={"url": url}, timeout=8
    )
    response.raise_for_status()
    public = response.json()
    channel = public["author_name"]
    handle = unquote(urlparse(public["author_url"]).path).removeprefix("/@")
    artists = {fold(a) for ref in refs for a in ref.song.artists}
    kind = details.get("musicVideoType")
    topic = channel.endswith(" - Topic") and fold(channel[:-8]) in artists
    vevo = handle.lower().endswith("vevo") and fold(handle[:-4]) in artists
    artist = fold(channel) in artists
    source = (topic and kind == "MUSIC_VIDEO_TYPE_ATV") or (
        (vevo or artist) and kind in ("MUSIC_VIDEO_TYPE_OMV", "MUSIC_VIDEO_TYPE_ATV")
    )
    flags = []
    if player.get("playabilityStatus", {}).get("status") != "OK":
        flags.append("player")
    if not source or not details.get("channelId"):
        flags.append("source")
    if not any(same_title(public["title"], ref.song) for ref in refs):
        flags.append("title")
    song = refs[0].song
    duration = details.get("lengthSeconds")
    if not duration or abs(float(duration) - song.duration) > 5:
        flags.append("duration")
    if (
        None not in (result.explicit, song.explicit)
        and result.explicit != song.explicit
    ):
        flags.append("explicit")
    return {
        "url": url,
        "title": public["title"],
        "channel": channel,
        "channel_id": details.get("channelId"),
        "flags": flags,
    }


class SearchProvider(YouTubeMusic):
    name = "YouTubeMusic"

    def __init__(self):
        super().__init__()
        self.seen = {}

    def get_results(self, *args, **kwargs):
        results = super().get_results(*args, **kwargs)
        self.seen.update((r.result_id, r) for r in results)
        return results

    def candidates(self, song):
        self.seen.clear()
        first = self.search(song)
        first_id = first.rsplit("=", 1)[-1] if first else None
        if first_id in self.seen:
            yield self.seen[first_id]

        query = f"{song.artist} {title(song.name)} {song.album_name}".strip()
        try:
            self.get_results(
                query,
                filter="songs",
                limit=15,
                ignore_spelling=True,
                log_search_failures=False,
            )
        except (requests.RequestException, YTMusicError):
            if not self.seen:
                raise
        pool = [
            r
            for key, r in self.seen.items()
            if key != first_id and matches_recording(song, r)
        ]
        scores = order_results(pool, song)
        ranked = sorted(
            scores,
            key=lambda r: (r.verified, scores[r], -abs(r.duration - song.duration)),
            reverse=True,
        )
        yield from ranked[:4]


def resolve(refs, use_audio=True, provider=None):
    provider = provider or SearchProvider()
    checked = {}
    errors = []
    for ref in refs:
        try:
            for r in provider.candidates(ref.song):
                if r.result_id in checked:
                    continue
                try:
                    candidate = inspect(provider.client, r, refs)
                except (
                    requests.RequestException,
                    YTMusicError,
                    KeyError,
                    ValueError,
                ) as exc:
                    errors.append(f"metadata: {type(exc).__name__}")
                    continue
                checked[r.result_id] = candidate
                if not candidate["flags"]:
                    return {"status": "metadata", "match": candidate}
        except (requests.RequestException, YTMusicError) as exc:
            errors.append(f"search: {type(exc).__name__}")
    eligible = [
        c
        for c in checked.values()
        if not {"player", "duration", "explicit"}.intersection(c["flags"])
    ]
    preview = next((r.preview for r in refs if r.preview), None)
    if use_audio and eligible and preview:
        try:
            fingerprint = audio.features(audio.read_audio(preview))
            for candidate in eligible:
                try:
                    evidence = audio.compare(
                        fingerprint, audio.youtube_features(candidate["url"])
                    )
                except (
                    requests.RequestException,
                    DownloadError,
                    ValueError,
                    OSError,
                    subprocess.SubprocessError,
                ) as exc:
                    errors.append(f"youtube audio: {type(exc).__name__}")
                    continue
                candidate["audio"] = evidence
                if evidence["match"]:
                    return {"status": "audio", "match": candidate}
        except (
            requests.RequestException,
            ValueError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:
            errors.append(f"preview: {type(exc).__name__}")
    status = "review" if checked else "error" if errors else "not_found"
    return {
        "status": status,
        "match": None,
        "candidates": list(checked.values()),
        "errors": errors,
    }
