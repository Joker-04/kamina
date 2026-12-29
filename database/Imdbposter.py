import asyncio
import logging
import re
from difflib import SequenceMatcher
from io import BytesIO

import aiohttp
from PIL import Image
from imdb import Cinemagoer

from info import DEENDAYAL_IMAGE_FETCH, TMDB_API_KEY

logger = logging.getLogger(__name__)
ia = Cinemagoer()
LONG_IMDB_DESCRIPTION = False
TVMAZE_SEARCH = "https://api.tvmaze.com/search/shows"


def list_to_str(items):
    return ", ".join(map(str, items)) if items else ""


def _split_title_year(query, file=None):
    text = str(query or "").strip()
    match = re.search(r"\b((?:19|20)\d{2})\b", text)
    year = match.group(1) if match else None
    if year:
        text = text[:match.start()].strip()
    if not year and file:
        match = re.search(r"\b((?:19|20)\d{2})\b", str(file))
        year = match.group(1) if match else None
    text = re.sub(r"(?i)\b(?:S\d{1,2}(?:E\d{1,3})?|Season\s*\d+)\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ._-")
    return text, year


def _infer_media_type(query, file=None):
    source = f"{query or ''} {file or ''}"
    if re.search(r"(?i)\b(?:S\d{1,2}(?:E\d{1,3})?|Season\s*\d+|Episode\s*\d+)\b", source):
        return "tv"
    return "movie"


def _normalise_title(value):
    value = str(value or "").lower()
    # Treat possessive apostrophes as the same spelling as the common
    # filename form without punctuation: "Tourist's Guide" == "Tourists Guide".
    value = re.sub(r"['’]s\b", "s", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _title_match_score(query, candidate):
    left = _normalise_title(query)
    right = _normalise_title(candidate)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    left_words, right_words = set(left.split()), set(right.split())
    overlap = len(left_words & right_words) / max(1, len(left_words))
    return max(SequenceMatcher(None, left, right).ratio(), overlap)


def _details_from_movie(movie, movie_id):
    plot = movie.get("plot")
    if plot:
        plot = plot[0]
    else:
        plot = movie.get("plot outline")
    if plot and len(plot) > 800:
        plot = plot[:800] + "..."
    imdb_id = str(movie.get("imdbID") or movie_id)
    return {
        "title": movie.get("title"),
        "votes": movie.get("votes"),
        "aka": list_to_str(movie.get("akas")),
        "seasons": movie.get("number of seasons"),
        "box_office": movie.get("box office"),
        "localized_title": movie.get("localized title"),
        "kind": movie.get("kind"),
        "imdb_id": f"tt{imdb_id}",
        "cast": list_to_str(movie.get("cast")),
        "runtime": list_to_str(movie.get("runtimes")),
        "countries": list_to_str(movie.get("countries")),
        "certificates": list_to_str(movie.get("certificates")),
        "languages": list_to_str(movie.get("languages")),
        "director": list_to_str(movie.get("director")),
        "writer": list_to_str(movie.get("writer")),
        "producer": list_to_str(movie.get("producer")),
        "composer": list_to_str(movie.get("composer")),
        "cinematographer": list_to_str(movie.get("cinematographer")),
        "music_team": list_to_str(movie.get("music department")),
        "distributors": list_to_str(movie.get("distributors")),
        "release_date": movie.get("original air date") or movie.get("year") or "N/A",
        "year": movie.get("year"),
        "genres": list_to_str(movie.get("genres")),
        "poster_url": movie.get("full-size cover url") or movie.get("cover url"),
        "plot": plot,
        "rating": str(movie.get("rating") or ""),
        "url": f"https://www.imdb.com/title/tt{imdb_id}",
    }


def _get_imdb_by_id_sync(query):
    movie_id = str(query).removeprefix("tt")
    movie = ia.get_movie(movie_id)
    return _details_from_movie(movie, movie_id)


def _search_imdb_sync(query, file=None):
    title, year = _split_title_year(query, file)
    if not title:
        return None

    expected_type = _infer_media_type(query, file)
    results = ia.search_movie(title, results=30)
    if not results:
        return None

    # Cinemagoer/IMDb can expose the same media type with different
    # spellings (for example "tv series" and "tvSeries"). Compare a
    # canonical form so valid TV-series results are not discarded.
    def canonical_kind(value):
        return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())

    allowed_kinds = (
        {"tvseries", "tvminiseries"}
        if expected_type == "tv"
        else {"movie", "tvmovie", "videomovie"}
    )
    ranked = []
    rejected = []
    for item in results:
        candidate_title = item.get("title") or ""
        score = _title_match_score(title, candidate_title)
        raw_kind = str(item.get("kind") or "")
        kind = canonical_kind(raw_kind)
        candidate_year = str(item.get("year") or "")
        if kind not in allowed_kinds:
            rejected.append((candidate_title, raw_kind, "media type"))
            continue
        if score < (0.78 if len(title.split()) > 1 else 0.88):
            rejected.append((candidate_title, raw_kind, "title score"))
            continue
        # A supplied year is a hard filter, not just a small ranking bonus.
        # A missing year in IMDb's search result is not proof of a mismatch.
        # Keep exact-title results with an unknown year for manual admin review,
        # but continue rejecting a known, conflicting release year.
        if year and candidate_year and candidate_year != year:
            rejected.append((candidate_title, raw_kind, "year"))
            continue
        ranked.append((score, item))

    if rejected:
        logger.debug(
            "IMDb candidates rejected for %r (%s): %s",
            title, expected_type, rejected[:10],
        )

    if not ranked:
        logger.info("IMDb found no reliable %s match for %r (%s)", expected_type, title, year or "year unknown")
        return None

    ranked.sort(
        key=lambda pair: (
            pair[0] == 1.0,
            pair[0],
            str(pair[1].get("year") or ""),
        ),
        reverse=True,
    )

    # Fetch details for a small shortlist so the admin can compare real posters.
    candidates = []
    for _, item in ranked[:6]:
        try:
            details = _details_from_movie(ia.get_movie(item.movieID), item.movieID)
            if details.get("title"):
                candidates.append(details)
        except Exception:
            logger.exception("Could not load IMDb candidate %s", getattr(item, "movieID", "?"))

    if not candidates:
        return None

    exact = [
        candidate for candidate in candidates
        if _normalise_title(candidate.get("title")) == _normalise_title(title)
    ]
    if year:
        exact_year = [candidate for candidate in exact if str(candidate.get("year") or "") == year]
        if len(exact_year) == 1:
            return exact_year[0]
        if len(exact_year) > 1:
            return {"needs_review": True, "candidates": exact_year, "search_title": title}
        # IMDb sometimes omits the year on an otherwise exact title result.
        # Do not auto-accept it; show it to the admin for a manual decision.
        unknown_year = [candidate for candidate in exact if not candidate.get("year")]
        if unknown_year:
            return {"needs_review": True, "candidates": unknown_year, "search_title": title}
        # Never silently choose a different release year.
        return None

    if len(exact) == 1:
        return exact[0]

    # Same-name titles or fuzzy-only results require an admin to choose.
    review_candidates = exact if len(exact) > 1 else candidates
    return {
        "needs_review": True,
        "candidates": review_candidates[:5],
        "search_title": title,
    }



