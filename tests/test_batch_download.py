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


def test_telegram_delivery_uses_session_owner_and_records_only_confirmed_files(tmp_path, monkeypatch, mocker):
    monkeypatch.setitem(web.app.config, "VARIANT_DB", tmp_path / "send.sqlite")
    monkeypatch.setitem(web.app.config, "SECRET_KEY", "test")
    monkeypatch.setenv("BOT_TOKEN", "test-token")
    history = mocker.patch.object(web, "record_downloads")
    post = mocker.patch.object(web.requests, "post")
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"ok": True}
    row = {"trackName": "Song", "artistName": "Artist", "collectionName": "Album"}
    full = tagged_mp3(b"full", catalogue_tags(row, "us", 11))
    store = web.variant_store(web.app.config["VARIANT_DB"])
    store.save(("us", 11), [Variant("first", "source", "channel", "audio", b"preview", full)])
    url = "/media/us/11/first/download"
    headers = {"Origin": "http://localhost", "X-Muzhik-Delivery": "telegram"}
    with web.app.test_client() as client:
        assert client.post(url, headers=headers).status_code == 403
        with client.session_transaction() as signed:
            signed["uid"] = 123
        assert client.post(url).status_code == 403
        assert client.post(url, headers=dict(headers, Origin="https://foreign.example")).status_code == 403
        post.assert_not_called()
        assert client.post(url, headers=headers, json={"chat_id": 456}).json == {"ok": True}
        assert post.call_args.args[0].endswith("/sendAudio")
        assert post.call_args.kwargs["data"] == {"chat_id": 123, "title": "Song", "performer": "Artist"}
        assert post.call_args.kwargs["files"]["audio"] == ("Artist - Song.mp3", full, "audio/mpeg")
        assert history.call_count == 1
        link = client.post("/api/downloads/batch", json={"tracks": [dict(region="us", id=11, video="first")]}).json["url"]
        with client.session_transaction() as signed:
            signed["uid"] = 456
        assert client.post(link, headers=headers).status_code == 403
        with client.session_transaction() as signed:
            signed["uid"] = 123
        assert client.post(link, headers=headers).json == {"ok": True}
        assert post.call_args.args[0].endswith("/sendDocument")
        assert history.call_count == 2
        post.return_value.status_code = 429
        assert client.post(url, headers=headers).status_code == 429
        monkeypatch.setattr(web, "TELEGRAM_FILE_LIMIT", 2)
        assert client.post(url, headers=headers).status_code == 413
        assert client.post(link, headers=headers).status_code == 413
        assert post.call_count == 3 and history.call_count == 2


def test_telegram_apple_preview_is_a_document_and_doesnt_record_download(monkeypatch, mocker):
    monkeypatch.setitem(web.app.config, "SECRET_KEY", "test")
    monkeypatch.setenv("BOT_TOKEN", "test-token")
    history = mocker.patch.object(web, "record_downloads")
    post = mocker.patch.object(web.requests, "post")
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"ok": True}
    apple = mocker.Mock(content=b'<script id="schema:song">{"name":"Song","audio":{"audio":'
                               b'{"contentUrl":"https://audio-ssl.itunes.apple.com/example"}}}</script>')
    audio = mocker.Mock(content=b"0000ftypaudio", is_redirect=False)
    mocker.patch.object(web.requests, "get", side_effect=[apple, audio])
    with web.app.test_client() as client:
        with client.session_transaction() as signed:
            signed["uid"] = 321
        response = client.post("/preview/us/123", headers={
            "X-Muzhik-Delivery": "telegram", "Origin": "http://localhost",
        })
    assert response.json == {"ok": True}
    assert post.call_args.args[0].endswith("/sendDocument")
    assert post.call_args.kwargs["files"]["document"] == ("Song (preview).m4a", audio.content, "audio/mp4")
    history.assert_not_called()
