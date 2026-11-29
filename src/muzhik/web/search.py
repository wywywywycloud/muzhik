"""Fetch a small primary page first; expand only when more playable uploads are needed."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import partial
from threading import local
import re

import requests
from spotdl.utils.formatter import create_song_title
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError

from .._spotdl.matching import order_results
from .._spotdl.ytmusic import YouTubeMusic, matches_recording
from ..matcher import title


class WebSearch(YouTubeMusic):
    name = "YouTubeMusic"

    def __init__(self):
        # Search only uses the YTMusic client. Audio extraction runs in prepare().
        session = requests.Session()
        session.request = partial(session.request, timeout=(3, 5))
        self.client = YTMusic(language="de", requests_session=session)


pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="muzhik-search")
clients = local()


def fetch(query, kind, limit):
    if not hasattr(clients, "provider"):
        clients.provider = WebSearch()
    provider = clients.provider
    rows = provider.client.search(query, filter=kind, limit=limit, ignore_spelling=True)
    # A short response exhausted this query, even if some rows were unavailable.
    return provider.parse_results(query, rows), len(rows)


def candidate_batches(refs, *, deep=False, cache=None, primary_only=False, audio_check=False):
    if cache is None:
        cache = {}
    seen = set()
    last_error = None
    succeeded = False

    for ref in refs:
        song = ref.song
        primary = create_song_title(song.name, song.artists).lower()
        plain = f"{song.artist} {song.name}"
        all_artists = f"{', '.join(song.artists)} {song.name}"
        album = f"{song.artist} {title(song.name)} {song.album_name}".strip()
        if deep:
            waves = ([
                (primary, "songs", 50), (primary, "videos", 50),
                (all_artists, "songs", 50), (primary + " lyrics", "videos", 50),
            ],)
        else:
            waves = (
                [(primary, "songs", 15), (plain, "videos", 15)],
                [(album, "songs", 15), (all_artists, "songs", 15),
                 (plain + " lyrics", "videos", 20)],
            )
        if primary_only:
            waves = waves[:1]
        for wave in waves:
            jobs = {}
            for query, kind, limit in wave:
                key = (" ".join(query.casefold().split()), kind)
                if key not in jobs and (key not in cache or cache[key][0] < limit):
                    jobs[key] = pool.submit(fetch, query, kind, limit)
            try:
                # The fast path verifies the audio itself. A slow songs page
                # must not hold up a videos page that is already available.
                if primary_only and len(jobs) > 1:
                    ready, _ = wait(jobs.values(), return_when=FIRST_COMPLETED)
                    wave = sorted(wave, key=lambda item: jobs.get(
                        (" ".join(item[0].casefold().split()), item[1])
                    ) not in ready)
                # Merge in query priority order regardless of the order responses arrived.
                for query, kind, limit in wave:
                    key = (" ".join(query.casefold().split()), kind)
                    if key in jobs:
                        try:
                            rows, raw_count = jobs.pop(key).result()
                            succeeded = True
                        except (requests.RequestException, YTMusicError) as exc:
                            last_error = exc
                            cache.setdefault(key, (limit, ()))
                            continue
                        depth = raw_count if raw_count >= limit else float("inf")
                        cache[key] = (depth, rows)
                    candidates = {
                        r.result_id: r for r in cache[key][1]
                        if r.result_id not in seen and matches_recording(song, r)
                    }
                    scores = order_results(list(candidates.values()), song)
                    ranked = sorted(scores, key=lambda r: (r.verified, scores[r]), reverse=True)
                    if audio_check:
                        # Catalogue scores penalize guest credits split differently by Apple and YouTube.
                        # Only the fingerprint pipeline may try these otherwise unranked recordings.
                        for candidate in candidates.values():
                            if candidate in scores or not candidate.verified:
                                continue
                            name = re.sub(r"\s*\((?:feat\.?|ft\.?|mit|with)\s+[^()]+\)$", "",
                                          candidate.name, flags=re.I)
                            if (name.casefold() == song.name.casefold()
                                    and candidate.author.casefold() == song.artist.casefold()):
                                ranked.append(candidate)
                    batch = ranked[:10]
                    if batch:
                        seen.update(r.result_id for r in batch)
                        yield batch
            finally:
                for pending in jobs.values():
                    pending.cancel()
        if primary_only:
            break
    if last_error and not succeeded:
        raise last_error
