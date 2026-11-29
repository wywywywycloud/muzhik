"""PostgreSQL persistence for shared selections, media, chart and pending lookups."""

from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from .store import SCHEMA, Summary, VariantStore


CACHE_SCHEMA = "muzhik_cache"


class QueryConnection:
    """Run the shared store's positional SQL with psycopg bindings."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        return self.connection.execute(sql.replace("?", "%s"), params, binary=True)


class PostgresStore(VariantStore):
    def __init__(self, dsn):
        self.dsn = dsn
        with psycopg.connect(dsn) as db:
            db.execute("SELECT pg_advisory_xact_lock(7135509029192)")
            db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(CACHE_SCHEMA)))
            db.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(CACHE_SCHEMA)))
            db.execute(SCHEMA)
            db.execute("""CREATE TABLE IF NOT EXISTS chart (
                          region text PRIMARY KEY, payload jsonb NOT NULL,
                          updated_at timestamptz NOT NULL DEFAULT now())""")
            db.execute("""CREATE TABLE IF NOT EXISTS chart_jobs (
                          region text NOT NULL, track_id bigint NOT NULL, position integer NOT NULL,
                          retry_at timestamptz NOT NULL DEFAULT now(), attempts integer NOT NULL DEFAULT 0,
                          PRIMARY KEY(region, track_id))""")

    @contextmanager
    def _connect(self):
        with psycopg.connect(self.dsn, connect_timeout=5) as db:
            db.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(CACHE_SCHEMA)))
            yield QueryConnection(db)

    def _lock(self, db, key):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                   (f"muzhik:{key[0]}:{key[1]}",))

    def publish_chart(self, chart):
        ids = [int(row["id"]) for row in chart[3]]
        with self._connect() as db:
            db.execute("""INSERT INTO chart(region,payload) VALUES ('ru',?)
                          ON CONFLICT(region) DO UPDATE SET payload=excluded.payload, updated_at=now()""",
                       (Jsonb(chart),))
            db.execute("DELETE FROM chart_jobs WHERE region='ru' AND NOT(track_id=ANY(?))", (ids,))
            db.execute("""INSERT INTO chart_jobs(region,track_id,position)
                          SELECT 'ru', id, rank FROM unnest(?::bigint[]) WITH ORDINALITY AS t(id,rank)
                          WHERE NOT EXISTS (SELECT 1 FROM completed WHERE region='ru' AND track_id=t.id)
                          ON CONFLICT(region,track_id) DO UPDATE SET position=excluded.position""", (ids,))

    def chart(self):
        with self._connect() as db:
            row = db.execute("SELECT payload FROM chart WHERE region='ru'").fetchone()
            return row[0] if row else None

    def next_job(self):
        with self._connect() as db:
            db.execute("DELETE FROM chart_jobs USING completed WHERE chart_jobs.region=completed.region AND chart_jobs.track_id=completed.track_id")
            return db.execute("""SELECT region, track_id FROM chart_jobs WHERE retry_at<=now()
                                 ORDER BY position LIMIT 1""").fetchone()

    def retry_later(self, key):
        with self._connect() as db:
            db.execute("""UPDATE chart_jobs SET attempts=attempts+1,
                          retry_at=now()+ least(360, 10*(attempts+1))*interval '1 minute'
                          WHERE region=? AND track_id=?""", key)

    def visible_choices(self, region, ids):
        if not ids:
            return {}
        with self._connect() as db:
            rows = db.execute("""SELECT track_id,video,title,channel,confidence FROM variants
                                 JOIN completed USING(region,track_id)
                                 WHERE region=? AND track_id=ANY(?) ORDER BY track_id,position""",
                              (region, ids)).fetchall()
        grouped = {}
        for track, *values in rows:
            grouped.setdefault(track, []).append(Summary(*values))
        return {track: next(([v] for v in choices if v.confidence == "audio"), choices)
                for track, choices in grouped.items()}
