"""Apple Music mini app, adapted from the deployed musicdl interface."""

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from functools import lru_cache, wraps
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep, time
from threading import Condition, Event, Lock, Thread, local
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import requests
from bs4 import BeautifulSoup
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from ytmusicapi.exceptions import YTMusicError

from .variants import find_variants
from .mp3_tags import catalogue_tags, download_filename, tagged_mp3, track_details
from .library import library_bp, read_contents, record_downloads
from .store import VariantStore, LeaseLost
from .pg_store import PostgresStore
from .. import apple

app = Flask(__name__)
app.config["DATABASE_URL"] = os.getenv("MUZHIK_DATABASE_URL")
app.register_blueprint(library_bp)
data_dir = Path(
    os.environ.get("LOCALAPPDATA")
    or os.environ.get("XDG_DATA_HOME")
    or Path.home() / ".local" / "share"
)
app.config["VARIANT_DB"] = os.getenv("MUZHIK_CACHE_DB") or (
    data_dir / "muzhik" / "variants.sqlite3"
)
app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1"]
if os.getenv("PUBLIC_HOST"):
    from .telegram_access import protect

    @app.before_request
    def canonical_launch():
        origin = os.getenv("MUZHIK_LAUNCH_ORIGIN")
        if (origin and request.method == "GET" and request.path in {"/", "/playlists", "/profile"}
                and request.host_url.rstrip("/") != origin):
            return redirect(origin + request.full_path.removesuffix("?"), code=307)

    protect(app)
    app.config["TRUSTED_HOSTS"].extend(os.environ["PUBLIC_HOST"].split(","))
FEATURED = "https://music.apple.com/ru/playlist/top-100-russia/pl.728bd30a9247487c80a483f4168a9dcd"
app.config["CHART_FILE"] = os.getenv("MUZHIK_CHART_FILE")
PAGE_SIZE = 12
prepared = OrderedDict()
cache_lock = Condition()
workers = ThreadPoolExecutor(max_workers=2)


@dataclass
class Lookup:
    stage: str = "searching"
    background: bool = False
    choices: tuple = ()
    error: str = ""
    finished_at: float = 0
    done: Event = field(default_factory=Event)


@lru_cache(maxsize=1)
def variant_store(path):
    return VariantStore(path)


@lru_cache(maxsize=1)
def postgres_store():
    return PostgresStore(app.config["DATABASE_URL"])


def current_store():
    if os.getenv("MUZHIK_STORAGE") == "postgres":
        return postgres_store()
    return variant_store(app.config["VARIANT_DB"])


@app.errorhandler(psycopg.Error)
@app.errorhandler(sqlite3.Error)
def storage_unavailable(exc):
    app.logger.error("Variant database unavailable", exc_info=exc)
    return jsonify(error="Хранилище подборок временно недоступно."), 503


