"""Time one cold web lookup. Run again in a fresh process for each sample.

Example: python reports/profile_lookup.py 1889992115 --region us
stdout is JSON; upstream diagnostic messages go to stderr. wall_s is the union
of overlapping intervals within a stage. sum_s counts each call separately.
Stages may overlap each other, so neither column adds up to the response time.
searches lists each YouTube Music query, its result count, and elapsed time
for each search API page. It excludes unrelated setup requests from page counts.
operations counts attempts at first publication, at response return, and after
background workers finish. yt_dlp_transfer starts on downloader entry, before
waiting for response bytes. Unstarted or unpublished stages have null timings.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import json
import re
from threading import Lock
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from yt_dlp.downloader.common import FileDownloader
from yt_dlp.extractor.common import InfoExtractor
from ytmusicapi import YTMusic

from muzhik.web import variants
from muzhik.web import search as web_search


def error_type(exc):
    message = str(exc).lower()
    if match := re.search(r"http error (\d{3})", message):
        return f"HTTP {match[1]}"
    for phrase in ("timed out", "video unavailable", "not a bot"):
        if phrase in message:
            return phrase
    return type(exc).__name__


def stage_stats(rows):
    total = wall = end = 0
    failures = Counter()
    for start, stop, error in sorted(rows):
        total += stop - start
        wall += max(0, stop - max(end, start))
        end = max(end, stop)
        if error:
            failures[error] += 1
    return dict(
        calls=len(rows), wall_s=round(wall, 3), sum_s=round(total, 3),
        errors=dict(failures),
    )


def profile(region, track):
    stages = defaultdict(list)
    video = ContextVar("video", default=None)
    query_trace = ContextVar("query_trace", default=None)
    lock = Lock()
    progress = {}
    attempts = []
    searches = []
    result_ids = []
    work = {stage: [] for stage in ("youtube_audio_total", "yt_dlp_transfer", "ffmpeg_mp3")}
    first_ready = None
    first_id = None
    error = None
    started = perf_counter()

    def clock():
        return perf_counter() - started

    def instrument(stack, obj, name, label):
        original = getattr(obj, name)

        @wraps(original)
        def timed(*args, **kwargs):
            stage = label(*args, **kwargs) if callable(label) else label
            token = video.set(args[0].result_id) if name in ("prepare", "direct_match") else None
            start = clock()
            operation = None
            if stage in work:
                ident = video.get()
                if name == "youtube_audio":
                    ident = parse_qs(urlsplit(args[0]).query).get("v", [ident])[0]
                operation = {"start_s": start, "video": ident}
                with lock:
                    work[stage].append(operation)
            failure = None
            try:
                value = original(*args, **kwargs)
                if name == "prepare":
                    with lock:
                        attempts.append(dict(
                            id=video.get(), ready=bool(value),
                            start_s=round(start, 3), end_s=round(clock(), 3),
                        ))
                return value
            except Exception as exc:
                failure = error_type(exc)
                raise
            finally:
                with lock:
                    stop = clock()
                    stages[stage].append((start, stop, failure))
                    if operation is not None:
                        operation.update(end_s=stop, error=failure)
                if token is not None:
                    video.reset(token)

        stack.enter_context(patch.object(obj, name, timed))

    with ExitStack() as stack:
        # A lookup can return before speculative workers finish. Keep the hooks in
        # place while they drain, but take response-time measurements before the drain.
        pools = []
        executor = variants.ThreadPoolExecutor

        def observe_pool(*args, **kwargs):
            pool = executor(*args, **kwargs)
            with lock:
                pools.append(pool)
            return pool

        stack.enter_context(patch.object(variants, "ThreadPoolExecutor", observe_pool))
        original_search = YTMusic.search
        original_request = YTMusic._send_request

        @wraps(original_search)
        def trace_search(client, query, *args, **kwargs):
            start = clock()
            row = dict(query=query, filter=kwargs.get("filter"), limit=kwargs.get("limit"),
                       start_s=round(start, 3), http_s=[])
            token = query_trace.set(row)
            try:
                results = original_search(client, query, *args, **kwargs)
                row["results"] = len(results)
                return results
            except Exception as exc:
                row["error"] = error_type(exc)
                raise
            finally:
                query_trace.reset(token)
                stop = clock()
                row["duration_s"] = round(stop - start, 3)
                with lock:
                    searches.append(row)
                    stages["youtube_search"].append((start, stop, row.get("error")))

        @wraps(original_request)
        def trace_request(client, endpoint, *args, **kwargs):
            start = clock()
            try:
                return original_request(client, endpoint, *args, **kwargs)
            finally:
                row = query_trace.get()
                if endpoint == "search" and row is not None:
                    row["http_s"].append(round(clock() - start, 3))

        stack.enter_context(patch.object(YTMusic, "search", trace_search))
        stack.enter_context(patch.object(YTMusic, "_send_request", trace_request))
        for obj, name, stage in (
            (variants.apple, "recordings", "apple_lookup"),
            (variants, "inspect", "youtube_metadata"),
            (InfoExtractor, "extract", "yt_dlp_extraction"),
            (FileDownloader, "download", "yt_dlp_transfer"),
            (variants.audio, "youtube_audio", "youtube_audio_total"),
            (variants.audio, "read_audio", "apple_preview_transfer"),
            (variants.audio, "features", lambda *_: "youtube_features" if video.get() else "apple_features"),
            (variants.audio, "compare", "fingerprint_compare"),
            (variants, "prepare", "prepare_total"),
        ):
            instrument(stack, obj, name, stage)
        if hasattr(variants, "direct_match"):
            instrument(stack, variants, "direct_match", "direct_match_total")
        if hasattr(variants, "encode_mp3"):
            instrument(stack, variants, "encode_mp3", "ffmpeg_mp3")
            instrument(stack, variants, "preview", "ffmpeg_preview")
        else:
            instrument(stack, variants, "convert",
                       lambda _, *args: "ffmpeg_mp3" if "libmp3lame" in args else "ffmpeg_preview")

        def on_progress(stage, variant):
            nonlocal first_ready, first_id
            now = clock()
            progress.setdefault(stage, round(now, 3))
            if variant is not None and first_ready is None:
                first_ready = now
                first_id = variant.id

        try:
            result_ids = [v.id for v in variants.find_variants(region, track, on_progress=on_progress)]
        except Exception as exc:
            error = error_type(exc)
        elapsed = clock()
        for pool in pools:
            pool.shutdown(wait=True)
        if hasattr(variants, "direct_pool"):
            variants.direct_pool.shutdown(wait=True)
        variants.metadata_pool.shutdown(wait=True)
        if hasattr(variants, "encoding_pool"):
            variants.encoding_pool.shutdown(wait=True)
        web_search.pool.shutdown(wait=True)

    def counts_at(rows, cutoff):
        if cutoff is None:
            return None
        return {
            "started": sum(row["start_s"] <= cutoff for row in rows),
            "completed_ok": sum(row["end_s"] <= cutoff and row["error"] is None for row in rows),
            "failed": sum(row["end_s"] <= cutoff and row["error"] is not None for row in rows),
        }
    return dict(
        track=track, region=region, timestamp_utc=datetime.now(timezone.utc).isoformat(),
        module=variants.__file__, elapsed_s=round(elapsed, 3), progress_s=progress,
        final_ids=result_ids, error=error,
        first_publication=dict(at_s=round(first_ready, 3), video=first_id) if first_ready is not None else None,
        operations={
            label: dict(
                first_start_s=round(min(r["start_s"] for r in rows), 3) if rows else None,
                at_first_ready=counts_at(rows, first_ready), at_return=counts_at(rows, elapsed),
                including_background=counts_at(rows, float("inf")),
                timeline=[dict(row, start_s=round(row["start_s"], 3), end_s=round(row["end_s"], 3))
                          for row in sorted(rows, key=lambda row: row["start_s"])],
            )
            for label, rows in work.items()
        },
        attempts=sorted(attempts, key=lambda a: a["start_s"]),
        searches=sorted(searches, key=lambda row: row["start_s"]),
        stages={
            k: stage_stats([(a, min(b, elapsed), e) for a, b, e in calls if a < elapsed])
            for k, calls in stages.items()
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("track", type=int)
    parser.add_argument("--region", default="us")
    args = parser.parse_args()
    print(json.dumps(profile(args.region, args.track), ensure_ascii=False, indent=2))
