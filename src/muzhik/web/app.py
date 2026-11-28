"""Apple Music mini app, adapted from the deployed musicdl interface."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
import re
import sqlite3
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep, time
from threading import Condition, Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from bs4 import BeautifulSoup
from flask import Flask, abort, jsonify, render_template, request, send_file, url_for
from ytmusicapi.exceptions import YTMusicError

from .variants import find_variants
from .mp3_tags import catalogue_tags, file_name, tagged_mp3
from .store import VariantStore, LeaseLost
from .. import apple

app = Flask(__name__)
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

    if os.getenv("MUSICDL_PUBLIC_MODE") != "1":
        protect(app)
    app.config["TRUSTED_HOSTS"].append(os.environ["PUBLIC_HOST"])
FEATURED = "https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41149aaacabb233eb5eb"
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
            except sqlite3.Error:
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
    except (sqlite3.Error, OSError, LeaseLost):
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
            except sqlite3.Error:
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
    store = variant_store(app.config["VARIANT_DB"])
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
        variants=[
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
    )
    response.status_code = 200 if stage == "done" else 202
    response.cache_control.no_store = True
    return response


@app.get("/media/<region>/<int:track_id>/<video>/<kind>")
def media(region, track_id, video, kind):
    if (
        kind not in ("preview", "download")
        or not re.fullmatch("[a-z]{2}", region)
        or not 0 < track_id < 2**63
    ):
        abort(404)
    with cache_lock:
        lookup = prepared.get((region, track_id))
        choices = lookup.choices if lookup else ()
        choice = next((v for v in choices if v.id == video), None)
    # Always read the saved MP3 so upgrades to legacy downloads survive later requests.
    data = getattr(choice, "clip", None) if kind == "preview" else None
    if data is None:
        saved = variant_store(app.config["VARIANT_DB"]).media(
            (region, track_id), video, kind
        )
        if not saved:
            abort(410, "Подбор устарел. Откройте варианты трека заново.")
        _, data = saved
    if kind == "preview":
        return send_file(
            BytesIO(data), mimetype="audio/wav", download_name="preview.wav"
        )
    name = file_name(data, region, track_id)
    if name is None:
        original = data
        try:
            row = apple.recordings(str(track_id), region)[0].catalogue
            data = tagged_mp3(data, catalogue_tags(row, region, track_id))
        except (requests.RequestException, ValueError):
            abort(503, "Не удалось загрузить данные трека из Apple Music. Попробуйте ещё раз.")
        variant_store(app.config["VARIANT_DB"]).update_download((region, track_id), video, original, data)
        name = file_name(data, region, track_id)
    return send_file(
        BytesIO(data),
        mimetype="audio/mpeg",
        as_attachment=True,
        download_name=name,
    )


def music_url(value):
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "music.apple.com":
        raise ValueError("Нужна ссылка с music.apple.com.")
    return value


def links(item, key):
    return ", ".join(
        link["title"] for link in (item.get(key) or []) if link.get("title")
    )


@lru_cache(maxsize=48)
def read_page(url, term, cache_period):
    response = requests.get(
        url,
        params={"term": term} if term else None,
        timeout=(5, 18),
        allow_redirects=False,
    )
    if response.is_redirect:
        raise ValueError("Откройте ссылку в Apple Music и вставьте конечный адрес.")
    response.raise_for_status()
    tag = BeautifulSoup(response.content, "html.parser").select_one(
        "#serialized-server-data"
    )
    if not tag:
        raise ValueError("Apple не вернула данные страницы.")
    data = json.loads(tag.get_text())["data"][0]["data"]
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


@app.get("/preview/<region>/<int:track_id>")
def download_preview(region, track_id):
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
    return send_file(
        BytesIO(audio.content),
        mimetype="audio/mp4",
        as_attachment=True,
        download_name=f"{title} (preview).m4a",
    )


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
            url, term = FEATURED.replace("/us/", f"/{region}/"), ""
        region = urlsplit(url).path.split("/")[1]
        title, artist, artwork, rows = read_page(url, term, int(time() // 300))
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
            fallback = apple.search(q, region, 50)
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
    if q and not q.startswith(("https:", "http:")):
        apple.prefetch_visible(region, (row["id"] for row in visible if row["kind"] == "song"))
    return render_template(
        "music.html",
        **dict(
            q=q,
            region=region,
            kind=kind,
            page=page,
            pages=pages,
            title=title,
            artist=artist,
            artwork=artwork,
            total=len(rows),
            error=error,
            rows=visible,
            developer_token=os.getenv("MUSICKIT_DEVELOPER_TOKEN", ""),
        ),
    )


def main():
    app.run(host="127.0.0.1", port=int(os.getenv("MUZHIK_PORT", "5088")), threaded=True)


if __name__ == "__main__":
    main()
