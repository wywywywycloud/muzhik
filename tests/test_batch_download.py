from io import BytesIO
from zipfile import ZipFile

from muzhik.web import app as web
from muzhik.web.mp3_tags import catalogue_tags, tagged_mp3
from muzhik.web.variants import Variant


def test_downloads_count_only_served_files_and_completed_archives(tmp_path, monkeypatch, mocker):
    monkeypatch.setitem(web.app.config, "VARIANT_DB", tmp_path / "media.sqlite")
    monkeypatch.setitem(web.app.config, "SECRET_KEY", "isolated-test")
    history = mocker.patch.object(web, "record_downloads")
    store = web.variant_store(web.app.config["VARIANT_DB"])
    for n in (11, 12):
        row = {"trackName": "Song", "artistName": "Artist", "collectionName": "Album"}
        full = tagged_mp3(str(n).encode(), catalogue_tags(row, "us", n))
        store.save(("us", n), [Variant("first", "source", "channel", "audio", b"preview", full)])
    tracks = [dict(region="us", id=n, video="first") for n in (11, 12, 11)]
    with web.app.test_client() as client:
        assert client.post("/api/downloads/batch", json={"tracks": tracks}).status_code == 403
        with client.session_transaction() as signed:
            signed["uid"] = 123
        assert client.get("/media/us/11/first/preview").data == b"preview"
        assert client.head("/media/us/11/first/download").status_code == 200
        bad = client.post("/api/downloads/batch", json={"tracks": [tracks[0], dict(tracks[1], video="missing")]})
        assert bad.status_code == 409
        history.assert_not_called()
        link = client.post("/api/downloads/batch", json={"tracks": tracks}).json["url"]
        with client.session_transaction() as signed:
            signed["uid"] = 456
        assert client.get(link).status_code == 403
        history.assert_not_called()
        with client.session_transaction() as signed:
            signed["uid"] = 123
        bundle = client.get(link)
        assert bundle.status_code == 200
        with ZipFile(BytesIO(bundle.data)) as archive:
            assert archive.namelist() == ["Artist - Song.mp3", "Artist - Song (2).mp3"]
            assert [archive.read(name)[-2:] for name in archive.namelist()] == [b"11", b"12"]
        uid, recorded = history.call_args.args
        assert uid == 123 and [t["id"] for t in recorded] == [11, 12]
        assert client.get("/media/us/11/first/download").status_code == 200
        assert history.call_count == 2 and history.call_args.args[1][0]["album"] == "Album"
