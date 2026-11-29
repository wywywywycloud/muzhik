import os
import uuid

import pytest
import psycopg
from psycopg import sql
from muzhik.web import pg_store

from muzhik.web.pg_store import PostgresStore
from muzhik.web.store import LeaseLost
from muzhik.web.variants import Variant


@pytest.fixture
def media_db(monkeypatch):
    dsn = os.getenv("MUZHIK_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires test PostgreSQL")
    schema = "test_media_" + uuid.uuid4().hex
    monkeypatch.setattr(pg_store, "CACHE_SCHEMA", schema)
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as db:
            db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def test_postgres_chart_resolution(media_db):
    dsn = media_db
    store = PostgresStore(dsn)
    key = ("ru", uuid.uuid4().int % (2**60))
    a = Variant("video", "Title", "Artist", "audio", b"preview", b"full")
    rival = PostgresStore(dsn)
    chart = ["Chart", "", "", [{"kind":"song", "id":str(key[1]), "title":"Track"}]]
    store.publish_chart(chart)
    assert rival.chart() == chart
    assert rival.next_job() == key
    assert store.claim(key, "chart")
    assert not rival.claim(key, "page")
    store.stage_preview(key, "chart", a)
    assert not rival.partial(key)[0].download_ready
    assert rival.media(key, "video", "download") is None
    with pytest.raises(LeaseLost):
        rival.stage_first(key, "page", a)
    store.stage_first(key, "chart", a)
    store.save(key, [a], owner="chart")
    assert rival.visible_choices("ru", [key[1]])[key[1]][0].id == "video"
    assert rival.media(key, "video", "download")[1] == b"full"
    store.publish_chart(chart)
    assert store.next_job() is None

def test_legacy_audio_import_and_visible_page_links(media_db, tmp_path, monkeypatch):
    import json
    from muzhik.web.app import app, postgres_store
    from muzhik.web.migrate_media import migrate
    from muzhik.web.store import VariantStore

    audio = Variant("keep", "Upload", "Channel", "audio", b"old-preview", b"old-mp3")
    sqlite_path = tmp_path / "old.sqlite"
    VariantStore(sqlite_path).save(("ru", 1), [audio])
    rows = [{"id": str(i), "kind": "song", "title": f"Track {i}"} for i in range(1, 101)]
    chart_path = tmp_path / "old.json"
    chart_path.write_text(json.dumps(["Chart", "", "", rows]))
    monkeypatch.setenv("MUZHIK_STORAGE", "postgres")
    monkeypatch.setitem(app.config, "DATABASE_URL", media_db)
    postgres_store.cache_clear()
    try:
        store = postgres_store()
        assert migrate(sqlite_path, chart_path, store) == 1
        assert migrate(sqlite_path, chart_path, store) == 1
        assert store.next_job() == ("ru", 2)
        html = app.test_client().get("/").get_data(as_text=True)
        assert 'id="ready-tracks"' in html
        assert '"/media/ru/1/keep/download"' in html
        assert '"/media/ru/1/keep/preview"' in html
    finally:
        postgres_store.cache_clear()
