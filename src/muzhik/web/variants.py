"""Prepare one audio-confirmed upload or up to two metadata alternatives."""

import logging
import os
import subprocess
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from queue import Empty, Queue
from threading import Event

import imageio_ffmpeg
import requests
from mutagen import MutagenError
from mutagen.mp3 import MP3
from yt_dlp.utils import DownloadError
from ytmusicapi.exceptions import YTMusicError

from .. import apple, audio
from .mp3_tags import catalogue_tags, tagged_mp3
from .search import candidate_batches, WebSearch
from ..matcher import inspect_web as inspect

log = logging.getLogger(__name__)
network_errors = (requests.RequestException, YTMusicError)
metadata_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="muzhik-metadata")
encoding_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="muzhik-mp3")
DIRECT_WORKERS = int(os.getenv("MUZHIK_DOWNLOAD_WORKERS", "6"))
direct_pool = ThreadPoolExecutor(max_workers=DIRECT_WORKERS, thread_name_prefix="muzhik-first-page")


@dataclass
class Variant:
    id: str
    title: str
    channel: str
    confidence: str
    clip: bytes
    full: bytes | None

    @property
    def download_ready(self):
        return self.full is not None


def convert(data, *args):
    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "pipe",
        "-i",
        "pipe:0",
        "-vn",
        *args,
        "pipe:1",
    ]
    return subprocess.run(
        cmd, input=data, capture_output=True, check=True, timeout=60
    ).stdout


def preview(mp3, duration):
    start = max(0, min(15, duration - 11))
    pcm = convert(
        mp3, "-ss", str(start), "-t", "10", "-ac", "2", "-ar", "44100", "-f", "s16le"
    )
    if len(pcm) != 44100 * 4 * 10:
        raise ValueError("Incomplete ten-second preview")
    out = BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((2, 2, 44100, 0, "NONE", "NONE"))
        stream.writeframes(pcm)
    return out.getvalue()


def encode_mp3(data):
    return convert(
        data, "-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3"
    )


def get_audio(result, song):
    info, data = audio.youtube_audio(
        f"https://www.youtube.com/watch?v={result.result_id}", single_attempt=True
    )
    if (info.get("id") != result.result_id
            or abs(float(info.get("duration") or 0) - song.duration) > 5):
        raise ValueError("Wrong YouTube source or duration")
    return info, data


def direct_match(result, song, reference):
    try:
        source = get_audio(result, song)
        fingerprint = reference.result()
        if fingerprint is None:
            return source, False  # Keep the download for ordinary metadata checks.
        recording = audio.features(source[1])
        decoded_duration = (len(recording) - 1) * 0.02 + 0.064
        if abs(decoded_duration - song.duration) > 5:
            return None
        if audio.compare(fingerprint, recording)["match"]:
            return source, True
    except (requests.RequestException, DownloadError, ValueError, OSError,
            subprocess.SubprocessError) as exc:
        log.info("Media unavailable for %s (%s)", result.result_id, type(exc).__name__)
    return None