def run_lookup(key, lookup, store):
    owner = uuid4().hex
    stop_heartbeat = Event()
    claimed = False
    heartbeat = None

    def renew():
        while not stop_heartbeat.wait(30):
            try:
                if not store.claim(key, owner):
                    return
            except (psycopg.Error, sqlite3.Error):
                app.logger.exception("Could not renew variant lookup lease")

    def progress(stage, first):
        if stage == "preview_ready":
            store.stage_preview(key, owner, first)
        elif first is not None:
            store.stage_first(key, owner, first)
        elif stage == "preparing" and lookup.stage == "preview_ready":
            store.clear_preview(key, owner)
        with cache_lock:
            if first is not None:
                lookup.choices = (first,)
            elif stage == "preparing" and lookup.stage == "preview_ready":
                lookup.choices = ()
            lookup.stage = stage
            cache_lock.notify_all()

    try:
        while not (claimed := store.claim(key, owner)):
            choices = store.summary(key)
            if choices:
                break
            partial = store.partial(key)
            with cache_lock:
                if partial != lookup.choices:
                    lookup.choices = partial
                    lookup.stage = (
                        "first_ready" if partial and partial[0].download_ready
                        else "preview_ready" if partial else "preparing"
                    )
                    cache_lock.notify_all()
            sleep(0.3)
        if claimed:
            heartbeat = Thread(target=renew, name="variant-lease", daemon=True)
            heartbeat.start()
            choices = find_variants(*key, on_progress=progress)
            if choices:
                store.save(key, choices, owner=owner)
                choices = store.summary(key)
        with cache_lock:
            lookup.choices = tuple(choices)
    except (psycopg.Error, sqlite3.Error, OSError, LeaseLost):
        app.logger.exception("Could not persist variant lookup")
        with cache_lock:
            lookup.choices = ()
            lookup.error = "Не удалось сохранить подборку. Попробуйте ещё раз."
    except Exception as exc:
        if not isinstance(exc, (requests.RequestException, YTMusicError, ValueError)):
            app.logger.exception("Variant lookup failed")
        with cache_lock:
            lookup.choices = ()
            lookup.error = "Не удалось получить данные Apple Music или YouTube. Попробуйте ещё раз."
    finally:
        stop_heartbeat.set()
        if heartbeat:
            heartbeat.join()
        if claimed:
            try:
                store.release(key, owner)
            except (psycopg.Error, sqlite3.Error):
                app.logger.exception("Could not release variant lookup lease")
        with cache_lock:
            lookup.stage = "done"
            lookup.finished_at = monotonic()
            lookup.done.set()
            cache_lock.notify_all()
            prepared.move_to_end(key)
            finished = [k for k, v in prepared.items() if v.done.is_set()]
            for old in finished[:-6]:
                del prepared[old]


@app.get("/api/variants/<region>/<int:track_id>")
def variants(region, track_id):
    if not re.fullmatch("[a-z]{2}", region) or not 0 < track_id < 2**63:
        abort(404)
    key = (region, track_id)
    background = request.args.get("background") == "1"
    store = current_store()
    with cache_lock:
        lookup = prepared.get(key)
        if lookup is None or (lookup.done.is_set() and not lookup.choices):
            saved = store.summary(key)
            if saved:
                lookup = Lookup(stage="done", choices=saved)
                lookup.done.set()
            elif lookup is None or monotonic() - lookup.finished_at > 10:
                # Leave a worker available for an explicit play or download request.
                active = [item for item in prepared.values() if not item.done.is_set()]
                if len(active) >= 2 or (background and any(item.background for item in active)):
                    return jsonify(
                        error="Сервер занят подбором. Попробуйте чуть позже."
                    ), 429, {"Retry-After": "2"}
                lookup = prepared[key] = Lookup(background=background)
                workers.submit(run_lookup, key, lookup, store)
        if prepared.get(key) is lookup:
            prepared.move_to_end(key)
    # An interactive job already owns this song. The page queue can advance.
    if request.args.get("progress") != "1" and not (background and not lookup.background):
        lookup.done.wait()
    after = request.args.get("after")
    after_video = request.args.get("after_video")

    def changed():
        video = lookup.choices[0].id if lookup.choices else ""
        return lookup.stage != after or (after_video is not None and video != after_video)

    with cache_lock:
        if request.args.get("progress") == "1" and after and lookup.stage != "done":
            cache_lock.wait_for(changed, timeout=5)
        stage, choices, error = lookup.stage, lookup.choices, lookup.error
    if error:
        return jsonify(error=error), 502
    response = jsonify(
        stage=stage,
        variants=variant_links(region, track_id, choices),
    )
    response.status_code = 200 if stage == "done" else 202
    response.cache_control.no_store = True
    return response


def variant_links(region, track_id, choices):
    return [
        dict(
            id=v.id,
            title=v.title,
            channel=v.channel,
            confidence=v.confidence,
            preview=url_for(
                "media",
                region=region,
                track_id=track_id,
                video=v.id,
                kind="preview",
            ),
            download=url_for(
                "media",
                region=region,
                track_id=track_id,
                video=v.id,
                kind="download",
            ) if v.download_ready else None,
        )
        for v in choices
    ]


def visible_links(rows, region=None):
    if os.getenv("MUZHIK_STORAGE") != "postgres":
        return {}
    groups = {}
    for row in rows:
        if row.get("kind", "song") == "song":
            groups.setdefault(row.get("region", region), []).append(int(row["id"]))
    return {url_for("variants", region=r, track_id=t): variant_links(r, t, choices)
            for r, ids in groups.items() for t, choices in postgres_store().visible_choices(r, ids).items()}


