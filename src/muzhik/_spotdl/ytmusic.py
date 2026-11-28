"""
YTMusic module for downloading and searching songs.
"""

import logging
import re
from typing import Any, Dict, List, Tuple

from requests.exceptions import RequestException
from ytmusicapi import YTMusic

from .base import ISRC_REGEX, AudioProvider
from spotdl.types.result import Result
from spotdl.types.song import Song
from spotdl.utils.formatter import parse_duration, slugify
from .matching import FORBIDDEN_WORDS, contains_words, order_results

__all__ = ["YouTubeMusic"]

logger = logging.getLogger(__name__)

# With language="de", ytmusicapi puts the view count of a result into its
# artists list, e.g. {"name": "185.711\xa0Wiedergaben", "id": None}
VIEW_COUNT_REGEX = re.compile(
    r"^\d[\d.,]*(?: (?:Tsd|Mio|Mrd)\.)? Wiedergaben?$", re.IGNORECASE
)


def is_view_count(name: str) -> bool:
    """
    Check if an artist name from YouTube Music is actually a view count

    ### Arguments
    - name: The artist name to check.

    ### Returns
    - True if the name is a German view count string, False otherwise.
    """

    # split() also breaks on non-breaking spaces (\xa0, \u202f)
    return VIEW_COUNT_REGEX.match(" ".join(name.split())) is not None


def matches_recording(song: Song, result: Result) -> bool:
    """Identify alternate recordings before popularity or an ISRC hit can select one."""
    title = slugify(song.name)
    name = slugify(result.name)
    artists = sorted({slugify(a) for a in song.artists if a}, key=len, reverse=True)
    reference = "-".join([title, *artists])
    channel = slugify(result.author)
    # Some performances and backing tracks carry the version only in the channel name.
    for marker in ("live", "karaoke", "live-lounge", "tiny-desk"):
        if contains_words(marker, channel) and not contains_words(marker, reference):
            return False

    if result.verified:
        return not any(
            contains_words(word, name) != contains_words(word, title)
            for word in (*FORBIDDEN_WORDS, "demo", "sped-up", "tutorial")
            if not any(contains_words(word, artist) for artist in artists)
        )

    # Video titles mix the track title, artist credits and presentation labels.
    # Extra text such as a remixer's name can identify an entirely different recording.
    if not contains_words(title, name):
        return False
    extra = f"-{name}-".replace(f"-{title}-", "-", 1)
    for artist in artists:
        extra = extra.replace(f"-{artist}-", "-")
    lyric_video = contains_words("lyrics", extra.strip("-")) or contains_words(
        "lyric-video", extra.strip("-")
    )
    credited_channels = set(artists)
    if song.publisher:
        credited_channels.add(slugify(song.publisher))
    channel_credit = channel.removesuffix("-topic")
    if channel.endswith("vevo"):
        channel_credit = channel.removesuffix("vevo").replace("-", "")
        credited_channels = {credit.replace("-", "") for credit in credited_channels}
    if channel_credit not in credited_channels:
        # An uploader can put "Official Video" in any title. For third-party
        # lyric videos, use the reference running time as independent evidence.
        if (
            not lyric_video
            or not any(contains_words(artist, name) for artist in artists)
            or not song.duration
            or abs(song.duration - result.duration) > 5
        ):
            return False
    for label in (
        "official-music-video",
        "official-video",
        "official-audio",
        "official-visualizer",
        "official-lyric-video",
        "official-lyrics",
        "lyric-video",
        "lyrics",
        "audio",
        "visualizer",
        "feat",
        "featuring",
        "ft",
        "with",
        "and",
        "hd",
        "4k",
    ):
        extra = extra.replace(f"-{label}-", "-")
    return not extra.strip("-")