async def _search_tmdb(query, file=None):
    """Search TMDB when TMDB_API_KEY is configured."""
    from info import TMDB_API_KEY

    if not TMDB_API_KEY:
        logger.debug("TMDB search skipped: TMDB_API_KEY is not configured")
        return None

    title, year = _split_title_year(query, file)
    if not title:
        return None
    media_type = _infer_media_type(query, file)
    endpoint = "tv" if media_type == "tv" else "movie"
    url = f"https://api.themoviedb.org/3/search/{endpoint}"
    params = {"api_key": TMDB_API_KEY, "query": title, "include_adult": "false"}
    if year:
        params["first_air_date_year" if endpoint == "tv" else "year"] = year

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, params=params) as response:
            if response.status != 200:
                logger.warning("TMDB search returned HTTP %s for %r", response.status, title)
                return None
            payload = await response.json()

    found = []
    for item in payload.get("results") or []:
        name = item.get("name") if endpoint == "tv" else item.get("title")
        score = _title_match_score(title, name)
        date = item.get("first_air_date") if endpoint == "tv" else item.get("release_date")
        item_year = str(date or "")[:4]
        if score < 0.90 or _normalise_title(name) != _normalise_title(title):
            continue
        if year and item_year and item_year != str(year):
            continue
        poster_path = item.get("poster_path")
        tmdb_id = item.get("id")
        found.append({
            "title": name or title,
            "year": int(item_year) if item_year.isdigit() else None,
            "genres": "",
            "plot": item.get("overview") or "",
            "poster_url": f"https://image.tmdb.org/t/p/w780{poster_path}" if poster_path else None,
            "rating": str(item.get("vote_average") or ""),
            "languages": item.get("original_language") or "",
            "url": f"https://www.themoviedb.org/{endpoint}/{tmdb_id}",
            "kind": "tv series" if endpoint == "tv" else "movie",
            "provider": "tmdb",
            "provider_id": str(tmdb_id),
            "imdb_id": item.get("imdb_id"),
        })
    if len(found) == 1:
        return found[0]
    if found:
        return {"needs_review": True, "candidates": found, "search_title": title}
    return None


