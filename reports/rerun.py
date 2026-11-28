"""Run the installed muzhik against the saved Apple IDs; emit one JSON result per track."""

import argparse
import json
from pathlib import Path

import requests
from ytmusicapi.exceptions import YTMusicError

from muzhik.apple import recordings
from muzhik.matcher import resolve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chart", choices=["us", "uk", "jp"], required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    sample = json.loads(Path(__file__).with_name("sample.json").read_text("utf8"))
    tracks = [t for t in sample if t["chart"] == args.chart][: args.limit]
    for track in tracks:
        try:
            refs = recordings(track["id"], "gb" if args.chart == "uk" else args.chart)
            result = resolve(refs, use_audio=not args.metadata_only)
        except (requests.RequestException, YTMusicError, ValueError, KeyError) as exc:
            result = {"status": "error", "error": str(exc)}
        print(
            json.dumps({"apple_id": track["id"], "rank": track["rank"], **result}),
            flush=True,
        )


if __name__ == "__main__":
    main()
