import asyncio
import logging
from datetime import datetime, timezone

from pyrogram import Client, filters

from info import ADMINS
from database.ia_filterdb import Media
from database.movie_catalogue import (
    catalogue_collection,
    clean_movie_title,
    extract_catalogue_info,
    _fetch_and_store_metadata,
)

logger = logging.getLogger(__name__)
_backfill_lock = asyncio.Lock()


@Client.on_message(filters.command("posterbackfill") & filters.user(ADMINS))
async def poster_backfill(client, message):
    """Fetch posters for existing Telegram dataset records without re-indexing files."""
    if _backfill_lock.locked():
        return await message.reply_text("A poster backfill is already running. Please wait.")

    limit = 50
    if len(message.command) > 1:
        try:
            limit = int(message.command[1])
        except ValueError:
            return await message.reply_text("Usage: /posterbackfill [1-100]")
    limit = max(1, min(limit, 100))

    async with _backfill_lock:
        # Media is the authoritative existing dataset. This also discovers files
        # that predate the website catalogue metadata collection.
        media_cursor = Media.find({}).sort("$natural", -1).limit(3000)
        media_records = await media_cursor.to_list(length=3000)
        file_ids = [item.file_id for item in media_records]
        metadata = await catalogue_collection.find(
            {"file_id": {"$in": file_ids}}
        ).to_list(length=len(file_ids)) if file_ids else []
        metadata_by_id = {item.get("file_id"): item for item in metadata}

        pending = []
        for media in media_records:
            current = metadata_by_id.get(media.file_id) or {}
            if current.get("poster_url"):
                continue
            if current.get("poster_backfill_attempted_at"):
                continue
            if current.get("metadata_status") == "needs_review":
                continue

            file_name = getattr(media, "file_name", "") or current.get("file_name") or ""
            title = current.get("group_title") or current.get("title") or clean_movie_title(file_name)
            grouping = extract_catalogue_info(file_name, title)
            if not current:
                # Create only the catalogue metadata shell; the Telegram Media
                # document, file_id and download route remain untouched.
                await catalogue_collection.update_one(
                    {"file_id": media.file_id},
                    {"$setOnInsert": {
                        "file_id": media.file_id,
                        "file_name": file_name,
                        "file_size": int(getattr(media, "file_size", 0) or 0),
                        "title": title,
                        **grouping,
                        "metadata_status": "pending",
                        "created_at": datetime.now(timezone.utc),
                    }},
                    upsert=True,
                )
            pending.append((media.file_id, file_name, title))
            if len(pending) >= limit:
                break

        if not pending:
            missing_count = sum(
                1 for item in metadata
                if not item.get("poster_url")
                and item.get("metadata_status") != "needs_review"
                and not item.get("poster_backfill_attempted_at")
            )
            review_count = await catalogue_collection.count_documents(
                {"metadata_status": "needs_review"}
            )
            return await message.reply_text(
                "No eligible existing records were found in the current dataset scan.\n"
                f"Records needing admin poster review: {review_count}\n"
                f"Unprocessed records in this scan: {missing_count}"
            )

        status = await message.reply_text(
            f"Starting poster lookup for {len(pending)} existing records. "
            "Telegram files and download links will not be changed."
        )
        found = review = failed = 0

        for index, (file_id, file_name, title) in enumerate(pending, start=1):
            try:
                await _fetch_and_store_metadata(file_id, title, file_name)
                updated = await catalogue_collection.find_one(
                    {"file_id": file_id}, {"poster_url": 1, "metadata_status": 1}
                ) or {}
                if updated.get("poster_url"):
                    found += 1
                elif updated.get("metadata_status") == "needs_review":
                    review += 1
                else:
                    failed += 1
                await catalogue_collection.update_one(
                    {"file_id": file_id},
                    {"$set": {"poster_backfill_attempted_at": datetime.now(timezone.utc)}},
                )
            except Exception:
                failed += 1
                logger.exception("Poster backfill failed for %s", file_id)
                await catalogue_collection.update_one(
                    {"file_id": file_id},
                    {"$set": {"poster_backfill_attempted_at": datetime.now(timezone.utc)}},
                )

            if index % 5 == 0 or index == len(pending):
                try:
                    await status.edit_text(
                        f"Poster backfill: {index}/{len(pending)}\n"
                        f"Posters found: {found}\n"
                        f"Needs admin review: {review}\n"
                        f"No match/error: {failed}"
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.5)

        await status.edit_text(
            "Poster backfill batch finished.\n"
            f"Checked: {len(pending)}\n"
            f"Posters found: {found}\n"
            f"Needs admin review: {review}\n"
            f"No match/error: {failed}\n\n"
            "Run /posterbackfill again to continue through the existing dataset. "
            "Use /posterreview to choose ambiguous matches."
        )