async def _search_tvmaze(query, file=None):
    title, year = _split_title_year(query, file)
    if not title:
        return None

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(TVMAZE_SEARCH, params={"q": title}) as response:
            if response.status != 200:
                logger.warning("TVmaze search returned HTTP %s for %r", response.status, title)
                return None
            results = await response.json()

    shows = [entry.get("show", {}) for entry in results if entry.get("show")]
    ranked = []
    for show in shows:
        score = _title_match_score(title, show.get("name") or "")
        premiered_year = str(show.get("premiered") or "")[:4]
        if score < 0.90 or _normalise_title(show.get("name")) != _normalise_title(title):
            continue
        if year and premiered_year != year:
            continue
        ranked.append(show)

    # TVmaze is only used automatically when the title/year identifies one show.
    if len(ranked) != 1:
        if ranked:
            logger.info("TVmaze has multiple possible exact matches for %r; not auto-selecting", title)
        return None

    show = ranked[0]
    image = show.get("image") or {}
    poster_url = image.get("original") or image.get("medium")
    premiered = show.get("premiered") or ""
    summary = re.sub(r"<[^>]+>", " ", show.get("summary") or "")
    summary = re.sub(r"\s+", " ", summary).strip()
    rating = (show.get("rating") or {}).get("average")
    return {
        "title": show.get("name") or title,
        "provider": "tvmaze",
        "provider_id": str(show.get("id") or ""),
        "year": int(premiered[:4]) if len(premiered) >= 4 and premiered[:4].isdigit() else None,
        "genres": list_to_str(show.get("genres") or []),
        "plot": summary[:800] + ("..." if len(summary) > 800 else ""),
        "poster_url": poster_url,
        "imdb_id": (show.get("externals") or {}).get("imdb"),
        "rating": str(rating or ""),
        "languages": show.get("language") or "",
        "url": show.get("url") or "",
        "kind": "tv series",
        "votes": None,
        "runtime": str(show.get("averageRuntime") or show.get("runtime") or ""),
        "release_date": premiered or "N/A",
    }


async def get_movie_details(query, id=False, file=None):
    """Try metadata providers sequentially, stopping at the first safe exact match."""
    if id:
        try:
            return await asyncio.to_thread(_get_imdb_by_id_sync, query)
        except Exception:
            logger.exception("IMDb ID lookup failed for %r", query)
            return None

    title, year = _split_title_year(query, file)
    if not title:
        return None

    providers = [
        ("IMDb", lambda: asyncio.to_thread(_search_imdb_sync, title, file)),
        ("TMDB", lambda: _search_tmdb(title, file)),
        ("TVmaze", lambda: _search_tvmaze(title, file)),
        ("AniList", lambda: _search_anilist(title, year)),
        ("Jikan", lambda: _search_jikan(title, year)),
    ]
    review_candidates = []

    for provider_name, search in providers:
        try:
            result = await search()
        except Exception as exc:
            logger.warning("%s metadata search failed for %r: %s", provider_name, title, exc)
            continue

        if not result:
            logger.info("%s returned no match for %r; trying next provider", provider_name, title)
            continue

        if isinstance(result, dict) and result.get("needs_review"):
            raw_candidates = result.get("candidates") or []
        elif isinstance(result, list):
            raw_candidates = result
        else:
            raw_candidates = [result]

        safe_candidates = []
        for candidate in raw_candidates:
            if not isinstance(candidate, dict) or not candidate.get("title"):
                continue
            score = _title_match_score(title, candidate.get("title"))
            candidate_year = str(candidate.get("year") or "")
            if score < 0.90:
                continue
            if year and candidate_year and candidate_year != str(year):
                continue
            candidate.setdefault("provider", provider_name.lower())
            candidate["match_score"] = round(score, 4)
            safe_candidates.append(candidate)

        exact = [
            candidate for candidate in safe_candidates
            if _normalise_title(candidate.get("title")) == _normalise_title(title)
        ]
        if len(exact) == 1:
            selected = exact[0]
            selected.pop("match_score", None)
            logger.info("Metadata match for %r found through %s", title, provider_name)
            return selected

        if safe_candidates:
            review_candidates.extend(safe_candidates)
            logger.info(
                "%s returned %s possible match(es) for %r; checking next provider",
                provider_name, len(safe_candidates), title,
            )

    # Keep uncertain results for admin review rather than assigning a poster automatically.
    unique = {}
    for candidate in review_candidates:
        key = (
            candidate.get("provider"),
            str(candidate.get("provider_id") or candidate.get("imdb_id") or ""),
            _normalise_title(candidate.get("title")),
            str(candidate.get("year") or ""),
        )
        unique[key] = candidate
    ranked = sorted(
        unique.values(),
        key=lambda item: (item.get("match_score", 0), bool(item.get("poster_url"))),
        reverse=True,
    )
    if ranked:
        for candidate in ranked:
            candidate.pop("match_score", None)
        return {"needs_review": True, "candidates": ranked[:8], "search_title": title}

    logger.info("No metadata provider returned a reliable match for %r", title)
    return None


