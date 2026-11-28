import hashlib
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from flask import abort, render_template, request, session


def protect(app):
    allowed_users = {
        int(uid) for uid in os.environ["TELEGRAM_ALLOWED_USERS"].split(",")
    }
    token = os.environ["BOT_TOKEN"].encode()
    secret = hmac.digest(b"WebAppData", token, "sha256")
    app.secret_key = hmac.digest(token, b"musicdl-session-v1", "sha256")
    app.config.update(
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="None",
        SESSION_COOKIE_PARTITIONED=True,
        PERMANENT_SESSION_LIFETIME=14400,
    )

    @app.post("/telegram/login")
    def telegram_login():
        if request.content_length is None or request.content_length > 16384:
            abort(403)
        try:
            pairs = parse_qsl(
                request.get_data(as_text=True),
                strict_parsing=True,
                keep_blank_values=True,
            )
            data = dict(pairs)
            if len(pairs) != len(data):
                abort(403)
            supplied = bytes.fromhex(data.pop("hash"))
            signed = "\n".join(f"{k}={v}" for k, v in sorted(data.items())).encode()
            if not hmac.compare_digest(
                supplied, hmac.digest(secret, signed, hashlib.sha256)
            ):
                abort(403)
            age = time.time() - int(data["auth_date"])
            uid = json.loads(data["user"])["id"]
            if not -30 <= age <= 3600 or uid not in allowed_users:
                abort(403)
        except (ValueError, TypeError, KeyError):
            abort(403)
        session.clear()
        session.permanent = True
        session["uid"] = uid
        return "", 204

    @app.before_request
    def check_access():
        if request.endpoint == "telegram_login" or session.get("uid") in allowed_users:
            return
        if request.endpoint == "home":
            return (
                render_template("telegram_gate.html"),
                200,
                {"Cache-Control": "no-store"},
            )
        abort(403)
