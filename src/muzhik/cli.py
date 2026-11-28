import argparse
import json
import re
import sys

import requests
from ytmusicapi.exceptions import YTMusicError

from . import apple
from .matcher import resolve


def country(value):
    if not re.fullmatch("[A-Za-z]{2}", value):
        raise argparse.ArgumentTypeError("Ожидается двухбуквенный код страны.")
    return value.lower()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="muzhik", description="Поиск треков Apple Music на YouTube"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="Найти трек в каталоге Apple Music")
    search.add_argument("query")
    search.add_argument("--country", type=country, default="us")
    search.add_argument(
        "--limit", type=int, choices=range(1, 51), metavar="1..50", default=10
    )
    match = commands.add_parser("match", help="Подобрать запись на YouTube")
    match.add_argument("track", help="Apple Music URL или числовой ID")
    match.add_argument("--country", type=country)
    match.add_argument(
        "--metadata-only", action="store_true", help="Проверять только метаданные"
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "search":
            result = apple.search(args.query, args.country, args.limit)
        else:
            item, region = apple.track_id(args.track, args.country)
            result = resolve(
                apple.recordings(item, region), use_audio=not args.metadata_only
            )
            result.update(apple_id=item, country=region)
    except (requests.RequestException, YTMusicError, ValueError, KeyError) as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=True),
            file=sys.stderr,
        )
        return 1
    print(
        json.dumps(
            result,
            ensure_ascii=not sys.stdout.isatty()
            and sys.stdout.encoding not in ("utf-8", "utf8"),
            indent=2,
        )
    )
    if args.command == "match":
        return {"metadata": 0, "audio": 0, "review": 2, "not_found": 2, "error": 1}[
            result["status"]
        ]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
