import asyncio
import logging
from datetime import datetime, timezone

from pyrogram import Client, filters

from info import ADMINS
from database.movie_catalogue import catalogue_collection, clean_movie_title, _fetch_and_store_metadata

logger = logging.getLogger(__name__)
_backfill_lock = asyncio.Lock()


def _missing_poster_query():
    return {
        "file_id": {"$exists": True, "$ne": None},
        "poster_url": {"$in": [None, ""]},
        "poster_backfill_attempted_at": {"$exists": False},
        "metadata_status": {"$ne": "needs_review"},
    }


@Client.on_message(filters.command("posterbackfill") & filters.user(ADMINS))
async def poster_backfill(client, message):
    """Fetch posters for existing catalogue records without re-indexing Telegram files."""
    if _backfill_lock.locked():
        return await message.reply_text("A poster backfill is already running. Please wait for it to finish.")

    limit = 50
    if len(message.command) > 1:
        try:
            limit = int(message.command[1])
        except ValueError:
            return await message.reply_text("Usage: /posterbackfill [1-100]")
    limit = max(1, min(limit, 100))

    async with _backfill_lock:
        query = _missing_poster_query()
        cursor = catalogue_collection.find(query).sort("_id", 1).limit(limit)
        records = await cursor.to_list(length=limit)
        if not records:
            remaining = await catalogue_collection.count_documents(query)
            review_count = await catalogue_collection.count_documents({"metadata_status": "needs_review"})
            return await message.reply_text(
                "No unprocessed records without posters were found.\n"
                f"Remaining automatic attempts: {remaining}\n"
                f"Waiting for manual poster review: {review_count}"
            )

        status = await message.reply_text(
            f"Starting poster backfill for {len(records)} existing catalogue records.\n"
            "Existing Telegram files and download links will not be changed."
        )
        found = 0
        review = 0
        failed = 0

        for index, record in enumerate(records, start=1):
            file_id = record.get("file_id")
            file_name = record.get("file_name") or ""
            title = record.get("group_title") or record.get("title") or clean_movie_title(file_name)
            try:
                await _fetch_and_store_metadata(file_id, title, file_name)
                await catalogue_collection.update_one(
                    {"file_id": file_id},
                    {"$set": {"poster_backfill_attempted_at": datetime.now(timezone.utc)}},
                )
                updated = await catalogue_collection.find_one(
                    {"file_id": file_id}, {"poster_url": 1, "metadata_status": 1}
                ) or {}
                if updated.get("poster_url"):
                    found += 1
                elif updated.get("metadata_status") == "needs_review":
                    review += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
                logger.exception("Poster backfill failed for catalogue record %s", file_id)
                await catalogue_collection.update_one(
                    {"file_id": file_id},
                    {"$set": {"poster_backfill_attempted_at": datetime.now(timezone.utc)}},
                )

            if index % 5 == 0 or index == len(records):
                try:
                    await status.edit_text(
                        f"Poster backfill progress: {index}/{len(records)}\n"
                        f"Posters found: {found}\n"
                        f"Needs admin review: {review}\n"
                        f"No match/error: {failed}"
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.5)

        remaining = await catalogue_collection.count_documents(query)
        review_count = await catalogue_collection.count_documents({"metadata_status": "needs_review"})
        await status.edit_text(
            "Poster backfill batch finished.\n"
            f"Checked: {len(records)}\n"
            f"Posters found: {found}\n"
            f"Needs admin review: {review}\n"
            f"No match/error: {failed}\n"
            f"Unprocessed records remaining: {remaining}\n"
            f"Total waiting for /posterreview: {review_count}\n\n"
            + ("Run /posterbackfill again to continue." if remaining else "All eligible records have been checked.")
        )
