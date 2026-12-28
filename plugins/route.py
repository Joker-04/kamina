from aiohttp import web
import re
import math
import logging
import secrets
import time
import mimetypes
import os
import io
import csv
import base64
import hmac
import hashlib
from datetime import datetime, timezone
from urllib.parse import quote_plus
from aiohttp.http_exceptions import BadStatusLine
from lazybot import multi_clients, work_loads, LazyPrincessBot
from server.exceptions import FIleNotFound, InvalidHash
from zzint import StartTime, __version__
from util.custom_dl import ByteStreamer
from util.time_format import get_readable_time
from util.render_template import render_page
from util.file_properties import get_hash, get_name
from info import *
from database.ia_filterdb import Media, db as media_db
from database.movie_catalogue import catalogue_collection
from database.users_chats_db import db as users_db
from utils import temp
from util.human_readable import humanbytes
import jinja2


routes = web.RouteTableDef()

def _catalogue_card(group_key, entries):
    first = entries[0]
    poster = next((x.get("poster_url") for x in entries if x.get("poster_url")), None)
    return {"group_key": group_key, "title": first.get("group_title") or first.get("title") or first.get("file_name") or "Untitled",
            "year": first.get("catalogue_year") or first.get("year"), "poster_url": poster,
            "kind": first.get("catalogue_type") or "movie", "count": len(entries),
            "search_count": sum(int(x.get("search_count", 0) or 0) for x in entries),
            "view_count": sum(int(x.get("view_count", 0) or 0) for x in entries),
            "activity_score": sum(int(x.get("search_count", 0) or 0) * 2 + int(x.get("view_count", 0) or 0) for x in entries),
            "genres": sorted({g.strip() for x in entries for g in str(x.get("genres") or "").split(",") if g.strip()}),
            "languages": sorted({g.strip() for x in entries for g in str(x.get("languages") or "").split(",") if g.strip()}),
            "url": f"/title/{group_key}"}