app.extensions["visible_variant_links"] = visible_links


TELEGRAM_FILE_LIMIT = 49 * 1024 * 1024


def telegram_delivery():
    return request.method == "POST" and request.headers.get("X-Muzhik-Delivery") == "telegram"


def check_delivery():
    if (not telegram_delivery() or not session.get("uid")
            or request.headers.get("Origin") != request.host_url.rstrip("/")
            or request.headers.get("Sec-Fetch-Site") == "cross-site"):
        abort(403)


@app.errorhandler(HTTPException)
def delivery_error(error):
    if telegram_delivery():
        return jsonify(error=error.description), error.code
    return error


def deliver_file(file, length, filename, mimetype, track=None):
    if length > TELEGRAM_FILE_LIMIT:
        abort(413, "Файл больше 49 МБ. Для архива выберите меньше треков.")
    token = os.getenv("BOT_TOKEN")
    if not token:
        abort(503, "Отправка в Telegram временно недоступна.")
    method, field = ("sendAudio", "audio") if track else ("sendDocument", "document")
    fields = {"chat_id": session["uid"]}
    if track:
        fields.update(title=track["title"], performer=track["artist"])
    try:
        result = requests.post(
            f"https://api.telegram.org/bot{token}/{method}",
            data=fields, files={field: (filename, file, mimetype)},
            timeout=(5, 60), allow_redirects=False,
        )
        if result.status_code == 403 or (result.status_code == 400 and
                "chat not found" in result.text.lower()):
            abort(403, "Откройте или разблокируйте чат с ботом, нажмите «Старт» и повторите отправку.")
        if result.status_code == 429:
            abort(429, "Telegram ограничил частоту отправки. Попробуйте чуть позже.")
        payload = result.json() if result.status_code == 200 else None
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            abort(502, "Telegram не подтвердил отправку файла.")
    except (requests.RequestException, ValueError):
        abort(502, "Не удалось подтвердить отправку. Проверьте чат с ботом.")
    return jsonify(ok=True)


@app.route("/media/<region>/<int:track_id>/<video>/<kind>", methods=["GET", "POST"])
def media(region, track_id, video, kind):
    if request.method == "POST":
        check_delivery()
    if (
        kind not in ("preview", "download")
        or not re.fullmatch("[a-z]{2}", region)
        or not 0 < track_id < 2**63
    ):
        abort(404)
    if kind == "preview":
        saved = current_store().media((region, track_id), video, kind)
        if not saved:
            abort(410, "Подбор устарел. Откройте варианты трека заново.")
        if telegram_delivery():
            return deliver_file(saved[1], len(saved[1]), "preview.wav", "audio/wav")
        return send_file(
            BytesIO(saved[1]), mimetype="audio/wav", download_name="preview.wav"
        )
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        abort(403)
    track, data = saved_download(region, track_id, video)
    if telegram_delivery():
        response = deliver_file(data, len(data), download_filename(track), "audio/mpeg", track)
        record_downloads(session["uid"], [track])
        return response
    response = send_file(BytesIO(data), mimetype="audio/mpeg", as_attachment=True,
                         download_name=download_filename(track))
    if session.get("uid") and request.method == "GET" and response.status_code in (200, 206):
        record_downloads(session["uid"], [track])
    return response


def saved_download(region, track_id, video):
    store = current_store()
    saved = store.media((region, track_id), video, "download")
    if not saved:
        abort(410, "Подбор устарел. Откройте варианты трека заново.")
    _, data = saved
    track = track_details(data, region, track_id)
    if track is None:
        original = data
        try:
            row = apple.recordings(str(track_id), region)[0].catalogue
            data = tagged_mp3(data, catalogue_tags(row, region, track_id))
        except (requests.RequestException, ValueError):
            abort(503, "Не удалось загрузить данные трека из Apple Music. Попробуйте ещё раз.")
        store.update_download((region, track_id), video, original, data)
        track = track_details(data, region, track_id)
    return track, data


def first_download(region, ident):
    store = current_store()
    key = (region, ident)
    choices = store.summary(key) or store.partial(key)
    if choices and choices[0].download_ready:
        return choices[0].id
    return None


