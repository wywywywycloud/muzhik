"""One-way, repeatable import of the legacy completed selections and chart."""

import argparse
import json
from contextlib import closing
from pathlib import Path
import os
import sqlite3

from .pg_store import PostgresStore
from .variants import Variant


def migrate(sqlite_path, chart_path, store):
    chart = json.loads(chart_path.read_text(encoding="utf-8"))
    if len(chart[3]) != 100:
        raise ValueError("Expected 100 tracks in the saved chart")
    with closing(sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        keys = db.execute("SELECT region,track_id FROM completed").fetchall()
        for key in keys:
            variants = [Variant(*row) for row in db.execute("""
                SELECT v.video,v.title,v.channel,v.confidence,p.data,d.data FROM variants v
                JOIN media p USING(region,track_id,video) JOIN media d USING(region,track_id,video)
                WHERE v.region=? AND v.track_id=? AND p.kind='preview' AND d.kind='download'
                ORDER BY v.position""", key)]
            store.save(key, variants)
            for v in variants:
                if (store.media(key, v.id, "preview")[1] != v.clip or
                    store.media(key, v.id, "download")[1] != v.full):
                    raise ValueError(f"Legacy media verification failed for {key}")
    if not store.chart():
        store.publish_chart(chart)
    return len(keys)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("sqlite_path", type=Path)
    parser.add_argument("chart_path", type=Path)
    args = parser.parse_args()
    print("Verified completed tracks:", migrate(args.sqlite_path, args.chart_path,
          PostgresStore(os.environ["MUZHIK_DATABASE_URL"])))