@routes.get("/", allow_head=True)
@routes.get("/movies", allow_head=True)
async def movie_catalogue(request: web.Request):
    """Show one catalogue card per movie or series grouping."""
    query = (request.query.get("q") or "").strip()[:100]
    try:
        visitor_key = hmac.new(
            os.getenv("KAMINA_ADMIN_KEY", "kamina").encode("utf-8"),
            (request.remote or "unknown").encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        await site_visitors.update_one(
            {"_id": visitor_key},
            {"$set": {"last_seen": datetime.now(timezone.utc)},
             "$setOnInsert": {"first_seen": datetime.now(timezone.utc)},
             "$inc": {"visits": 1}},
            upsert=True,
        )
        cursor = Media.find({})
        cursor.sort("$natural", -1)
        cursor.limit(3000)
        records = await cursor.to_list(length=3000)
        ids = [item.file_id for item in records]
        metas = await catalogue_collection.find({"file_id": {"$in": ids}}).to_list(length=len(ids)) if ids else []
        meta_by_id = {m.get("file_id"): m for m in metas}
        groups = {}
        for item in records:
            meta = meta_by_id.get(item.file_id, {})
            info = {**meta, "file_id": item.file_id, "file_name": item.file_name, "file_size": item.file_size}
            key = meta.get("catalogue_group_key") or ("file-" + item.file_id)
            groups.setdefault(key, []).append(info)
        cards = [_catalogue_card(key, values) for key, values in groups.items()]
        # Search and catalogue filters are applied to grouped titles, never to Telegram file records.
        genre = (request.query.get("genre") or "").strip()[:60]
        language = (request.query.get("language") or "").strip()[:40]
        kind = (request.query.get("type") or "").strip().lower()
        if query:
            matched_keys = {c["group_key"] for c in cards if query.casefold() in c["title"].casefold()}
            for key in matched_keys:
                file_ids = [x["file_id"] for x in groups.get(key, []) if x.get("file_id")]
                if file_ids:
                    await catalogue_collection.update_many({"file_id": {"$in": file_ids}}, {"$inc": {"search_count": 1}})
            cards = [c for c in cards if c["group_key"] in matched_keys]
            for c in cards:
                c["search_count"] += 1
                c["activity_score"] += 2
        if genre:
            cards = [c for c in cards if any(genre.casefold() == g.casefold() for g in c.get("genres", []))]
        if language:
            cards = [c for c in cards if any(language.casefold() == g.casefold() for g in c.get("languages", []))]
        if kind in ("movie", "series"):
            cards = [c for c in cards if c.get("kind") == kind]

        genres = sorted({g for c in cards for g in c.get("genres", [])}, key=str.casefold)
        languages = sorted({g for c in cards for g in c.get("languages", [])}, key=str.casefold)
        total = len(cards)
        latest_cards = cards[:]
        most_searched = sorted(cards, key=lambda c: (c["search_count"], c["title"].casefold()), reverse=True)[:12]
        most_viewed = sorted(cards, key=lambda c: (c["view_count"], c["title"].casefold()), reverse=True)[:12]
        trending = sorted(cards, key=lambda c: (c["activity_score"], c["title"].casefold()), reverse=True)[:12]
        page = max(1, min(int(request.query.get("page", "1") or 1), max(1, math.ceil(total / 48))))
        pages = max(1, math.ceil(total / 48))
        page_movies = cards[(page - 1) * 48:page * 48]
        with open("template/home.html", encoding="utf-8") as f:
            template = jinja2.Environment(autoescape=jinja2.select_autoescape(["html", "xml"])).from_string(f.read())
        return web.Response(text=template.render(
            site_name="KAMINA", query=query, total=total, movies=page_movies,
            latest_uploads=latest_cards[:12], most_searched=most_searched,
            most_viewed=most_viewed, trending=trending, genres=genres[:18],
            languages=languages[:12], selected_genre=genre, selected_language=language,
            selected_type=kind, page=page, pages=pages
        ), content_type="text/html")
    except Exception:
        logging.exception("Unable to render grouped catalogue")
        raise web.HTTPInternalServerError(text="The movie catalogue is temporarily unavailable.")


@routes.get("/title/{group_key}", allow_head=True)
async def catalogue_title_page(request: web.Request):
    group_key = request.match_info["group_key"]
    try:
        metadata = await catalogue_collection.find({"catalogue_group_key": group_key}).to_list(length=500)
        if not metadata:
            raise web.HTTPNotFound(text="This title is not available.")
        # Count a visit to this movie/series detail page.
        await catalogue_collection.update_many(
            {"file_id": {"$in": [m.get("file_id") for m in metadata if m.get("file_id")]}},
            {"$inc": {"view_count": 1}},
        )
        ids = [m.get("file_id") for m in metadata if m.get("file_id")]
        records = await Media.find({"file_id": {"$in": ids}}).to_list(length=len(ids))
        record_by_id = {x.file_id: x for x in records}
        entries = []
        for m in metadata:
            record = record_by_id.get(m.get("file_id"))
            if record:
                entries.append({**m, "file_name": record.file_name, "file_size_text": humanbytes(record.file_size),
                                "download_url": f"/download/{quote_plus(record.file_id)}"})
        if not entries:
            raise web.HTTPNotFound(text="No downloadable files are available for this title.")
        card = _catalogue_card(group_key, entries)
        seasons = {}
        if card["kind"] == "series":
            for item in entries:
                seasons.setdefault(item.get("season_number") or 1, []).append(item)
            for season in seasons:
                seasons[season].sort(key=lambda x: x.get("episode_number") or 0)
        entries.sort(key=lambda x: (x.get("quality_label") or "ZZZ", x.get("file_name") or ""))
        with open("template/title.html", encoding="utf-8") as f:
            template = jinja2.Environment(autoescape=jinja2.select_autoescape(["html", "xml"])).from_string(f.read())
        return web.Response(text=template.render(title=card["title"], year=card["year"], poster_url=card["poster_url"],
                            is_series=card["kind"] == "series", seasons=sorted(seasons.items()), files=entries,
                            genres=", ".join(card.get("genres", [])), languages=", ".join(card.get("languages", [])),
                            rating=next((m.get("rating") for m in metadata if m.get("rating")), ""),
                            plot=next((m.get("plot") for m in metadata if m.get("plot")), "")),
                            content_type="text/html")
    except web.HTTPException:
        raise
    except Exception:
        logging.exception("Unable to render title page %s", group_key)
        raise web.HTTPInternalServerError(text="Unable to open this title right now.")


@routes.get(r"/download/{file_id}")
async def browser_download(request: web.Request):
    """Create a Telegram-backed download URL and redirect Chrome to the file."""
    file_id = request.match_info["file_id"]
    try:
        record = await Media.find_one({"file_id": file_id})
        if not record:
            raise web.HTTPNotFound(text="This file is no longer available.")

        index = min(work_loads, key=work_loads.get)
        client = multi_clients[index]
        log_message = await client.send_cached_media(
            chat_id=LOG_CHANNEL,
            file_id=record.file_id,
        )

        filename = get_name(log_message) or record.file_name or "download"
        file_hash = get_hash(log_message)
        if not file_hash:
            raise web.HTTPInternalServerError(text="Could not prepare this download.")

        download_url = (
            f"{URL}{log_message.id}/{quote_plus(filename)}?hash={file_hash}"
        )
        try:
            await download_events.insert_one({
                "file_id": record.file_id,
                "file_name": filename,
                "created_at": datetime.now(timezone.utc),
            })
        except Exception:
            logging.exception("Could not record download analytics; continuing download")
        raise web.HTTPFound(location=download_url)
    except web.HTTPException:
        raise
    except Exception:
        logging.exception("Unable to prepare browser download")
        raise web.HTTPInternalServerError(
            text="Unable to prepare this download. Please try again."
        )



download_events = media_db["kamina_download_events"]
site_visitors = media_db["kamina_site_visitors"]


def _admin_authorized(request):
    secret = os.getenv("KAMINA_ADMIN_KEY", "")
    if not secret:
        return False, "missing"
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False, "unauthorized"
    try:
        decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return False, "unauthorized"
    valid = username == "admin" and hmac.compare_digest(password, secret)
    return valid, "ok" if valid else "unauthorized"


def _admin_denied(reason):
    if reason == "missing":
        return web.Response(text="Admin dashboard is disabled. Set KAMINA_ADMIN_KEY in your hosting environment.", status=503)
    return web.Response(text="Admin login required.", status=401,
                        headers={"WWW-Authenticate": 'Basic realm="KAMINA Admin", charset="UTF-8"'})


def _admin_csrf_token():
    secret = os.getenv("KAMINA_ADMIN_KEY", "").encode("utf-8")
    return hmac.new(secret, b"kamina-admin-delete-csrf", hashlib.sha256).hexdigest()


async def _admin_snapshot():
    media_collection = media_db[COLLECTION_NAME]
    import asyncio
    media_count, catalogue_count, download_count = await asyncio.gather(
        media_collection.count_documents({}),
        catalogue_collection.count_documents({}),
        download_events.count_documents({}),
    )
    group_keys = await catalogue_collection.distinct("catalogue_group_key")
    totals = await catalogue_collection.aggregate([
        {"$group": {"_id": None, "searches": {"$sum": {"$ifNull": ["$search_count", 0]}},
                    "views": {"$sum": {"$ifNull": ["$view_count", 0]}}}}
    ]).to_list(length=1)
    totals = totals[0] if totals else {}
    try:
        users, chats, db_size = await asyncio.gather(
            users_db.total_users_count(), users_db.total_chat_count(), users_db.get_db_size()
        )
    except Exception:
        logging.exception("Unable to load bot database metrics")
        users, chats, db_size = 0, 0, 0
    top_downloads = await download_events.aggregate([
        {"$group": {"_id": "$file_id", "downloads": {"$sum": 1}, "last_download": {"$max": "$created_at"}}},
        {"$sort": {"downloads": -1}}, {"$limit": 10},
    ]).to_list(length=10)
    top_searches = await catalogue_collection.aggregate([
        {"$group": {"_id": "$catalogue_group_key", "searches": {"$sum": {"$ifNull": ["$search_count", 0]}},
                    "title": {"$first": {"$ifNull": ["$group_title", "$title"]}}}},
        {"$sort": {"searches": -1}}, {"$limit": 10},
    ]).to_list(length=10)
    top_views = await catalogue_collection.aggregate([
        {"$group": {"_id": "$catalogue_group_key", "views": {"$sum": {"$ifNull": ["$view_count", 0]}},
                    "title": {"$first": {"$ifNull": ["$group_title", "$title"]}}}},
        {"$sort": {"views": -1}}, {"$limit": 10},
    ]).to_list(length=10)
    visitor_stats = await site_visitors.aggregate([
        {"$group": {"_id": None, "unique": {"$sum": 1}, "visits": {"$sum": "$visits"}}}
    ]).to_list(length=1)
    visitor_stats = visitor_stats[0] if visitor_stats else {}
    top_ids = [item["_id"] for item in top_downloads if item.get("_id")]
    metadata = await catalogue_collection.find({"file_id": {"$in": top_ids}}).to_list(length=100) if top_ids else []
    meta_by_id = {item.get("file_id"): item for item in metadata}
    for item in top_downloads:
        meta = meta_by_id.get(item.get("_id"), {})
        item["title"] = meta.get("title") or meta.get("group_title") or meta.get("file_name") or item.get("_id")
    recent = await download_events.find({}).sort("created_at", -1).limit(12).to_list(length=12)
    return {
        "media_count": media_count, "catalogue_count": catalogue_count,
        "groups": len([key for key in group_keys if key]), "downloads": download_count,
        "searches": int(totals.get("searches", 0) or 0), "views": int(totals.get("views", 0) or 0),
        "users": users, "chats": chats, "db_size_mb": round(db_size / (1024 * 1024), 2),
        "top_downloads": top_downloads, "top_searches": top_searches, "top_views": top_views,
        "unique_visitors": int(visitor_stats.get("unique", 0) or 0),
        "site_visits": int(visitor_stats.get("visits", 0) or 0), "recent_downloads": recent,
    }


@routes.get("/admin", allow_head=True)
async def admin_dashboard(request: web.Request):
    authorized, reason = _admin_authorized(request)
    if not authorized:
        return _admin_denied(reason)
    try:
        stats = await _admin_snapshot()
        with open("template/admin_dashboard.html", encoding="utf-8") as file:
            template = jinja2.Environment(autoescape=jinja2.select_autoescape(["html", "xml"])).from_string(file.read())
        return web.Response(text=template.render(stats=stats, csrf_token=_admin_csrf_token(), request_query_deleted=request.query.get("deleted") == "1"),
                            content_type="text/html", headers={"Cache-Control": "no-store"})
    except Exception:
        logging.exception("Unable to render KAMINA admin dashboard")
        raise web.HTTPInternalServerError(text="Admin dashboard is temporarily unavailable.")


@routes.get("/admin/export/{kind}")
async def admin_export(request: web.Request):
    authorized, reason = _admin_authorized(request)
    if not authorized:
        return _admin_denied(reason)
    kind = request.match_info["kind"]
    collections = {"media": media_db[COLLECTION_NAME], "catalogue": catalogue_collection, "downloads": download_events, "visitors": site_visitors}
    if kind not in collections:
        raise web.HTTPNotFound(text="Unknown export type.")
    rows = await collections[kind].find({}).to_list(length=100000)
    output = io.StringIO()
    fields = sorted({str(key) for row in rows for key in row.keys()}) or ["_id"]
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: str(value) if value is not None else "" for key, value in row.items()})
    filename = f"kamina_{kind}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    return web.Response(body=output.getvalue().encode("utf-8-sig"), content_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@routes.post("/admin/delete-data")
