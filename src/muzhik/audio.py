"""Compare two separated passages of an Apple preview with a YouTube recording."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import imageio_ffmpeg
import numpy as np
import requests
from scipy import ndimage, signal
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.utils import DownloadError


def read_audio(url, headers=None):
    with requests.get(url, headers=headers, stream=True, timeout=(8, 16)) as response:
        response.raise_for_status()
        data = bytearray()
        for block in response.iter_content(65536):
            data.extend(block)
            if len(data) > 24_000_000:
                raise ValueError("Audio exceeds 24 MB")
    return data


def features(data):
    process = subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-protocol_whitelist",
            "pipe",
            "-i",
            "pipe:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-t",
            "1200",
            "-f",
            "f32le",
            "pipe:1",
        ],
        input=data,
        capture_output=True,
        timeout=30,
        check=True,
    )
    samples = np.frombuffer(process.stdout, dtype="<f4")
    if len(samples) < 15 * 8000:
        raise ValueError("Audio is too short")
    frames = np.lib.stride_tricks.sliding_window_view(samples, 512)[::160]
    window = np.hanning(512)
    edges = np.unique(np.geomspace(3, 250, 44).astype(int))
    bands = []
    for start in range(0, len(frames), 2000):
        power = abs(np.fft.rfft(frames[start : start + 2000] * window, axis=1)) ** 2
        bands.append(
            np.stack(
                [power[:, lo:hi].mean(axis=1) for lo, hi in zip(edges, edges[1:])],
                axis=1,
            )
        )
    smoothed = ndimage.gaussian_filter1d(
        np.log(np.concatenate(bands) + 1e-7), 1, axis=0
    )
    return (smoothed - ndimage.gaussian_filter1d(smoothed, 8, axis=0)).astype("float32")


def compare(preview, recording):
    length = 300  # Six seconds at a 20 ms hop.
    if min(len(preview), len(recording)) < length:
        raise ValueError("Insufficient frames")
    energy = np.r_[0, np.cumsum((recording * recording).sum(axis=1), dtype=np.float64)]
    scores, offsets = [], []
    for fraction in (0.30, 0.65):
        start = int((len(preview) - length) * fraction)
        snippet = preview[start : start + length]
        dot = signal.fftconvolve(recording, snippet[::-1], axes=0, mode="valid").sum(
            axis=1
        )
        norm = (energy[length:] - energy[:-length]) * (snippet * snippet).sum()
        similarity = dot / np.sqrt(np.maximum(norm, 1e-8))
        index = int(np.argmax(similarity))
        scores.append(float(similarity[index]))
        offsets.append((index - start) * 0.02)
    return {
        "match": min(scores) >= 0.72 and abs(offsets[0] - offsets[1]) <= 0.35,
        "scores": [round(x, 3) for x in scores],
        "offsets": [round(x, 2) for x in offsets],
    }


def youtube_audio(url, *, single_attempt=False):
    # Keep extraction and transfer in the same yt-dlp session.
    with TemporaryDirectory(prefix="muzhik-audio-") as directory:
        options = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "cachedir": False,
            "socket_timeout": 6 if single_attempt else 12,
            "retries": 0 if single_attempt else 1,
            "fragment_retries": 0 if single_attempt else 1,
            "max_filesize": 24_000_000,
            "format": "bestaudio[protocol=https]/bestaudio",
            "outtmpl": str(Path(directory) / "track.%(ext)s"),
            "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        }
        if single_attempt:
            options["extractor_retries"] = 0
        with YoutubeDL(options, auto_init=not single_attempt) as client:
            if single_attempt:
                # Web candidates are YouTube videos. Prefer the direct audio stream
                # without fetching HLS/DASH playlists that won't be used.
                client.add_info_extractor(YoutubeIE())
                client.params["extractor_args"] = {"youtube": {"skip": ["hls", "dash"]}}
            try:
                info = client.extract_info(url, download=True)
            except DownloadError as exc:
                message = str(exc).lower()
                if not single_attempt or not (
                    "requested format is not available" in message
                    or "no video formats found" in message
                ):
                    raise
                # Manifest-only recordings still use the normal format selection.
                client.params["extractor_args"] = {}
                info = client.extract_info(url, download=True)
            path = Path(client.prepare_filename(info))
            if not path.is_file() or not 10000 <= path.stat().st_size <= 24_000_000:
                raise ValueError("Audio download incomplete or too large")
            return info, path.read_bytes()


def youtube_features(url):
    _, data = youtube_audio(url)
    return features(data)
