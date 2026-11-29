import hashlib
from functools import lru_cache
from pathlib import Path
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from flask import abort, render_template, request, session


def protect(app):
    token = os.environ["BOT_TOKEN"].encode()
    if not token:
        raise RuntimeError("BOT_TOKEN is required for Telegram authentication")
    secret = hmac.digest(b"WebAppData", token, "sha256")
    app.secret_key = hmac.digest(token, b"musicdl-session-v1", "sha256")
    app.config.update(
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="None",
        SESSION_COOKIE_PARTITIONED=True,
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=14400,
    )

    assets = {"music.js", "library.js", "pagination.js", "music.css"}

    assets.update(f"fonts/{name}.woff2" for name in ("archivo", "instrument-sans", "martian-mono",
                                                       "martian-mono-cyrillic", "unbounded-cyrillic"))

    @lru_cache(maxsize=9)
    def asset_version(filename):
        return hashlib.sha256((Path(app.static_folder) / filename).read_bytes()).hexdigest()[:16]

    @app.url_defaults
    def version_assets(endpoint, values):
        if endpoint == "static" and values.get("filename") in assets:
            values.setdefault("v", asset_version(values["filename"]))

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
                supplied, hmac.digest(secret, signed, "sha256")
            ):
                abort(403)
            age = time.time() - int(data["auth_date"])
            user = json.loads(data["user"])
            uid = user["id"]
            if not -30 <= age <= 3600 or type(uid) is not int or not 0 < uid < 2**52:
                abort(403)
        except (ValueError, TypeError, KeyError):
            abort(403)
        session.clear()
        session.permanent = True
        session["uid"] = uid
        # A presentation hint only. Authentication and recipient come from signed data.
        session["telegram_client"] = bool(request.headers.get("X-Muzhik-Telegram-Platform"))
        for key in ("first_name", "username"):
            value = user.get(key)
            if isinstance(value, str):
                session[key] = value[:128]
        return "", 204

    @app.before_request
    def check_access():
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("Origin")
            if ((origin is not None and origin != request.host_url.rstrip("/"))
                    or request.headers.get("Sec-Fetch-Site") == "cross-site"):
                abort(403)
        if request.method in {"GET", "HEAD"} and request.path in {"/", "/playlists", "/profile"}:
            if not session.get("uid") or request.args.get("telegram_launch") == "1":
                return render_template("telegram_gate.html"), 403
        if request.endpoint == "telegram_login" or session.get("uid"):
            return
        abort(403)

    @app.after_request
    def private_response(response):
        filename = (request.view_args or {}).get("filename")
        if (request.endpoint == "static" and filename in assets and response.status_code in (200, 304)
                and request.args.get("v") == asset_version(filename)):
            response.cache_control.no_cache = None
            response.cache_control.max_age = 86400
        else:
            response.cache_control.no_store = True
        response.cache_control.private = True
        response.vary.add("Cookie")
        return response