async def admin_delete_data(request: web.Request):
    authorized, reason = _admin_authorized(request)
    if not authorized:
        return _admin_denied(reason)
    form = await request.post()
    if not hmac.compare_digest(str(form.get("csrf_token", "")), _admin_csrf_token()):
        raise web.HTTPForbidden(text="Invalid security token. Reload the dashboard and try again.")
    if str(form.get("confirm", "")).strip() != "DELETE KAMINA DATA":
        raise web.HTTPBadRequest(text="Confirmation phrase did not match. No data was deleted.")
    try:
        import asyncio
        await asyncio.gather(
            media_db[COLLECTION_NAME].delete_many({}),
            catalogue_collection.delete_many({}),
            download_events.delete_many({}),
            site_visitors.delete_many({}),
        )
        raise web.HTTPSeeOther(location="/admin?deleted=1")
    except web.HTTPException:
        raise
    except Exception:
        logging.exception("KAMINA data cleanup failed")
        raise web.HTTPInternalServerError(text="Cleanup failed. Check server logs.")


@routes.get(r"/watch/{path:\S+}", allow_head=True)
async def stream_handler(request: web.Request):
    try:
        path = request.match_info["path"]
        match = re.search(r"^([a-zA-Z0-9_-]{6})(\d+)$", path)
        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id = int(re.search(r"(\d+)(?:/\S+)?", path).group(1))
            secure_hash = request.rel_url.query.get("hash")
        return web.Response(text=await render_page(id, secure_hash), content_type='text/html')
    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)
    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)
    except (AttributeError, BadStatusLine, ConnectionResetError):
        pass
    except Exception as e:
        logging.critical(e.with_traceback(None))
        raise web.HTTPInternalServerError(text=str(e))

