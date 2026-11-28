import hmac
import json
from pathlib import Path
import time
from urllib.parse import urlencode

import pytest
from flask import Flask, jsonify, session

from muzhik.web import telegram_access


TEST_TOKEN = "test-only-bot-token"


def signed_init(uid, name="Вера", *, timestamp=None, token=TEST_TOKEN):
    fields = {
        "auth_date": str(int(time.time()) if timestamp is None else timestamp),
        "user": json.dumps({"id": uid, "first_name": name, "username": "test_user"}, ensure_ascii=False),
    }
    text = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", token.encode(), "sha256")
    return urlencode(dict(fields, hash=hmac.digest(key, text.encode(), "sha256").hex()))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", TEST_TOKEN)
    templates = Path(telegram_access.__file__).parent / "templates"
    app = Flask(__name__, template_folder=str(templates))
    telegram_access.protect(app)

    @app.get("/")
    def home():
        return "private content"

    @app.route("/api/library", methods=["GET", "POST"])
    def library():
        return jsonify(uid=session["uid"], name=session["first_name"], username=session["username"])

    return app.test_client()


@pytest.mark.parametrize("path", ["/", "/playlists", "/profile", "/api/library", "/media/us/1/video/download",
                                  "/api/variants/us/1", "/preview/us/1", "/static/music.js"])
def test_guests_receive_403_without_user_content(client, path):
    response = client.get(path)
    assert response.status_code == 403
    assert response.cache_control.no_store and response.cache_control.private
    assert b"private content" not in response.data
    assert (b"/telegram/login" in response.data) == (path in {"/", "/playlists", "/profile"})


def test_verified_login_uses_only_signed_user_and_can_switch_account(client):
    response = client.post("/telegram/login", data=signed_init(9876543210))
    assert response.status_code == 204
    cookie = response.headers["Set-Cookie"]
    assert all(value in cookie for value in ("Secure", "HttpOnly", "Partitioned", "SameSite=None"))
    assert client.get("/api/library?uid=1").json == dict(uid=9876543210, name="Вера", username="test_user")
    assert client.post("/telegram/login", data=signed_init(42, "Никита")).status_code == 204
    assert client.get("/api/library").json["uid"] == 42
    client.delete_cookie("session")
    assert client.get("/api/library").status_code == 403


@pytest.mark.parametrize("payload", [
    lambda: signed_init(42, token="different-test-bot"), lambda: signed_init(42, timestamp=1),
    lambda: signed_init(42, timestamp=int(time.time()) + 180), lambda: signed_init(True),
    lambda: signed_init(42) + "&auth_date=1", lambda: "not-an-init-data",
])
def test_invalid_launch_does_not_create_a_session(client, payload):
    assert client.post("/telegram/login", data=payload()).status_code == 403
    assert client.get("/api/library").status_code == 403


def test_browser_writes_must_be_same_origin(client):
    origin = {"Origin": "https://different.example"}
    assert client.post("/telegram/login", data=signed_init(1), headers=origin).status_code == 403
    assert client.post("/telegram/login", data=signed_init(1)).status_code == 204
    assert client.post("/api/library", json={}, headers=origin).status_code == 403
    assert client.post("/api/library", json={}, headers={"Origin": "http://localhost"}).status_code == 200
