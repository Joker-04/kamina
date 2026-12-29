import asyncio
import logging
import os
import re
import secrets
from datetime import datetime, timezone

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from info import ADMINS, FILE_STORE_CHANNEL
from database.ia_filterdb import db, save_file, unpack_new_file_id
from database.Imdbposter import get_movie_details
from database.movie_catalogue import catalogue_collection, clean_movie_title, extract_catalogue_info
from utils import temp

logger = logging.getLogger(__name__)
batches = db["kamina_admin_upload_batches"]
# Serialize storage-channel sends so concurrent incoming media handlers do not
# all hit Telegram's media-send limit at the same time.
_storage_send_lock = asyncio.Lock()


async def _copy_to_storage_with_floodwait(bot, *, chat_id, from_chat_id, message_id):
    async with _storage_send_lock:
        while True:
            try:
                return await bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                )
            except FloodWait as exc:
                wait_seconds = max(1, int(getattr(exc, "value", 1))) + 1
                logger.warning(
                    "Telegram storage FloodWait: waiting %s seconds before retrying message %s",
                    wait_seconds,
                    message_id,
                )
                await asyncio.sleep(wait_seconds)


def _file_from_message(message):
    for kind in ("video", "document", "audio", "animation"):
        value = getattr(message, kind, None)
        if value:
            return kind, value
    return None, None