class YouTubeMusic(AudioProvider):
    """
    YouTube Music audio provider class
    """

    SUPPORTS_ISRC = True
    SEARCH_ATTEMPTS = 3
    GET_RESULTS_OPTS: List[Dict[str, Any]] = [
        {"filter": "songs", "ignore_spelling": True, "limit": 50},
        {"filter": "videos", "ignore_spelling": True, "limit": 50},
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """
        Initialize the YouTube Music API

        ### Arguments
        - args: Arguments passed to the `AudioProvider` class.
        - kwargs: Keyword arguments passed to the `AudioProvider` class.
        """

        super().__init__(*args, **kwargs)

        self.client = self._create_client()

    @staticmethod
    def _create_client() -> YTMusic:
        """
        Create a YTMusic API client.
        """

        return YTMusic(language="de")

    def _search_candidates(
        self, song: Song, query: str, only_verified: bool, **options
    ) -> List[Result]:
        results = super()._search_candidates(song, query, only_verified, **options)
        if not self.filter_results:
            return results
        candidates = [r for r in results if matches_recording(song, r)]
        if self.search_query or not options.get("filter"):
            return candidates

        scores = order_results(candidates, song)
        if options["filter"] == "songs" and max(scores.values(), default=0) < 80:
            # Removing the separator can surface a missing catalog track.
            alternate = f"{', '.join(song.artists)} {song.name}".lower()
        elif options["filter"] == "videos" and not scores and not only_verified:
            alternate = f"{query} lyrics"
        else:
            return candidates

        if alternate != query:
            try:
                extra = super()._search_candidates(
                    song, alternate, only_verified, **options
                )
            except RequestException as error:
                logger.debug("Alternate YouTube Music query failed: %s", error)
                return candidates
            candidates.extend(r for r in extra if matches_recording(song, r))
        return candidates

    def get_best_result(self, results: Dict[Result, float]) -> Tuple[Result, float]:
        """Prefer metadata similarity, preserving search order on ties."""
        return max(results.items(), key=lambda item: item[1])

    def get_results(
        self, search_term: str, log_search_failures: bool = True, **kwargs
    ) -> List[Result]:
        """
        Get results from YouTube Music API and simplify them

        ### Arguments
        - search_term: The search term to search for.
        - log_search_failures: Whether to log when a search returns no usable results.
        - kwargs: other keyword arguments passed to the `YTMusic.search` method.

        ### Returns
        - A list of simplified results (dicts)
        """

        is_isrc_result = ISRC_REGEX.search(search_term) is not None
        # if is_isrc_result:
        #     print("FORCEFULLY SETTING FILTER TO SONGS")
        #     kwargs["filter"] = "songs"

        for attempt in range(self.SEARCH_ATTEMPTS):
            search_results = self.client.search(search_term, **kwargs)

            # Simplify results
            results = []
            for result in search_results:
                if (
                    not result
                    or not result.get("videoId")
                    or result.get("isAvailable") is False
                ):
                    continue

                artists = [
                    artist["name"]
                    for artist in result.get("artists") or []
                    if artist.get("name") and not is_view_count(artist["name"])
                ]

                if not artists:
                    continue

                results.append(
                    Result(
                        source=self.name,
                        url=(
                            f'https://{"music" if result["resultType"] == "song" else "www"}'
                            f".youtube.com/watch?v={result['videoId']}"
                        ),
                        verified=result.get("resultType") == "song",
                        name=result["title"],
                        result_id=result["videoId"],
                        author=artists[0],
                        artists=tuple(artists),
                        duration=parse_duration(result.get("duration")),
                        isrc_search=is_isrc_result,
                        search_query=search_term,
                        explicit=result.get("isExplicit"),
                        album=(
                            result.get("album", {}).get("name")
                            if result.get("album")
                            else None
                        ),
                    )
                )

            if results:
                return results

            if attempt == self.SEARCH_ATTEMPTS - 1:
                if not log_search_failures:
                    return []

                logger.info(
                    "YouTube Music returned no usable results for %s after %s attempts",
                    search_term,
                    self.SEARCH_ATTEMPTS,
                )
                return []

            if log_search_failures:
                logger.debug(
                    "YouTube Music returned no usable results for %s on attempt %s/%s, "
                    "retrying with a new client",
                    search_term,
                    attempt + 1,
                    self.SEARCH_ATTEMPTS,
                )
            self.client = self._create_client()

        return []