def prepare(result, evidence, song, reference):
    try:
        info, data = evidence.pop("download", None) or get_audio(result, song)
        flags = evidence["flags"]
        confidence = "metadata" if not flags else "review"
        if evidence.get("audio_verified"):
            confidence = "audio"
            full = encoding_pool.submit(encode_mp3, data).result()
        elif flags and reference is not None:
            encoding = encoding_pool.submit(encode_mp3, data)
            try:
                fingerprint = reference.result()
                if fingerprint is not None:
                    if not audio.compare(fingerprint, audio.features(data))["match"]:
                        return None
                    confidence = "audio"
                full = encoding.result()
            finally:
                encoding.cancel()
        else:
            full = encode_mp3(data)
        duration = MP3(BytesIO(full)).info.length
        if abs(duration - song.duration) > 5:
            return None
        return Variant(
            result.result_id,
            info.get("title") or result.name,
            info.get("channel") or evidence.get("channel") or result.author,
            confidence,
            evidence.get("clip") or preview(full, duration),
            full,
        )
    except (
        requests.RequestException,
        DownloadError,
        MutagenError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        log.info("Media unavailable for %s (%s)", result.result_id, type(exc).__name__)
        return None


def find_variants(region, track_id, *, on_progress=None):
    refs = apple.recordings(str(track_id), region)
    song = refs[0].song
    row = getattr(refs[0], "catalogue", None)
    tags = metadata_pool.submit(catalogue_tags, row, region, track_id) if row else None
    reusable_downloads = {}

    def assess(result):
        try:
            evidence = inspect(provider.client, result, refs)
        except (*network_errors, KeyError, ValueError):
            evidence = {"flags": ["source"]}
        if "explicit" in evidence["flags"]:
            return None
        if result.result_id in reusable_downloads:
            evidence = dict(evidence, download=reusable_downloads.pop(result.result_id))
        return result, evidence

    preview_url = next((ref.preview for ref in refs if ref.preview), None)

    def load_fingerprint():
        try:
            return audio.features(audio.read_audio(preview_url))
        except (
            requests.RequestException,
            ValueError,
            OSError,
            subprocess.SubprocessError,
        ):
            return None

    prepared = []
    player_blocked = deque()
    inspected = set()
    cache = {}
    fingerprint = None
    checking = started = False
    search_error = None

    def plausible(r):
        return abs(r.duration - song.duration) <= 5 and (
            None in (song.explicit, r.explicit) or r.explicit == song.explicit
        )

    def publish(variant):
        if tags is not None:
            try:
                variant.full = tagged_mp3(variant.full, tags.result())
            except (requests.RequestException, ValueError) as exc:
                # Download can retry the Apple artwork without repeating the YouTube match.
                log.info("Apple tags unavailable for %s (%s)", track_id, type(exc).__name__)
        prepared.append(variant)
        if len(prepared) == 1 and on_progress:
            on_progress("first_ready", variant)

    def direct_pages():
        nonlocal checking, started, fingerprint, search_error
        events = Queue()
        stop = Event()
        pending = {}
        ended = False
        expanded = False
        fingerprint = metadata_pool.submit(load_fingerprint)
        fingerprint.add_done_callback(lambda _: events.put(("wake", None)))

        def submit_download(result):
            task = direct_pool.submit(direct_match, result, song, fingerprint)
            pending[task] = result
            task.add_done_callback(lambda _: events.put(("wake", None)))

        def read_pages(options, already_tried):
            selected = set(already_tried)
            reserve = []
            try:
                for batch in candidate_batches(refs, cache=cache, audio_check=True, **options):
                    if stop.is_set():
                        break
                    rows = [r for r in batch if r.result_id not in selected and plausible(r)]
                    # Leave room for both songs and videos before filling any leftover slots.
                    chosen = rows[:min(5, 10 - len(selected))]
                    selected.update(r.result_id for r in chosen)
                    events.put(("batch", chosen))
                    reserve.extend(rows[len(chosen):])
                    if len(selected) == 10:
                        break
                extras = [r for r in reserve if r.result_id not in selected]
                events.put(("batch", extras[:10 - len(selected)]))
            except network_errors as exc:
                events.put(("unavailable", exc))
            except Exception as exc:
                events.put(("error", exc))
            finally:
                events.put(("end", None))

        waves = iter(({"primary_only": True}, {"deep": False}, {"deep": True}))
        page_reader.submit(read_pages, next(waves), ())
        try:
            while not ended or pending:
                # A slow primary download should not keep free slots idle. Only
                # overlap the inexpensive second wave; deep pagination stays last.
                can_expand = (ended and not expanded and len(pending) < DIRECT_WORKERS
                              and len(inspected) < 10
                              and fingerprint.done() and fingerprint.result() is not None)
                try:
                    event, value = events.get(timeout=0.5 if can_expand else None)
                except Empty:
                    event, value = "expand", None
                if event == "error":
                    raise value
                if event == "unavailable":
                    search_error = value
                if event == "end":
                    ended = True
                if event == "batch":
                    for r in value:
                        if not started and on_progress:
                            on_progress("preparing", None)
                        started = checking = True
                        inspected.add(r.result_id)
                        submit_download(r)
                ready = sorted(
                    (task for task in pending if task.done()),
                    key=lambda task: not getattr(pending[task], "verified", False),
                )
                for task in ready:
                    result = pending.pop(task)
                    match = task.result()
                    if match is None:
                        continue
                    source, verified = match
                    if not verified:
                        reusable_downloads[result.result_id] = source
                        inspected.remove(result.result_id)
                        continue
                    info, data = source
                    try:
                        clip = preview(data, song.duration)
                    except (ValueError, OSError, subprocess.SubprocessError):
                        continue
                    choice = Variant(result.result_id, info.get("title") or result.name,
                                     info.get("channel") or result.author, "audio", clip, None)
                    evidence = {"flags": [], "audio_verified": True, "download": source, "clip": clip}
                    deferred = [pending.pop(job) for job in tuple(pending) if job.cancel()]
                    if on_progress:
                        on_progress("preview_ready", choice)
                    variant = prepare(result, evidence, song, None)
                    if variant is not None:
                        stop.set()
                        publish(variant)
                        return
                    if on_progress:
                        on_progress("preparing", None)
                    for other in deferred:
                        submit_download(other)
                if ended and (not pending or event == "expand"):
                    if len(inspected) >= 10 or fingerprint.result() is None:
                        break
                    options = next(waves, None)
                    if options is not None:
                        expanded = True
                        ended = False
                        page_reader.submit(read_pages, options, tuple(inspected))
        finally:
            stop.set()
            for task in pending:
                task.cancel()

    def discover(deep, budget, events, stop):
        # Keep searching later pages while the consumer verifies and prepares earlier hits.
        def submit(rows):
            for r in rows:
                if stop.is_set():
                    return
                inspected.add(r.result_id)
                check = metadata_pool.submit(assess, r)
                events.put(("check", check))
                check.add_done_callback(lambda _: events.put(("wake", None)))

        overflow = {}
        try:
            if len(inspected) >= budget:
                return
            for batch in candidate_batches(refs, deep=deep, cache=cache):
                if stop.is_set():
                    return
                viable = [
                    r for r in batch if r.result_id not in inspected and plausible(r)
                ]
                count = min(3, budget - len(inspected))
                for r in viable[count:]:
                    overflow.setdefault(r.result_id, r)
                submit(viable[:count])
                if len(inspected) == budget:
                    break
            remaining = [r for key, r in overflow.items() if key not in inspected]
            submit(remaining[:budget - len(inspected)])
        except Exception as exc:
            events.put(("error", exc))
        finally:
            events.put(("end", None))

    page_reader = ThreadPoolExecutor(1)
    media = ThreadPoolExecutor(2)

    def phase(deep, budget, *, retry_blocked=False):
        nonlocal checking, started, search_error
        events = Queue()
        stop = Event()
        checks, official, fallback, downloads = deque(), deque(), deque(), deque()
        ended = False

        def start(pair):
            nonlocal started
            result, evidence = pair
            if not started and on_progress:
                on_progress("preparing", None)
            started = True
            task = media.submit(prepare, result, evidence, song, None)
            task.add_done_callback(lambda _: events.put(("wake", None)))
            return task

        if retry_blocked:
            fallback.extend(player_blocked)
            events.put(("end", None))
        else:
            page_reader.submit(discover, deep, budget, events, stop)
        try:
            while len(prepared) < 2:
                event, value = events.get()
                if event == "check":
                    if not checking and on_progress:
                        on_progress("checking", None)
                    checking = True
                    checks.append(value)
                elif event == "end":
                    ended = True
                elif event == "error":
                    if not isinstance(value, network_errors):
                        raise value
                    search_error = value

                while checks and checks[0].done():
                    pair = checks.popleft().result()
                    if pair:
                        flags = pair[1]["flags"]
                        if "player" in flags:
                            player_blocked.append(pair)
                        elif flags:
                            fallback.append(pair)
                        else:
                            official.append(pair)

                # A failed lower-ranked transfer can free a slot before a slow
                # higher-ranked one finishes; successful results retain their order.
                downloads = deque(
                    task for task in downloads if not task.done() or task.result() is not None
                )
                while downloads and downloads[0].done():
                    item = downloads.popleft().result()
                    if item:
                        publish(item)

                ranking_complete = ended and not checks
                while len(prepared) + len(downloads) < 2:
                    if official:
                        downloads.append(start(official.popleft()))
                    elif ranking_complete and fallback:
                        downloads.append(start(fallback.popleft()))
                    else:
                        break

                if ranking_complete and not downloads and not official and not fallback:
                    break
                if downloads and downloads[0].done():
                    events.put(("wake", None))
        finally:
            stop.set()
            for task in checks:
                task.cancel()

    try:
        if preview_url and song.duration <= 1200:
            direct_pages()
        if fingerprint is None or fingerprint.result() is None:
            provider = WebSearch()
            for deep, budget in ((False, 8), (True, 10)):
                phase(deep, budget)
                if len(prepared) == 2:
                    break
            if len(prepared) < 2 and player_blocked:
                phase(False, 0, retry_blocked=True)
    finally:
        page_reader.shutdown(wait=False, cancel_futures=True)
        media.shutdown(wait=False, cancel_futures=True)
    if search_error is not None and not inspected:
        raise search_error
    if len(prepared) == 2 and prepared[0].full == prepared[1].full:
        return prepared[:1]
    return prepared