def _channel_id():
    value = os.getenv("MAIN_BROADCAST_CHANNEL", "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return value


async def _publish_channel_announcement(bot, channel_id, poster_url, caption, keyboard):
    """Publish the catalogue card without depending on the storage-channel peer.

    This follows TSS's channel flow: try a thumbnail announcement first, then
    fall back to a text post. The website catalogue already owns the file
    reference, so the storage message itself does not need to be copied.
    """
    if poster_url:
        try:
            sent = await bot.send_photo(
                chat_id=channel_id,
                photo=poster_url,
                caption=caption,
                reply_markup=keyboard,
            )
            logger.info(
                "Broadcast published with poster: destination_id=%s message_id=%s",
                channel_id,
                getattr(sent, "id", None),
            )
            return sent
        except Exception:
            logger.exception(
                "Broadcast poster upload failed; trying text fallback: destination_id=%s",
                channel_id,
            )

    sent = await bot.send_message(
        chat_id=channel_id,
        text=caption,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    logger.info(
        "Broadcast published as text: destination_id=%s message_id=%s",
        channel_id,
        getattr(sent, "id", None),
    )
    return sent


def _quality(file_name):
    match = re.search(r"(?i)\b(2160p|1440p|1080p|720p|480p|360p|4k|8k)\b", file_name or "")
    return match.group(1).upper() if match else "File"


def _candidate_list(details):
    if not details:
        return []
    raw = details.get("candidates") if details.get("needs_review") else [details]
    result = []
    for item in raw or []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        result.append({
            "title": item.get("title"),
            "year": item.get("year"),
            "kind": item.get("kind") or "movie",
            "poster_url": item.get("poster_url"),
            "genres": item.get("genres") or "",
            "plot": item.get("plot") or "",
            "rating": item.get("rating") or "",
            "languages": item.get("languages") or "",
            "imdb_id": item.get("imdb_id"),
            "url": item.get("url") or "",
            "provider": item.get("provider") or "IMDb",
        })
    return result[:8]


def _candidate_text(item, file_item, position, total):
    title = item.get("title") or file_item.get("title")
    year = item.get("year") or "Unknown"
    return (
        f"<b>Review upload ({position + 1}/{total})</b>\n\n"
        f"<b>Match:</b> {title} ({year})\n"
        f"<b>Type:</b> {item.get('kind') or 'Unknown'}\n"
        f"<b>File:</b> {file_item.get('file_name')}\n"
        f"<b>Quality:</b> {_quality(file_item.get('file_name'))}\n"
        f"<b>Size:</b> {round((file_item.get('file_size') or 0) / (1024 * 1024))} MB\n"
        f"<b>Audio:</b> {item.get('languages') or 'Not available'}\n"
        f"<b>Genre:</b> {item.get('genres') or 'Not available'}\n"
        f"<b>Rating:</b> {item.get('rating') or 'Not available'}\n\n"
        f"<b>Description:</b> {(item.get('plot') or 'Not available')[:700]}"
    )


async def _show_candidate(bot, admin_id, batch, index, candidate_index, reply_to=None):
    files = batch.get("files", [])
    if index >= len(files):
        await bot.send_message(admin_id, "Batch review completed. Accepted files have been added and broadcast.")
        await batches.update_one({"_id": admin_id}, {"$set": {"status": "completed"}})
        return
    item = files[index]
    candidates = item.get("candidates", [])
    if not candidates:
        text = (
            f"<b>No reliable metadata match found.</b>\n\n"
            f"File: {item.get('file_name')}\n"
            "Retry the search after checking the filename, or cancel this file. "
            "It remains in Telegram storage but is not listed on the website."
        )
        keyboard = [[InlineKeyboardButton("Retry All Providers", callback_data=f"ku|retry|{admin_id}|{index}|0")],
                    [InlineKeyboardButton("Cancel", callback_data=f"ku|cancel|{admin_id}|{index}|0")]]
    else:
        candidate_index = min(candidate_index, len(candidates) - 1)
        item["candidate_index"] = candidate_index
        await batches.update_one({"_id": admin_id}, {"$set": {"files": files, "review_index": index}})
        candidate = candidates[candidate_index]
        text = _candidate_text(candidate, item, index, len(files))
        keyboard = [[
            InlineKeyboardButton("Done & Broadcast", callback_data=f"ku|done|{admin_id}|{index}|{candidate_index}")
        ], [
            InlineKeyboardButton("No – Next Match", callback_data=f"ku|next|{admin_id}|{index}|{candidate_index}")
        ], [
            InlineKeyboardButton("Cancel", callback_data=f"ku|cancel|{admin_id}|{index}|{candidate_index}")
        ]]
    markup = InlineKeyboardMarkup(keyboard)
    poster = candidates[candidate_index].get("poster_url") if candidates else None
    try:
        if poster:
            await bot.send_photo(admin_id, poster, caption=text, reply_markup=markup)
        else:
            await bot.send_message(admin_id, text, reply_markup=markup)
    except Exception:
        logger.exception("Could not display upload match")
        await bot.send_message(admin_id, text, reply_markup=markup, disable_web_page_preview=True)


async def _start_review(bot, admin_id):
    batch = await batches.find_one({"_id": admin_id})
    if not batch or not batch.get("files"):
        return await bot.send_message(admin_id, "No files collected. Send /addfiles first.")
    await batches.update_one({"_id": admin_id}, {"$set": {"status": "reviewing", "review_index": 0}})
    batch = await batches.find_one({"_id": admin_id})
    await _show_candidate(bot, admin_id, batch, 0, 0)


@Client.on_message(filters.private & filters.user(ADMINS) & filters.command("addfiles"))
async def start_admin_upload(bot, message):
    await batches.update_one(
        {"_id": message.from_user.id},
        {"$set": {"status": "collecting", "files": [], "review_index": 0, "created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    await message.reply_text(
        "Send the quality versions of one movie or episode here.\n"
        "Each file is copied to the Telegram storage channel. When finished, send /finish."
    )


@Client.on_message(filters.private & filters.user(ADMINS) & filters.command("finish"))
async def finish_admin_upload(bot, message):
    await _start_review(bot, message.from_user.id)


@Client.on_message(filters.private & filters.user(ADMINS) & filters.command("cancelbatch"))
async def cancel_admin_upload(bot, message):
    await batches.update_one({"_id": message.from_user.id}, {"$set": {"status": "cancelled"}})
    await message.reply_text("Batch review cancelled. Files already copied to the storage channel are retained there.")


@Client.on_message(filters.private & filters.user(ADMINS) & filters.media)
async def collect_admin_media(bot, message):
    batch = await batches.find_one({"_id": message.from_user.id})
    if not batch or batch.get("status") not in ("collecting",):
        # A direct admin upload starts a one-title batch automatically.
        await batches.update_one(
            {"_id": message.from_user.id},
            {"$set": {
                "status": "collecting",
                "files": [],
                "review_index": 0,
                "created_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
        batch = await batches.find_one({"_id": message.from_user.id, "status": "collecting"})
    if not FILE_STORE_CHANNEL:
        return await message.reply_text("FILE_STORE_CHANNEL is not configured.")
    kind, original_media = _file_from_message(message)
    if not original_media:
        return await message.reply_text("Supported files: video, document, and audio.")
    try:
        # Resolve the configured storage destination before attempting the
        # copy. This primes Pyrogram's peer cache and gives a clear error if
        # FILE_STORE_CHANNEL is stale, mistyped, or inaccessible to this bot.
        configured_store_id = FILE_STORE_CHANNEL[0]
        storage_chat = await bot.get_chat(configured_store_id)
        storage_chat_id = int(storage_chat.id)
        logger.info(
            "Storage destination resolved: configured_id=%s resolved_id=%s title=%s type=%s",
            configured_store_id,
            storage_chat_id,
            getattr(storage_chat, "title", None),
            getattr(storage_chat, "type", None),
        )
        stored = await _copy_to_storage_with_floodwait(
            bot,
            chat_id=storage_chat_id,
            from_chat_id=message.chat.id,
            message_id=message.id,
        )
    except Exception as exc:
        logger.exception(
            "Could not resolve/copy to FILE_STORE_CHANNEL=%s; check the exact channel ID "
            "and this bot's membership/admin access",
            FILE_STORE_CHANNEL[0] if FILE_STORE_CHANNEL else None,
        )
        return await message.reply_text(
            "Storage failed while resolving or writing to FILE_STORE_CHANNEL. "
            "Confirm this is the exact Telegram storage channel ID and that this bot "
            "can access that channel.\n\n"
            f"Telegram error: {exc}"
        )
    stored_kind, media = _file_from_message(stored)
    if not media:
        return await message.reply_text("Telegram copied the message, but its media could not be read.")
    file_name = getattr(media, "file_name", None) or f"{kind}_{stored.id}"
    try:
        saved, status = await save_file(bot, media, notify=False, file_type=stored_kind)
        canonical_id, _ = unpack_new_file_id(media.file_id)
        if not saved and status == 0:
            return await message.reply_text(
                "Duplicate file detected: this exact Telegram file is already stored. "
                "I did not add it again to this upload batch."
            )
        if not saved:
            return await message.reply_text("Telegram stored the file, but it could not be added to the media database.")
    except Exception as exc:
        logger.exception("Could not index stored admin upload")
        return await message.reply_text(f"File is in the storage channel, but database indexing failed: {exc}")
    item = {
        "stored_message_id": stored.id,
        "stored_chat_id": storage_chat_id,
        "file_id": canonical_id,
        "file_name": file_name,
        "file_size": int(getattr(media, "file_size", 0) or 0),
        "file_type": stored_kind,
        "caption": getattr(stored.caption, "html", stored.caption) if stored.caption else "",
        "storage_saved": bool(saved or status == 0),
    }
    await batches.update_one({"_id": message.from_user.id}, {"$push": {"files": item}})
    updated_batch = await batches.find_one({"_id": message.from_user.id}) or {}
    total = len(updated_batch.get("files", []))
    progress_text = (
        f"Saved to Telegram storage. Batch files: {total}.\n"
        "Send the next quality version, or /finish when ready."
    )
    progress_message_id = updated_batch.get("progress_message_id")
    if progress_message_id:
        try:
            await bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=progress_message_id,
                text=progress_text,
            )
        except Exception:
            progress = await message.reply_text(progress_text)
            await batches.update_one(
                {"_id": message.from_user.id},
                {"$set": {"progress_message_id": progress.id}},
            )
    else:
        progress = await message.reply_text(progress_text)
        await batches.update_one(
            {"_id": message.from_user.id},
            {"$set": {"progress_message_id": progress.id}},
        )


@Client.on_callback_query(filters.regex(r"^ku\|"))
async def admin_upload_review_callback(bot, query):
    try:
        _, action, admin_raw, index_raw, candidate_raw = query.data.split("|")
        admin_id, index, candidate_index = int(admin_raw), int(index_raw), int(candidate_raw)
    except Exception:
        return await query.answer("Invalid review action.", show_alert=True)
    if not query.from_user or query.from_user.id != admin_id or admin_id not in ADMINS:
        return await query.answer("Only the uploading admin can use these buttons.", show_alert=True)
    batch = await batches.find_one({"_id": admin_id})
    if not batch or batch.get("status") != "reviewing":
        return await query.answer("This batch is no longer active.", show_alert=True)
    files = batch.get("files", [])
    if index >= len(files):
        return await query.answer("Upload item not found.", show_alert=True)
    item = files[index]
    candidates = item.get("candidates", [])

    if action == "retry":
        item.pop("candidates", None)
        files[index] = item
        await batches.update_one({"_id": admin_id}, {"$set": {"files": files}})
        await query.message.delete()
        await _prepare_review_candidates(bot, admin_id)
        refreshed = await batches.find_one({"_id": admin_id})
        await _show_candidate(bot, admin_id, refreshed, index, 0)
        return await query.answer("Metadata provider search repeated.")

    if action == "next":
        next_index = candidate_index + 1
        if next_index >= len(candidates):
            await query.answer("No more matches. You can cancel this file.", show_alert=True)
            return
        await query.message.delete()
        await _show_candidate(bot, admin_id, batch, index, next_index)
        return await query.answer("Showing next match.")

    if action == "cancel":
        files[index]["review_status"] = "cancelled"
        await batches.update_one({"_id": admin_id}, {"$set": {"files": files}})
        await query.message.delete()
        await query.answer("File skipped.")
        return await _show_candidate(bot, admin_id, await batches.find_one({"_id": admin_id}), index + 1, 0)

    if action != "done" or candidate_index >= len(candidates):
        return await query.answer("No candidate selected.", show_alert=True)

    channel = _channel_id()
    if channel is None:
        return await query.answer("Set MAIN_BROADCAST_CHANNEL in Koyeb before approving uploads.", show_alert=True)
    try:
        # Resolve the destination by its configured username/ID on every
        # approval. Do not pre-judge channel posting rights from a possibly
        # incomplete ChatMember convenience field: Telegram's copy_message
        # response is the authoritative permission check.
        resolved_channel = await bot.get_chat(channel)
        channel_id = int(resolved_channel.id)
        if getattr(resolved_channel, "type", None) is None:
            raise RuntimeError("Telegram did not return a valid destination channel.")
        logger.info(
            "Broadcast destination resolved: id=%s username=%s title=%s",
            channel_id,
            getattr(resolved_channel, "username", None),
            getattr(resolved_channel, "title", None),
        )
    except Exception as exc:
        logger.exception("Could not resolve MAIN_BROADCAST_CHANNEL=%r", channel)
        return await query.answer(
            f"Cannot resolve MAIN_BROADCAST_CHANNEL ({channel}): {str(exc)[:120]}",
            show_alert=True,
        )

    candidate = candidates[candidate_index]
    grouping = extract_catalogue_info(item.get("file_name"), item.get("title"))
    title = clean_movie_title(item.get("file_name"), item.get("caption"))
    if grouping.get("catalogue_type") == "series":
        title = grouping.get("group_title") or title

    duplicate = await catalogue_collection.find_one({"file_id": item["file_id"]})
    if duplicate and duplicate.get("broadcasted_at"):
        return await query.answer("This file is already published to the main channel.", show_alert=True)

    existing = await catalogue_collection.find_one({
        "catalogue_group_key": grouping["catalogue_group_key"],
        "poster_url": {"$nin": [None, ""]},
    })
    metadata = {
        "title": (existing or {}).get("title") or candidate.get("title") or title,
        "year": (existing or {}).get("year") or candidate.get("year") or grouping.get("catalogue_year"),
        "genres": (existing or {}).get("genres") or candidate.get("genres") or "",
        "plot": (existing or {}).get("plot") or candidate.get("plot") or "",
        "poster_url": (existing or {}).get("poster_url") or candidate.get("poster_url"),
        "imdb_id": (existing or {}).get("imdb_id") or candidate.get("imdb_id"),
        "rating": (existing or {}).get("rating") or candidate.get("rating"),
        "languages": (existing or {}).get("languages") or candidate.get("languages") or "",
        "imdb_url": (existing or {}).get("imdb_url") or candidate.get("url") or "",
        "metadata_source": (existing or {}).get("metadata_source") or candidate.get("provider") or "IMDb",
        "metadata_status": "ready" if ((existing or {}).get("poster_url") or candidate.get("poster_url")) else "no_poster",
        "metadata_updated_at": datetime.now(timezone.utc),
    }
    quality = _quality(item.get("file_name"))
    await catalogue_collection.update_one(
        {"file_id": item["file_id"]},
        {"$setOnInsert": {
            "file_id": item["file_id"],
            "file_name": item["file_name"],
            "file_size": item["file_size"],
            "title": title,
            **grouping,
            "quality_label": quality,
            "created_at": datetime.now(timezone.utc),
            "download_path": "/download/" + item["file_id"],
            **metadata,
        }},
        upsert=True,
    )

    slug = re.sub(r"\\s+", "-", title.strip())
    bot_link = f"https://t.me/{temp.U_NAME}?start=getfile-{slug}"
    caption = (
        f"<b>{metadata['title']} ({metadata.get('year') or 'N/A'})</b>\\n\\n"
        f"🎬 {grouping.get('catalogue_type', 'movie').title()}\\n"
        f"🎞 Quality: {quality}\\n"
        f"💾 Size: {round(item['file_size'] / (1024 * 1024))} MB\\n"
        f"🔊 Audio: {metadata.get('languages') or 'Not listed'}\\n"
        f"⭐ Rating: {metadata.get('rating') or 'N/A'}"
    )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Get Files", url=bot_link)]])
    try:
        # The public announcement only needs the poster and catalogue link.
        # Avoid copy_message here: it requires Pyrogram to resolve BOTH the
        # destination and the private storage peer, which caused PEER_ID_INVALID
        # even after the public channel username was resolved successfully.
        await _publish_channel_announcement(
            bot,
            channel_id,
            metadata.get("poster_url"),
            caption,
            keyboard,
        )
    except Exception as exc:
        logger.exception("Catalogue saved but broadcast failed")
        await query.answer("Broadcast failed. The item was NOT marked complete; fix the error and tap Done & Broadcast to retry.", show_alert=True)
        await query.message.reply_text(
            "Website entry is saved, but Telegram did not publish it.\n"
            f"Telegram error: <code>{str(exc)[:700]}</code>\n\n"
            "Fix the channel ID/permissions and tap Done & Broadcast again. "
            "This file will not be added to the catalogue a second time."
        )
        return

    await catalogue_collection.update_one(
        {"file_id": item["file_id"]},
        {"$set": {"broadcasted_at": datetime.now(timezone.utc), "broadcast_channel": str(channel_id)}},
    )
    files[index]["review_status"] = "accepted"
    await batches.update_one({"_id": admin_id}, {"$set": {"files": files}})
    await query.message.delete()
    await query.answer("Accepted, saved, and published to the main channel.")
    await _show_candidate(bot, admin_id, await batches.find_one({"_id": admin_id}), index + 1, 0)


async def _prepare_review_candidates(bot, admin_id):
    batch = await batches.find_one({"_id": admin_id})
    if not batch:
        return
    files = batch.get("files", [])
    for index, item in enumerate(files):
        if item.get("review_status") or item.get("candidates") is not None:
            continue
        title = clean_movie_title(item.get("file_name"), item.get("caption"))
        grouping = extract_catalogue_info(item.get("file_name"), title)
        if grouping.get("catalogue_type") == "series":
            title = grouping.get("group_title") or title
        candidates = []
        try:
            # Reuse an already-approved poster/metadata record for another quality
            # of the same movie or series before asking IMDb for another match.
            existing = await catalogue_collection.find_one({
                "catalogue_group_key": grouping["catalogue_group_key"],
                "poster_url": {"$nin": [None, ""]},
            })
            if existing:
                candidates.append({
                    "title": existing.get("title") or title,
                    "year": existing.get("year") or existing.get("catalogue_year"),
                    "kind": existing.get("catalogue_type") or grouping.get("catalogue_type"),
                    "poster_url": existing.get("poster_url"),
                    "genres": existing.get("genres") or "",
                    "plot": existing.get("plot") or "",
                    "rating": existing.get("rating") or "",
                    "languages": existing.get("languages") or "",
                    "imdb_id": existing.get("imdb_id"),
                    "url": existing.get("imdb_url") or "",
                    "provider": "Existing KAMINA catalogue",
                })
            details = await get_movie_details(title, False, item.get("file_name"))
            for candidate in _candidate_list(details):
                if not any(
                    candidate.get("imdb_id") and candidate.get("imdb_id") == saved.get("imdb_id")
                    for saved in candidates
                ):
                    candidates.append(candidate)
        except Exception:
            logger.exception("Metadata lookup failed for admin upload %s", item.get("file_name"))
        files[index]["title"] = title
        files[index]["candidates"] = candidates[:8]
    await batches.update_one({"_id": admin_id}, {"$set": {"files": files}})


# Resolve metadata before presenting the first item. This wrapper replaces the
# lightweight command handler so uploads are not exposed before admin approval.
_original_start_review = _start_review


async def _start_review(bot, admin_id):
    batch = await batches.find_one({"_id": admin_id})
    if not batch or not batch.get("files"):
        return await bot.send_message(admin_id, "No files collected. Send /addfiles first.")
    await bot.send_message(admin_id, "Checking existing catalogue entries and searching metadata providers one by one. Please wait...")
    await _prepare_review_candidates(bot, admin_id)
    await batches.update_one({"_id": admin_id}, {"$set": {"status": "reviewing", "review_index": 0}})
    batch = await batches.find_one({"_id": admin_id})
    await _show_candidate(bot, admin_id, batch, 0, 0)