@routes.get(r"/{path:\S+}", allow_head=True)
async def stream_handler(request: web.Request):
    try:
        path = request.match_info["path"]
        match = re.search(r"^([a-zA-Z0-9_-]{6})(\d+)$", path)
        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id = int(re.search(r"(\d+)(?:/\S+)?", path).group(1))
            secure_hash = request.rel_url.query.get("hash")
        return await media_streamer(request, id, secure_hash)
    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)
    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)
    except (AttributeError, BadStatusLine, ConnectionResetError):
        pass
    except Exception as e:
        logging.critical(e.with_traceback(None))
        raise web.HTTPInternalServerError(text=str(e))

class_cache = {}

async def media_streamer(request: web.Request, id: int, secure_hash: str):
    range_header = request.headers.get("Range", 0)

    index = min(work_loads, key=work_loads.get)
    faster_client = multi_clients[index]

    if MULTI_CLIENT:
        logging.info(f"Client {index} is now serving {request.remote}")

    if faster_client in class_cache:
        tg_connect = class_cache[faster_client]
        logging.debug(f"Using cached ByteStreamer object for client {index}")
    else:
        logging.debug(f"Creating new ByteStreamer object for client {index}")
        tg_connect = ByteStreamer(faster_client)
        class_cache[faster_client] = tg_connect
    logging.debug("before calling get_file_properties")
    file_id = await tg_connect.get_file_properties(id)
    logging.debug("after calling get_file_properties")

    if file_id.unique_id[:6] != secure_hash:
        logging.debug(f"Invalid hash for message with ID {id}")
        raise InvalidHash

    file_size = file_id.file_size

    if range_header:
        from_bytes, until_bytes = range_header.replace("bytes=", "").split("-")
        from_bytes = int(from_bytes)
        until_bytes = int(until_bytes) if until_bytes else file_size - 1
    else:
        from_bytes = request.http_range.start or 0
        until_bytes = (request.http_range.stop or file_size) - 1

    if (until_bytes > file_size) or (from_bytes < 0) or (until_bytes < from_bytes):
        return web.Response(
            status=416,
            body="416: Range not satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    chunk_size = 1024 * 1024
    until_bytes = min(until_bytes, file_size - 1)

    offset = from_bytes - (from_bytes % chunk_size)
    first_part_cut = from_bytes - offset
    last_part_cut = until_bytes % chunk_size + 1

    req_length = until_bytes - from_bytes + 1
    part_count = math.ceil(until_bytes / chunk_size) - math.floor(offset / chunk_size)
    body = tg_connect.yield_file(
        file_id, index, offset, first_part_cut, last_part_cut, part_count, chunk_size
    )

    mime_type = file_id.mime_type
    file_name = file_id.file_name
    disposition = "attachment"

    if mime_type:
        if not file_name:
            try:
                file_name = f"{secrets.token_hex(2)}.{mime_type.split('/')[1]}"
            except (IndexError, AttributeError):
                file_name = f"{secrets.token_hex(2)}.unknown"
    else:
        if file_name:
            mime_type = mimetypes.guess_type(file_id.file_name)[0] or "application/octet-stream"
        else:
            mime_type = "application/octet-stream"
            file_name = f"{secrets.token_hex(2)}.unknown"

    return web.Response(
        status=206 if range_header else 200,
        body=body,
        headers={
            "Content-Type": mime_type,
            "Content-Range": f"bytes {from_bytes}-{until_bytes}/{file_size}",
            "Content-Length": str(req_length),
            "Content-Disposition": f'attachment; filename="{file_name}"',
            "Accept-Ranges": "bytes",
        },
    )
