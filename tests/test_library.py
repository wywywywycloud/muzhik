"""PostgreSQL acceptance tests in a disposable schema of the selected test DB."""

from concurrent.futures import ThreadPoolExecutor
import os
from uuid import uuid4

from flask import Flask
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from muzhik.web.library import initialize_library, library_bp, record_downloads


@pytest.fixture
def library():
    dsn = os.getenv("MUZHIK_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires MUZHIK_TEST_DATABASE_URL")
    schema = "muzhik_test_" + uuid4().hex
    with psycopg.connect(dsn) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    app = Flask(__name__)
    app.secret_key = os.urandom(32)
    app.config["DATABASE_URL"] = make_conninfo(dsn, options=f"-c search_path={schema}")
    app.register_blueprint(library_bp)
    try:
        yield app
    finally:
        with psycopg.connect(dsn) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def user(app, uid):
    client = app.test_client()
    with client.session_transaction() as s:
        s["uid"] = uid
    return client


def song(n, region="us"):
    return dict(region=region, id=n, title=f"Song {n}", artist="Artist",
                album="Album", artwork="https://is1-ssl.mzstatic.com/art.jpg")


def test_downloads_and_playlists_are_private_and_durable(library):
    a, b = user(library, 1234), user(library, 5678)
    blank = [{"id": "downloads", "name": "Downloads", "count": 0}]
    assert a.get("/api/playlists").json["playlists"] == blank
    assert b.get("/api/playlists/downloads").json["tracks"] == []
    items = [song(2), song(1), song(2)]
    created = a.post("/api/playlists", json={"name": "My songs", "tracks": items})
    assert created.status_code == 201
    url = "/api/playlists/" + created.json["id"]
    assert a.post(url + "/tracks", json={"tracks": [song(1), song(2, "jp")]}).status_code == 200
    assert a.get(url).json["tracks"] == [song(2), song(1), song(2, "jp")]
    assert b.get(url).status_code == 404
    assert b.post(url + "/tracks", json={"tracks": [song(3)]}).status_code == 404
    assert b.post("/api/playlists", json={"name": "My songs"}).status_code == 201
    assert a.post("/api/playlists", json={"name": "my songs"}).status_code == 409
    assert a.post("/api/playlists", json={"name": " DOWNLOADS "}).status_code == 409
    assert a.post("/api/playlists/downloads/tracks", json={"tracks": items}).status_code == 403
    with library.app_context():
        record_downloads(1234, items)
        record_downloads(1234, [song(1)])
    assert a.get("/api/playlists/downloads").json["tracks"] == [song(1), song(2)]
    assert b.get("/api/playlists/downloads").json["tracks"] == []
    # Fresh app, worker and browser session use the same persisted records.
    other = Flask(__name__)
    other.config.update(SECRET_KEY=os.urandom(32), DATABASE_URL=library.config["DATABASE_URL"])
    other.register_blueprint(library_bp)
    initialize_library.cache_clear()
    assert user(other, 1234).get("/api/playlists").json["playlists"] == [
        {"id": "downloads", "name": "Downloads", "count": 2},
        {"id": created.json["id"], "name": "My songs", "count": 3},
    ]


def test_batch_is_atomic_concurrent_and_validated(library):
    client = user(library, 42)
    reply = client.post("/api/playlists", json={"name": "Invalid", "tracks": [song(1), song(-1)]})
    assert reply.status_code == 400
    assert len(client.get("/api/playlists").json["playlists"]) == 1
    url = "/api/playlists/" + client.post("/api/playlists", json={"name": "Batch"}).json["id"]
    def submit(i):
        return user(library, 42).post(url + "/tracks", json={"tracks": [song(9), song(i)]}).status_code
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(submit, (1, 2, 3, 4))) == [200] * 4
    rows = client.get(url).json["tracks"]
    assert rows[0] == song(9)
    assert sorted(x["id"] for x in rows) == [1, 2, 3, 4, 9]
    for invalid in ([song(100)] * 101, [song(100), song(True)], [], [{"id": 5}],
                    [song(8) | {"artwork": "javascript:alert(1)"}]):
        assert client.post(url + "/tracks", json={"tracks": invalid}).status_code == 400
    assert client.get(url).json["tracks"] == rows


def test_session_and_request_boundaries(library):
    guest = library.test_client()
    assert guest.get("/api/playlists").status_code == 403
    assert guest.post("/api/playlists", json={"uid": 42, "name": "Test"}).status_code == 403
    client = user(library, 42)
    assert client.post("/api/playlists", data={"name": "Test"}).status_code == 415
    assert client.post("/api/playlists", headers={"Origin": "https://example.invalid"},
                       json={"name": "Test"}).status_code == 403
    assert client.get("/api/playlists/999999999999999999999999999").status_code == 404
    assert client.get("/api/playlists").cache_control.no_store

def test_playlist_page_only_loads_visible_tracks(library):
    from muzhik.web.library import read_contents

    client = user(library, 1234)
    tracks = [song(i) for i in range(1, 27)]
    pid = client.post("/api/playlists", json={"name": "Long", "tracks": tracks}).json["id"]
    with library.app_context():
        middle = read_contents(1234, pid, 2)
        assert (middle["page"], middle["pages"], middle["tracks"]) == (2, 3, tracks[12:24])
        assert read_contents(1234, pid, 999)["tracks"] == tracks[24:]
        assert read_contents(1234, pid, 0)["tracks"] == tracks[:12]