async def _search_anilist(query, year=None):
    """Search AniList's public GraphQL API without an API key."""
    graphql = """
    query ($search: String) {
      Page(perPage: 10) {
        media(search: $search, type: ANIME) {
          id
          title { romaji english native }
          startDate { year }
          coverImage { extraLarge large }
          description(asHtml: false)
          genres
          averageScore
          siteUrl
        }
      }
    }
    """
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post("https://graphql.anilist.co", json={"query": graphql, "variables": {"search": query}},) as response:
            if response.status != 200:
                return []
            payload = await response.json()
    found = []
    media = ((payload.get("data") or {}).get("Page") or {}).get("media") or []
    for item in media:
        names = item.get("title") or {}
        item_year = (item.get("startDate") or {}).get("year")
        if year and item_year and str(item_year) != str(year):
            continue
        cover = item.get("coverImage") or {}
        found.append({
            "title": names.get("english") or names.get("romaji") or names.get("native") or query,
            "year": item_year,
            "genres": list_to_str(item.get("genres") or []),
            "plot": re.sub(r"\s+", " ", item.get("description") or "")[:800],
            "poster_url": cover.get("extraLarge") or cover.get("large"),
            "rating": str(item.get("averageScore") or ""),
            "languages": "",
            "url": item.get("siteUrl") or "",
            "kind": "anime",
            "provider": "anilist",
            "provider_id": str(item.get("id")),
            "imdb_id": None,
        })
    return found


async def _search_jikan(query, year=None):
    """Search MyAnimeList anime through the public Jikan API."""
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get("https://api.jikan.moe/v4/anime", params={"q": query, "limit": 10, "sfw": "true"}) as response:
            if response.status != 200:
                return []
            payload = await response.json()
    found = []
    for item in payload.get("data") or []:
        item_year = item.get("year")
        if not item_year:
            item_year = (((item.get("aired") or {}).get("prop") or {}).get("from") or {}).get("year")
        if year and item_year and str(item_year) != str(year):
            continue
        jpg = ((item.get("images") or {}).get("jpg") or {})
        found.append({
            "title": item.get("title_english") or item.get("title") or query,
            "year": item_year,
            "genres": list_to_str([g.get("name") for g in item.get("genres") or []]),
            "plot": item.get("synopsis") or "",
            "poster_url": jpg.get("large_image_url") or jpg.get("image_url"),
            "rating": str(item.get("score") or ""),
            "languages": "",
            "url": item.get("url") or "",
            "kind": "anime",
            "provider": "jikan",
            "provider_id": str(item.get("mal_id")),
            "imdb_id": None,
        })
    return found


async def fetch_image(url, size=(720, 720)):
    if not DEENDAYAL_IMAGE_FETCH:
        logger.info("Image fetching is disabled")
        return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                if response.status != 200:
                    logger.warning("Failed to fetch image: HTTP %s", response.status)
                    return None
                content = await response.read()
        image = Image.open(BytesIO(content))
        image = image.resize(size, Image.LANCZOS)
        output = BytesIO()
        image.save(output, format="JPEG")
        output.seek(0)
        return output
    except Exception:
        logger.exception("Could not fetch poster image")
        return None