@app.route("/api/downloads/batch", methods=["GET", "POST"])
def batch_download():
    uid = session.get("uid")
    if not uid:
        abort(403)
    tickets = URLSafeTimedSerializer(app.secret_key, salt="muzhik-private-zip-v1")
    delivery = telegram_delivery()
    if delivery:
        check_delivery()
    if request.method in {"GET", "HEAD"} or delivery:
        try:
            owner, selections = tickets.loads(request.args.get("ticket", ""), max_age=600)
        except BadSignature:
            abort(403)
        if owner != uid or request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)
        return zip_download(uid, selections)
    request.max_content_length = 64 * 1024
    body = request.get_json()
    items = body.get("tracks") if isinstance(body, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        return jsonify(error="Выберите от 1 до 100 треков."), 400
    selections = {}
    for item in items:
        if not isinstance(item, dict):
            abort(400)
        region, ident, video = item.get("region"), item.get("id"), item.get("video")
        if (not isinstance(region, str) or not re.fullmatch("[a-z]{2}", region)
                or not re.fullmatch("[0-9]{1,19}", str(ident)) or not 0 < int(ident) < 2**63
                or not isinstance(video, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", video)):
            abort(400)
        key = (region, int(ident))
        if key not in selections and first_download(*key) != video:
            return jsonify(error="Один из треков ещё не готов. Попробуйте скачать ещё раз."), 409
        selections[key] = True
    ticket = tickets.dumps([uid, list(selections)])
    return jsonify(url=url_for("batch_download", ticket=ticket))


def zip_download(uid, selections):
    archive = tempfile.TemporaryFile()
    tracks, names = [], set()
    try:
        with zipfile.ZipFile(archive, "w") as bundle:
            for region, ident in selections:
                video = first_download(region, ident)
                if not video:
                    abort(410, "Не удалось найти подготовленный трек.")
                track, audio = saved_download(region, ident, video)
                if telegram_delivery() and archive.tell() + len(audio) > TELEGRAM_FILE_LIMIT:
                    abort(413, "Архив больше 49 МБ. Выберите меньше треков.")
                name = original_name = download_filename(track)
                n = 1
                while name.casefold() in names:
                    n += 1
                    name = f"{original_name[:-4]} ({n}).mp3"
                names.add(name.casefold())
                bundle.writestr(name, audio)
                tracks.append(track)
        length = archive.tell()
        archive.seek(0)
        if telegram_delivery():
            response = deliver_file(archive, length, "muzhik-tracks.zip", "application/zip")
            archive.close()
            record_downloads(uid, tracks)
            return response
        response = send_file(archive, mimetype="application/zip", as_attachment=True,
                             download_name="muzhik-tracks.zip", conditional=False)
        response.content_length = length
        if request.method == "GET":
            record_downloads(uid, tracks)
        return response
    except BaseException:
        archive.close()
        raise


def music_url(value):
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "music.apple.com":
        raise ValueError("Нужна ссылка с music.apple.com.")
    return value


def links(item, key):
    return ", ".join(
        link["title"] for link in (item.get(key) or []) if link.get("title")
    )


def catalogue_cache(function):
    # Coalesce misses for the same query without queuing unrelated searches.
    cached = lru_cache(maxsize=128)(function)
    pending = {}
    lock = Lock()

    @wraps(function)
    def read(*key):
        with lock:
            future = pending.get(key)
            if future is None:
                future = pending[key] = Future()
                owner = True
            else:
                owner = False
        if not owner:
            return future.result()
        try:
            result = cached(*key)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with lock:
                del pending[key]

    return read


_catalogue_http = local()
_catalogue_script = re.compile(
    rb"""<script\b[^>]*?\s+id\s*=\s*["']serialized-server-data["'][^>]*>(.*?)</script\s*>""",
    re.IGNORECASE | re.DOTALL,
)


def catalogue_session():
    if not hasattr(_catalogue_http, "session"):
        _catalogue_http.session = requests.Session()
    return _catalogue_http.session


@catalogue_cache
def fallback_songs(q, region, cache_period):
    return apple.search(q, region, 50, timeout=(2, 4))


@catalogue_cache
def read_page(url, term, cache_period):
    response = catalogue_session().get(
        url,
        params={"term": term} if term else None,
        timeout=(2, 4) if term else (5, 18),
        allow_redirects=False,
    )
    if response.is_redirect:
        raise ValueError("Откройте ссылку в Apple Music и вставьте конечный адрес.")
    response.raise_for_status()
    match = _catalogue_script.search(response.content)
    if match:
        payload = match[1]
    else:
        tag = BeautifulSoup(response.content, "html.parser").select_one("#serialized-server-data")
        if not tag:
            raise ValueError("Apple не вернула данные страницы.")
        payload = tag.get_text()
    data = json.loads(payload)["data"][0]["data"]
    title, artist, artwork = term, "", ""
    rows = []
    seen = set()
    for section in data.get("sections", []):
        for item in section.get("items", []):
            art = (item.get("artwork") or {}).get("dictionary", {}).get("url", "")
            art = art.replace("{w}", "320").replace("{h}", "320").replace("{f}", "jpg")
            if section["itemKind"] == "containerDetailHeaderLockup":
                title, artist, artwork = (
                    item.get("title"),
                    links(item, "subtitleLinks"),
                    art,
                )
                continue
            desc = item.get("contentDescriptor") or {}
            kind, ident = desc.get("kind"), desc.get("identifiers", {}).get(
                "storeAdamID"
            )
            if kind not in ("song", "album", "playlist", "musicVideo") or not ident:
                continue
            if not term and section["itemKind"] != "trackLockup":
                continue
            if term and (kind, ident) in seen:
                continue
            seen.add((kind, ident))
            rows.append(
                dict(
                    kind=kind,
                    id=ident,
                    title=item.get("title")
                    or links(item, "titleLinks")
                    or item.get("headline"),
                    artist=links(item, "subtitleLinks") or item.get("artistName"),
                    album=links(item, "tertiaryLinks"),
                    artwork=art,
                    url=desc.get("url", ""),
                )
            )
    return title, artist, artwork, rows


@app.route("/preview/<region>/<int:track_id>", methods=["GET", "POST"])
def download_preview(region, track_id):
    if request.method == "POST":
        check_delivery()
    if not re.fullmatch("[a-z]{2}", region):
        abort(404)
    try:
        page = requests.get(
            f"https://music.apple.com/{region}/song/_/{track_id}", timeout=(5, 18)
        )
        page.raise_for_status()
        schema = BeautifulSoup(page.content, "html.parser").find(
            "script", id="schema:song"
        )
        if not schema:
            abort(404, "Для этого трека превью недоступно.")
        song = json.loads(schema.get_text())
        recording = song.get("audio") or {}
        url = (recording.get("audio") or {}).get("contentUrl", "")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "audio-ssl.itunes.apple.com":
            abort(404, "Для этого трека превью недоступно.")
        audio = requests.get(url, timeout=(5, 25), allow_redirects=False)
        audio.raise_for_status()
        if audio.is_redirect or audio.content[4:8] != b"ftyp":
            abort(502, "Apple не вернула аудиофайл.")
    except (requests.RequestException, ValueError):
        abort(502, "Не удалось загрузить превью из Apple Music.")
    title = re.sub(r"[/\\:\x00-\x1f]+", " ", song.get("name") or str(track_id)).strip()
    if telegram_delivery():
        return deliver_file(audio.content, len(audio.content), f"{title} (preview).m4a", "audio/mp4")
    return send_file(
        BytesIO(audio.content),
        mimetype="audio/mp4",
        as_attachment=True,
        download_name=f"{title} (preview).m4a",
    )


@app.cli.command("refresh-chart")
def refresh_chart():
    """Publish a complete Russian chart and enqueue missing recordings."""
    chart = read_page(FEATURED, "", time())
    tracks = chart[3]
    if (len(tracks) != 100 or any(row.get("kind") != "song" or not row.get("title")
                                  or not str(row.get("id", "")).isdigit() for row in tracks)
            or len({str(row["id"]) for row in tracks}) != 100):
        raise ValueError("Apple returned an incomplete Russian Top 100")
    if os.getenv("MUZHIK_STORAGE") == "postgres":
        postgres_store().publish_chart(chart)
        return
    destination = Path(app.config["CHART_FILE"])
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as staging:
        path = Path(staging.name)
    try:
        path.write_text(json.dumps(chart, ensure_ascii=False), encoding="utf-8")
        path.replace(destination)
    finally:
        path.unlink(missing_ok=True)


@app.cli.command("warm-chart")
def warm_chart():
    """Resolve the published chart without occupying an interactive web worker."""
    store = postgres_store()
    while True:
        key = store.next_job()
        if not key:
            sleep(5)
            continue
        lookup = prepared[key] = Lookup(background=True)
        run_lookup(key, lookup, store)
        if not lookup.choices:
            store.retry_later(key)


@app.get("/")
def home():
    q = request.args.get("q", "").strip()
    region = request.args.get("region", "us").lower()
    if not re.fullmatch("[a-z]{2}", region) or len(q) > 2048:
        abort(400)
    kind = request.args.get("kind", "all")
    page = max(1, request.args.get("page", 1, type=int))
    error = ""
    try:
        if q.startswith(("http:", "https:")):
            url, term = music_url(q), ""
        elif q:
            url, term = f"https://music.apple.com/{region}/search", q
        else:
            url, term = FEATURED, ""
        region = urlsplit(url).path.split("/")[1]
        if not q and os.getenv("MUZHIK_STORAGE") == "postgres":
            chart = postgres_store().chart()
            if not chart:
                raise ValueError("Чарт временно недоступен.")
            title, artist, artwork, rows = chart
        elif not q and app.config["CHART_FILE"]:
            try:
                chart = Path(app.config["CHART_FILE"]).read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError("Чарт временно недоступен.") from exc
            title, artist, artwork, rows = json.loads(chart)
        else:
            title, artist, artwork, rows = read_page(url, term, int(time() // (1800 if term else 300)))
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        title, artist, artwork, rows = "Музыка", "", "", []
        error = (
            str(exc)
            if isinstance(exc, ValueError)
            else "Не удалось загрузить страницу Apple Music."
        )
    if (
        q
        and not q.startswith(("http:", "https:"))
        and kind in ("all", "song")
        and not any(row["kind"] == "song" for row in rows)
    ):
        try:
            fallback = fallback_songs(q, region, int(time() // 300))
            rows = [
                dict(kind="song", artwork="", album="", **row) for row in fallback
            ] + rows
            if fallback:
                error, title = "", q
        except (requests.RequestException, ValueError):
            error = "Не удалось выполнить поиск Apple Music."
    if kind != "all":
        rows = [row for row in rows if row["kind"] == kind]
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    visible = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    if q and not q.startswith(("https:", "http:")) and request.headers.get("X-Muzhik-Prefetch") != "1":
        apple.prefetch_visible(region, (row["id"] for row in visible if row["kind"] == "song"))
    fragment = request.headers.get("X-Muzhik-Pagination") == "1"
    response = app.make_response(render_template(
        "catalogue_page.html" if fragment else "music.html",
        **dict(
            q=q,
            region=region,
            search_region=region if q else request.args.get("region", "us"),
            kind=kind,
            page=page,
            pages=pages,
            title="Популярное в России" if not q and not error else title,
            artist=artist,
            artwork=artwork,
            total=len(rows),
            error=error,
            rows=visible,
            ready_tracks=visible_links(visible, region),
            view="search",
        ),
    ))
    response.vary.add("X-Muzhik-Pagination")
    return response


@app.get("/profile")
@app.get("/playlists")
def personal_page():
    contents = None
    if request.path == "/playlists" and request.args.get("id") and session.get("uid"):
        try:
            contents = read_contents(session["uid"], request.args["id"],
                                     request.args.get("page", 1, type=int), PAGE_SIZE)
        except HTTPException as exc:
            contents = {"error": exc.description}
    return render_template("music.html", view=request.path[1:], region="us", rows=[], q="", initial_contents=contents,
                           ready_tracks=visible_links((contents or {}).get("tracks", [])),
                           title="Плейлисты" if request.path == "/playlists" else "Профиль")


def main():
    app.run(host="127.0.0.1", port=int(os.getenv("MUZHIK_PORT", "5088")), threaded=True)


if __name__ == "__main__":
    main()
