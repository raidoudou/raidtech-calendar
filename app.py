import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests
from flask import Flask, Response, jsonify, render_template, request
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

app = Flask(__name__)
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = app.logger
# urllib3 logs full request paths on every retry (WARNING) and request (DEBUG), TMDB's api_key included.
# Failures are still logged here, without the key.
logging.getLogger("urllib3").setLevel(logging.ERROR)


def env_int(name, default, minimum=None):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = int(default)
    return max(minimum, value) if minimum is not None else value


SEERR_URL = os.environ.get("SEERR_URL", "").rstrip("/")
SEERR_API_KEY = os.environ.get("SEERR_API_KEY", "")
SEERR_PUBLIC_URL = (os.environ.get("SEERR_PUBLIC_URL") or SEERR_URL).rstrip("/")
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_BASE_URL = "https://api.themoviedb.org/3"
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
JELLYFIN_PUBLIC_URL = (os.environ.get("JELLYFIN_PUBLIC_URL") or JELLYFIN_URL).rstrip("/")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DIGEST_HOUR = min(23, env_int("DIGEST_HOUR", 9, 0))
DISCORD_INVITE_URL = os.environ.get("DISCORD_INVITE_URL", "").strip()
# Where people link Discord to their Jellyfin account. The Raidtech RPC widget lives on
# the Jellyfin preferences page and chains into JellyfinSecurity's link flow when needed.
DISCORD_LINK_URL = (os.environ.get("DISCORD_LINK_URL") or (
    f"{JELLYFIN_PUBLIC_URL}/web/#/mypreferencesmenu" if JELLYFIN_PUBLIC_URL else "")).strip()
BOT_API_TOKEN = os.environ.get("BOT_API_TOKEN", "").strip()
CALENDAR_PUBLIC_URL = os.environ.get("CALENDAR_PUBLIC_URL", "").rstrip("/")
WATCHING_DAYS = env_int("WATCHING_DAYS", 60, 1)
ANNOUNCE_PAST_DAYS = 7
MIN_TOKEN_LENGTH = 32

SYNC_SECONDS = env_int("SYNC_SECONDS", 3600, 300)
MEDIA_CACHE_HOURS = env_int("MEDIA_CACHE_HOURS", 6, 1)
SEASON_CACHE_HOURS = env_int("SEASON_CACHE_HOURS", 24, 1)
IDLE_RECHECK_HOURS = env_int("IDLE_RECHECK_HOURS", 72, 1)
PAST_DAYS = env_int("PAST_DAYS", 45, 0)
MISSING_AFTER_DAYS = env_int("MISSING_AFTER_DAYS", 2, 0)
LIBRARY_MOVIE_MAX_AGE_DAYS = env_int("LIBRARY_MOVIE_MAX_AGE_DAYS", 400, 0)
LANGUAGE = os.environ.get("LANGUAGE", "fr-FR")
RELEASE_REGION = os.environ.get("RELEASE_REGION", "FR").upper()
DB_PATH = os.environ.get("DB_PATH", "/app/data/raidtech-calendar.sqlite3")
TZ_NAME = os.environ.get("TZ", "Europe/Paris")
TMDB_IMAGE = "https://image.tmdb.org/t/p/w342"
SCHEMA_VERSION = "2"

try:
    LOCAL_TZ = ZoneInfo(TZ_NAME) if ZoneInfo else timezone.utc
except Exception:  # unknown zone or tzdata missing
    LOCAL_TZ = timezone.utc

CACHE = {"events": [], "last_sync": None, "error": None, "warnings": []}
LOCK = threading.Lock()
SYNC_LOCK = threading.Lock()
STARTED_AT = time.time()

# Shown publicly by /health and /api/events: the details (hosts, URLs) stay in the logs.
SYNC_ERROR = "La synchronisation a échoué, détails dans les journaux du serveur"
# Images come from TMDB; the cloudflareinsights hosts are Cloudflare Web Analytics, which Cloudflare
# injects into proxied pages. No frame-ancestors: the page can be embedded in Jellyfin.
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self' https://static.cloudflareinsights.com",
    "connect-src 'self' https://cloudflareinsights.com",
    "img-src 'self' data: https://image.tmdb.org",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
))

ICS_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
GENERIC_EPISODE_NAME = re.compile(r"^\s*(é|e)pisode\s*\d+\s*$", re.IGNORECASE)

HTTP = requests.Session()
HTTP.mount("http://", HTTPAdapter(max_retries=Retry(
    total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=("GET",), respect_retry_after_header=True,
)))
HTTP.mount("https://", HTTP.get_adapter("http://"))


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #

def local_now():
    return datetime.now(LOCAL_TZ)


def local_today():
    return local_now().date()


def window_start():
    return local_today() - timedelta(days=PAST_DAYS)


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def as_date(value):
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, TypeError):
        try:
            return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None


def iso_date(value):
    parsed = as_date(value)
    return parsed.isoformat() if parsed else None


def parse_ts(timestamp):
    try:
        parsed = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cache_is_fresh(timestamp, hours):
    fetched = parse_ts(timestamp)
    return bool(fetched) and datetime.now(timezone.utc) - fetched < timedelta(hours=hours)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #

def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


SCHEMA = """
    CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS media_cache (
        media_type TEXT NOT NULL, tmdb_id TEXT NOT NULL,
        details_json TEXT NOT NULL, fetched_at TEXT NOT NULL,
        PRIMARY KEY (media_type, tmdb_id)
    );
    CREATE TABLE IF NOT EXISTS season_cache (
        tmdb_id TEXT NOT NULL, season_number INTEGER NOT NULL,
        episodes_json TEXT NOT NULL, fetched_at TEXT NOT NULL,
        PRIMARY KEY (tmdb_id, season_number)
    );
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY, media_key TEXT NOT NULL,
        media_type TEXT NOT NULL, tmdb_id TEXT NOT NULL,
        date TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
        short TEXT NOT NULL, subtitle TEXT NOT NULL,
        poster TEXT NOT NULL, overview TEXT NOT NULL,
        season INTEGER, episode INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_events_date ON events(date);
    CREATE INDEX IF NOT EXISTS idx_events_media ON events(media_key);
    CREATE TABLE IF NOT EXISTS media_sync (
        media_key TEXT PRIMARY KEY, selection_json TEXT NOT NULL,
        synced_at TEXT NOT NULL, next_check TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS library (media_key TEXT PRIMARY KEY, jellyfin_id TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS availability (event_id TEXT PRIMARY KEY, jellyfin_id TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS notified_missing (event_id TEXT PRIMARY KEY, notified_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS audience (
        media_key TEXT NOT NULL, person_key TEXT NOT NULL,
        jellyfin_user_id TEXT, seerr_user_id INTEGER, name TEXT NOT NULL, reasons TEXT NOT NULL,
        PRIMARY KEY (media_key, person_key)
    );
"""


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db_connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = db.execute("SELECT value FROM sync_state WHERE key='schema_version'").fetchone()
        if not row or row["value"] != SCHEMA_VERSION:
            log.info("Migration du schéma SQLite vers la version %s (reconstruction du cache)", SCHEMA_VERSION)
            for table in ("events", "media_sync", "media_cache", "season_cache", "library",
                          "availability", "notified_missing", "audience"):
                db.execute(f"DROP TABLE IF EXISTS {table}")
            db.execute("DELETE FROM sync_state WHERE key='last_sync'")
        db.executescript(SCHEMA)
        set_state(db, "schema_version", SCHEMA_VERSION)


def set_state(db, key, value):
    db.execute("""
        INSERT INTO sync_state(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """, (key, value))


def get_state(key):
    with db_connect() as db:
        row = db.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


# --------------------------------------------------------------------------- #
# Upstream APIs
# --------------------------------------------------------------------------- #

def api_get(path, params=None):
    """Seerr / Jellyseerr API."""
    if not SEERR_URL:
        raise RuntimeError("SEERR_URL manquante")
    response = HTTP.get(
        f"{SEERR_URL}/api/v1/{path.lstrip('/')}",
        headers={"X-Api-Key": SEERR_API_KEY},
        params=params, timeout=30,
    )
    response.raise_for_status()
    return response.json()


def tmdb_api_get(path, params=None):
    if not TMDB_API_KEY:
        raise RuntimeError("TMDB_API_KEY manquante")
    query = dict(params or {})
    headers = {}
    # TMDB v4 Read Access Tokens are JWTs; v3 API keys are sent as api_key.
    if TMDB_API_KEY.count(".") == 2:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        query["api_key"] = TMDB_API_KEY
    try:
        response = HTTP.get(f"{TMDB_BASE_URL}/{path.lstrip('/')}",
                            headers=headers, params=query, timeout=30)
    except requests.RequestException as exc:
        # The URL may contain the v3 key: never let it reach the logs.
        raise requests.ConnectionError(
            f"TMDB injoignable pour {path} ({type(exc).__name__})") from None
    if not response.ok:
        raise requests.HTTPError(
            f"TMDB a répondu HTTP {response.status_code} pour {path}", response=response)
    return response.json()


def jellyfin_get(path, params=None):
    response = HTTP.get(
        f"{JELLYFIN_URL}/{path.lstrip('/')}",
        headers={"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'},
        params=params, timeout=30,
    )
    response.raise_for_status()
    return response.json()


def jellyfin_enabled():
    return bool(JELLYFIN_URL and JELLYFIN_API_KEY)


def is_not_found(exc):
    response = getattr(exc, "response", None)
    return response is not None and response.status_code == 404


def norm_guid(value):
    """Jellyfin ids appear with and without dashes depending on the endpoint."""
    return str(value or "").replace("-", "").lower()


def image_url(path):
    return f"{TMDB_IMAGE}{path}" if path else ""


# --------------------------------------------------------------------------- #
# Metadata normalisation (TMDB snake_case and Seerr camelCase -> one shape)
# --------------------------------------------------------------------------- #

def pick(data, *keys):
    for key in keys:
        if data.get(key) not in (None, ""):
            return data.get(key)
    return None


def normalize_episode(episode):
    return {
        "air_date": iso_date(pick(episode, "air_date", "airDate")),
        "season_number": int(pick(episode, "season_number", "seasonNumber") or 0),
        "episode_number": int(pick(episode, "episode_number", "episodeNumber") or 0),
        "name": episode.get("name") or "",
        "overview": episode.get("overview") or "",
    }


def normalize_releases(details):
    block = details.get("release_dates") or details.get("releases") or {}
    results = block.get("results") if isinstance(block, dict) else None
    releases = []
    for country in results or []:
        for entry in country.get("release_dates") or []:
            released = iso_date(entry.get("release_date"))
            if released:
                releases.append({
                    "country": (country.get("iso_3166_1") or "").upper(),
                    "type": int(entry.get("type") or 0),
                    "date": released,
                })
    return releases


def normalize_details(kind, details):
    normalized = {
        "poster_path": pick(details, "poster_path", "posterPath"),
        "overview": details.get("overview") or "",
    }
    if kind == "movie":
        normalized.update({
            "title": details.get("title") or "Film",
            "release_date": iso_date(pick(details, "release_date", "releaseDate")),
            "releases": normalize_releases(details),
        })
    else:
        next_episode = pick(details, "next_episode_to_air", "nextEpisodeToAir")
        normalized.update({
            "title": details.get("name") or "Série",
            "status": details.get("status") or "",
            "last_air_date": iso_date(pick(details, "last_air_date", "lastAirDate")),
            "seasons": [
                {
                    "season_number": int(pick(s, "season_number", "seasonNumber") or 0),
                    "air_date": iso_date(pick(s, "air_date", "airDate")),
                }
                for s in details.get("seasons") or []
                if str(pick(s, "season_number", "seasonNumber") or "").isdigit()
            ],
            "next_episode": normalize_episode(next_episode) if isinstance(next_episode, dict) else None,
        })
    return normalized


def fetch_details(kind, tmdb_id):
    if TMDB_API_KEY:
        params = {"language": LANGUAGE}
        if kind == "movie":
            params["append_to_response"] = "release_dates"
        return normalize_details(kind, tmdb_api_get(f"{kind}/{tmdb_id}", params))
    return normalize_details(kind, api_get(f"{kind}/{tmdb_id}", {"language": LANGUAGE}))


def fetch_season_raw(tmdb_id, season_number, language):
    getter = tmdb_api_get if TMDB_API_KEY else api_get
    payload = getter(f"tv/{tmdb_id}/season/{season_number}", {"language": language})
    return [normalize_episode(ep) for ep in payload.get("episodes") or []]


def is_generic_name(name):
    return not name or bool(GENERIC_EPISODE_NAME.match(name))


def fetch_season(tmdb_id, season_number):
    episodes = fetch_season_raw(tmdb_id, season_number, LANGUAGE)
    if LANGUAGE.lower().startswith("en") or not any(is_generic_name(e["name"]) for e in episodes):
        return episodes
    try:
        english = {e["episode_number"]: e for e in fetch_season_raw(tmdb_id, season_number, "en-US")}
    except requests.RequestException:
        return episodes
    for episode in episodes:
        fallback = english.get(episode["episode_number"])
        if not fallback:
            continue
        if is_generic_name(episode["name"]) and not is_generic_name(fallback["name"]):
            episode["name"] = fallback["name"]
        if not episode["overview"]:
            episode["overview"] = fallback["overview"]
    return episodes


def get_media_details(kind, tmdb_id):
    """Details in the normalized shape, or None when TMDB does not know the media."""
    with db_connect() as db:
        row = db.execute(
            "SELECT details_json, fetched_at FROM media_cache WHERE media_type=? AND tmdb_id=?",
            (kind, str(tmdb_id)),
        ).fetchone()
    if row and cache_is_fresh(row["fetched_at"], MEDIA_CACHE_HOURS):
        return json.loads(row["details_json"])
    try:
        details = fetch_details(kind, tmdb_id)
    except requests.RequestException as exc:
        if row:
            log.warning("Cache périmé utilisé pour %s/%s (%s)", kind, tmdb_id, exc)
            return json.loads(row["details_json"])
        if is_not_found(exc):
            log.warning("Média ignoré : TMDB ne trouve pas %s/%s", kind, tmdb_id)
            return None
        raise
    with db_connect() as db:
        db.execute("""
            INSERT INTO media_cache VALUES (?, ?, ?, ?)
            ON CONFLICT(media_type, tmdb_id) DO UPDATE SET
            details_json=excluded.details_json, fetched_at=excluded.fetched_at
        """, (kind, str(tmdb_id), json.dumps(details, ensure_ascii=False), iso_now()))
    return details


def get_season_episodes(tmdb_id, season_number):
    with db_connect() as db:
        row = db.execute(
            "SELECT episodes_json, fetched_at FROM season_cache WHERE tmdb_id=? AND season_number=?",
            (str(tmdb_id), int(season_number)),
        ).fetchone()
    if row and cache_is_fresh(row["fetched_at"], SEASON_CACHE_HOURS):
        return json.loads(row["episodes_json"])
    try:
        episodes = fetch_season(tmdb_id, season_number)
    except requests.RequestException as exc:
        if row:
            log.warning("Cache périmé utilisé pour la saison %s de %s (%s)", season_number, tmdb_id, exc)
            return json.loads(row["episodes_json"])
        if is_not_found(exc):
            log.warning("Saison %s ignorée : introuvable pour la série %s", season_number, tmdb_id)
            return []
        raise
    with db_connect() as db:
        db.execute("""
            INSERT INTO season_cache VALUES (?, ?, ?, ?)
            ON CONFLICT(tmdb_id, season_number) DO UPDATE SET
            episodes_json=excluded.episodes_json, fetched_at=excluded.fetched_at
        """, (str(tmdb_id), int(season_number), json.dumps(episodes, ensure_ascii=False), iso_now()))
    return episodes


# --------------------------------------------------------------------------- #
# Sources: Seerr requests + Jellyfin library
# --------------------------------------------------------------------------- #

def get_requests():
    if not SEERR_API_KEY:
        raise RuntimeError("SEERR_API_KEY manquante")
    items, skip, take = [], 0, 100
    while True:
        payload = api_get("request", {
            "take": take, "skip": skip, "filter": "approved",
            "sort": "added", "sortDirection": "desc",
        })
        batch = payload.get("results", []) if isinstance(payload, dict) else []
        items.extend(batch)
        total = (payload.get("pageInfo") or {}).get("results", 0)
        skip += len(batch)
        if not batch or len(batch) < take or (total and skip >= total):
            break
    return items


def get_jellyfin_media():
    """Returns (items, ok). ok=False means Jellyfin is configured but unreachable."""
    if not jellyfin_enabled():
        return [], True
    items, start = [], 0
    try:
        while True:
            payload = jellyfin_get("Items", {
                "Recursive": "true", "IncludeItemTypes": "Series,Movie",
                "Fields": "ProviderIds", "StartIndex": start, "Limit": 200,
            })
            batch = payload.get("Items", [])
            items.extend(batch)
            total = payload.get("TotalRecordCount", 0)
            if not batch or (total and len(items) >= total):
                break
            start += len(batch)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Jellyfin injoignable, bibliothèque ignorée pour ce cycle : %s", exc)
        return [], False

    media = []
    for item in items:
        kind = {"Series": "tv", "Movie": "movie"}.get(item.get("Type"))
        tmdb_id = (item.get("ProviderIds") or {}).get("Tmdb")
        if kind and tmdb_id:
            media.append({
                "mediaType": kind, "tmdbId": str(tmdb_id), "jellyfinId": item.get("Id") or "",
                "premiere": iso_date(item.get("PremiereDate")),
            })
    log.info("Jellyfin : %s médias parcourus, %s avec TMDB", len(items), len(media))
    return media, True


def collect_candidates():
    """Returns (candidates, library, jellyfin_ok, requesters).

    requesters maps media_key -> {Seerr user id: Jellyfin user id or None}.
    """
    candidates, requesters = {}, {}
    for req in get_requests():
        media = req.get("media") or {}
        kind = media.get("mediaType") or req.get("mediaType") or req.get("type")
        tmdb_id = media.get("tmdbId") or req.get("mediaId") or media.get("id")
        if kind not in ("movie", "tv") or not tmdb_id:
            continue
        requested_by = req.get("requestedBy") or {}
        if requested_by.get("id") is not None:
            requesters.setdefault(f"{kind}:{tmdb_id}", {})[int(requested_by["id"])] = (
                norm_guid(requested_by.get("jellyfinUserId")) or None)
        selection = candidates.setdefault((kind, str(tmdb_id)), {"seasons": set(), "all_seasons": False})
        seasons = req.get("seasons")
        if isinstance(seasons, list) and seasons:
            for season in seasons:
                number = season.get("seasonNumber") if isinstance(season, dict) else season
                if str(number).isdigit() and int(number) > 0:
                    selection["seasons"].add(int(number))
        else:
            selection["all_seasons"] = True

    jellyfin_items, jellyfin_ok = get_jellyfin_media()
    library = {}
    oldest_movie = local_today() - timedelta(days=LIBRARY_MOVIE_MAX_AGE_DAYS)
    for item in jellyfin_items:
        key = (item["mediaType"], item["tmdbId"])
        if item["jellyfinId"]:
            library[f"{key[0]}:{key[1]}"] = item["jellyfinId"]
        if item["mediaType"] == "movie":
            premiere = as_date(item["premiere"])
            # Old movies already in the library can't have an upcoming release.
            if key not in candidates and premiere and premiere < oldest_movie:
                continue
        selection = candidates.setdefault(key, {"seasons": set(), "all_seasons": False})
        if item["mediaType"] == "tv":
            selection["all_seasons"] = True
    return candidates, library, jellyfin_ok, requesters


# --------------------------------------------------------------------------- #
# Event building
# --------------------------------------------------------------------------- #

def movie_release_events(details):
    """Returns [(date, short, subtitle)] for the configured region."""
    releases = details.get("releases") or []

    def first(types, country):
        dates = [r["date"] for r in releases if r["country"] == country and r["type"] in types]
        return min(dates) if dates else None

    cinema = first({2, 3}, RELEASE_REGION) or details.get("release_date")
    digital = (first({4}, RELEASE_REGION) or first({4}, "US")
               or first({5}, RELEASE_REGION) or first({5}, "US"))
    if digital and (not cinema or digital <= cinema):
        return [(digital, "Streaming", "Sortie en streaming / VOD")]
    found = []
    if cinema:
        found.append((cinema, "Cinéma", "Sortie au cinéma"))
    if digital:
        found.append((digital, "Numérique", "Sortie numérique (VOD / streaming)"))
    return found


def relevant_seasons(details, selection, start):
    seasons = [s for s in details.get("seasons") or [] if s["season_number"] > 0]
    next_episode = details.get("next_episode")
    last_air = as_date(details.get("last_air_date"))
    if (details.get("status") in ("Ended", "Canceled") and not next_episode
            and last_air and last_air < start):
        return []
    chosen = set()
    dated = [s for s in seasons if s["air_date"]]
    if dated:
        chosen.add(max(dated, key=lambda s: (s["air_date"], s["season_number"]))["season_number"])
    for season in seasons:
        air = as_date(season["air_date"])
        if air is None or air >= start:
            chosen.add(season["season_number"])
    if next_episode and next_episode["season_number"] > 0:
        chosen.add(next_episode["season_number"])
    if not selection["all_seasons"]:
        chosen &= set(selection["seasons"])
    return sorted(chosen)


def build_events(kind, tmdb_id, selection):
    """Returns (events, idle). idle=True when nothing is upcoming (re-check less often)."""
    start, today = window_start(), local_today()
    details = get_media_details(kind, tmdb_id)
    if details is None:
        return [], True
    media_key = f"{kind}:{tmdb_id}"
    base = {
        "media_key": media_key, "media_type": kind, "tmdb_id": str(tmdb_id),
        "kind": kind, "title": details.get("title") or "",
        "poster": image_url(details.get("poster_path")),
        "season": None, "episode": None,
    }
    events = []

    if kind == "movie":
        for index, (released, short, subtitle) in enumerate(movie_release_events(details)):
            if as_date(released) < start:
                continue
            events.append({
                **base, "id": f"movie-{tmdb_id}-{index}", "date": released,
                "short": short, "subtitle": subtitle, "overview": details.get("overview") or "",
            })
    else:
        episodes = []
        for number in relevant_seasons(details, selection, start):
            episodes.extend(get_season_episodes(tmdb_id, number))
        if details.get("next_episode"):
            episodes.append(details["next_episode"])
        allowed = None if selection["all_seasons"] else set(selection["seasons"])
        seen = set()
        for episode in episodes:
            air = as_date(episode.get("air_date"))
            season, number = episode["season_number"], episode["episode_number"]
            if not air or air < start or season <= 0 or (allowed is not None and season not in allowed):
                continue
            event_id = f"tv-{tmdb_id}-s{season}-e{number}"
            if event_id in seen:
                continue
            seen.add(event_id)
            code = f"S{season:02d}E{number:02d}"
            events.append({
                **base, "id": event_id, "date": air.isoformat(),
                "short": code, "subtitle": f"{code} · {episode.get('name') or 'Épisode'}",
                "overview": episode.get("overview") or details.get("overview") or "",
                "season": season, "episode": number,
            })

    idle = not any(as_date(e["date"]) >= today for e in events)
    return events, idle


EVENT_COLUMNS = ("id", "media_key", "media_type", "tmdb_id", "date", "kind", "title",
                 "short", "subtitle", "poster", "overview", "season", "episode")


def load_events():
    with db_connect() as db:
        rows = db.execute("""
            SELECT e.id, e.date, e.kind, e.media_type, e.tmdb_id, e.title, e.short,
                   e.subtitle, e.poster, e.overview, e.season, e.episode,
                   a.jellyfin_id IS NOT NULL AS available,
                   COALESCE(a.jellyfin_id, l.jellyfin_id) AS jellyfin_id
            FROM events e
            LEFT JOIN availability a ON a.event_id = e.id
            LEFT JOIN library l ON l.media_key = e.media_key
            WHERE e.date >= ? ORDER BY e.date, e.title, e.season, e.episode
        """, (window_start().isoformat(),)).fetchall()
        state = dict(db.execute("SELECT key, value FROM sync_state").fetchall())
    events = []
    for row in rows:
        event = dict(row)
        event["available"] = bool(event["available"])
        event["missing"] = is_missing(event)
        events.append(event)
    return events, state.get("last_sync")


def is_missing(event):
    """Released a while ago but still not in Jellyfin: the download pipeline likely failed.

    Theatrical releases are ignored: a movie can only be expected once it is out digitally.
    """
    if not jellyfin_enabled() or event["available"]:
        return False
    if event["kind"] == "movie" and event["short"] not in ("Numérique", "Streaming"):
        return False
    return event["date"] <= (local_today() - timedelta(days=MISSING_AFTER_DAYS)).isoformat()


# --------------------------------------------------------------------------- #
# Jellyfin availability
# --------------------------------------------------------------------------- #

def jellyfin_episode_ids(series_id):
    payload = jellyfin_get(f"Shows/{series_id}/Episodes", {"IsMissing": "false"})
    found = {}
    for item in payload.get("Items", []):
        if item.get("LocationType") == "Virtual":
            continue
        season, first = item.get("ParentIndexNumber"), item.get("IndexNumber")
        if season is None or first is None:
            continue
        last = item.get("IndexNumberEnd") or first
        for number in range(int(first), int(last) + 1):
            found[(int(season), number)] = item.get("Id") or series_id
    return found


def compute_availability(library):
    """Returns ({event_id: Jellyfin item id}, media keys whose episodes could not be checked)."""
    if not library:
        return {}, set()
    horizon = (local_today() + timedelta(days=1)).isoformat()
    with db_connect() as db:
        rows = db.execute(
            "SELECT id, media_key, media_type, season, episode, date FROM events"
        ).fetchall()
    available, series_rows = {}, {}
    for row in rows:
        jellyfin_id = library.get(row["media_key"])
        if not jellyfin_id:
            continue
        if row["media_type"] == "movie":
            available[row["id"]] = jellyfin_id
        elif row["date"] <= horizon:
            series_rows.setdefault(row["media_key"], []).append(row)
    failed = set()
    for media_key, episodes in series_rows.items():
        try:
            present = jellyfin_episode_ids(library[media_key])
        except (requests.RequestException, ValueError) as exc:
            log.warning("Épisodes Jellyfin indisponibles pour %s : %s", media_key, exc)
            failed.add(media_key)
            continue
        for row in episodes:
            item_id = present.get((row["season"], row["episode"]))
            if item_id:
                available[row["id"]] = item_id
    return available, failed


def save_availability(available, failed):
    with db_connect() as db:
        # Keep the previous answer for series Jellyfin could not be asked about,
        # so a transient error never turns their episodes into "missing".
        keep = [row["id"] for row in db.execute(
            f"SELECT id FROM events WHERE media_key IN ({', '.join('?' * len(failed))})",
            tuple(failed)).fetchall()] if failed else []
        if keep:
            db.execute(f"DELETE FROM availability WHERE event_id NOT IN ({', '.join('?' * len(keep))})",
                       tuple(keep))
        else:
            db.execute("DELETE FROM availability")
        db.executemany("INSERT OR REPLACE INTO availability VALUES (?, ?)", available.items())


# --------------------------------------------------------------------------- #
# Audience: who cares about a release (for the Discord bot)
# --------------------------------------------------------------------------- #

def seerr_users():
    users, skip = [], 0
    while True:
        payload = api_get("user", {"take": 100, "skip": skip})
        batch = payload.get("results", []) if isinstance(payload, dict) else []
        users.extend(batch)
        skip += len(batch)
        total = (payload.get("pageInfo") or {}).get("results", 0)
        if not batch or len(batch) < 100 or (total and skip >= total):
            return users


def seerr_watchlist(user_id):
    keys, page = set(), 1
    while page <= 10:
        payload = api_get(f"user/{user_id}/watchlist", {"page": page})
        for item in payload.get("results") or []:
            if item.get("mediaType") in ("movie", "tv") and item.get("tmdbId"):
                keys.add(f"{item['mediaType']}:{item['tmdbId']}")
        if page >= int(payload.get("totalPages") or 1):
            return keys
        page += 1
    return keys


def jellyfin_user_items(user_id, params):
    """/Items?userId= on Jellyfin 10.9+, /Users/{id}/Items on older servers."""
    try:
        return jellyfin_get("Items", {**params, "userId": user_id}).get("Items", [])
    except requests.HTTPError as exc:
        if getattr(exc.response, "status_code", None) not in (400, 404):
            raise
        return jellyfin_get(f"Users/{user_id}/Items", params).get("Items", [])


def compute_audience(media_keys, requesters, library):
    """media_key -> {person_key: {jellyfin_user_id, seerr_user_id, name, reasons}}."""
    audience = {key: {} for key in media_keys}
    people = {}  # person_key -> identity

    def person(jellyfin_id=None, seerr_id=None, name=""):
        jellyfin_id = norm_guid(jellyfin_id) or None
        key = f"jf:{jellyfin_id}" if jellyfin_id else f"seerr:{seerr_id}"
        entry = people.setdefault(key, {"jellyfin_user_id": jellyfin_id, "seerr_user_id": seerr_id, "name": name})
        entry["seerr_user_id"] = entry["seerr_user_id"] or seerr_id
        entry["name"] = entry["name"] or name
        return key

    def add(media_key, person_key, reason):
        if media_key in audience:
            audience[media_key].setdefault(person_key, set()).add(reason)

    seerr_by_id = {}
    for user in seerr_users():
        seerr_by_id[int(user["id"])] = person(
            user.get("jellyfinUserId"), int(user["id"]),
            user.get("displayName") or user.get("jellyfinUsername") or user.get("username") or "")
        try:
            for media_key in seerr_watchlist(user["id"]) & set(media_keys):
                add(media_key, seerr_by_id[int(user["id"])], "watchlist")
        except (requests.RequestException, ValueError) as exc:
            log.debug("Watchlist Seerr indisponible pour %s : %s", user["id"], exc)

    for media_key, users in requesters.items():
        for seerr_id, jellyfin_id in users.items():
            key = seerr_by_id.get(seerr_id) or person(jellyfin_id, seerr_id)
            add(media_key, key, "requested")

    if jellyfin_enabled():
        by_item = {norm_guid(item_id): media_key for media_key, item_id in library.items()}
        since = (datetime.now(timezone.utc) - timedelta(days=WATCHING_DAYS)).isoformat()
        users = jellyfin_get("Users", {})
        for user in users if isinstance(users, list) else []:
            if (user.get("Policy") or {}).get("IsDisabled"):
                continue
            key = person(user.get("Id"), None, user.get("Name") or "")
            favorites = jellyfin_user_items(user["Id"], {
                "Filters": "IsFavorite", "IncludeItemTypes": "Series,Movie", "Recursive": "true"})
            for item in favorites:
                if norm_guid(item.get("Id")) in by_item:
                    add(by_item[norm_guid(item["Id"])], key, "favorite")
            played = jellyfin_user_items(user["Id"], {
                "Filters": "IsPlayed", "IncludeItemTypes": "Episode", "Recursive": "true",
                "SortBy": "DatePlayed", "SortOrder": "Descending", "Limit": 300})
            for item in played:
                last = (item.get("UserData") or {}).get("LastPlayedDate") or ""
                series = norm_guid(item.get("SeriesId"))
                if series in by_item and last and last.replace("Z", "+00:00") >= since:
                    add(by_item[series], key, "watching")

    return {
        media_key: {
            person_key: {**people[person_key], "reasons": sorted(reasons)}
            for person_key, reasons in persons.items()
        }
        for media_key, persons in audience.items() if persons
    }


def refresh_audience(requesters, library):
    start = (local_today() - timedelta(days=ANNOUNCE_PAST_DAYS)).isoformat()
    with db_connect() as db:
        keys = [row["media_key"] for row in db.execute(
            "SELECT DISTINCT media_key FROM events WHERE date >= ?", (start,))]
    try:
        audience = compute_audience(keys, requesters, library)
    except (requests.RequestException, ValueError, KeyError) as exc:
        log.warning("Audience non recalculée, valeurs précédentes conservées : %s", exc)
        return
    with db_connect() as db:
        db.execute("DELETE FROM audience")
        db.executemany("INSERT INTO audience VALUES (?, ?, ?, ?, ?, ?)", [
            (media_key, person_key, p["jellyfin_user_id"], p["seerr_user_id"], p["name"], json.dumps(p["reasons"]))
            for media_key, persons in audience.items() for person_key, p in persons.items()
        ])


def missing_payload(events):
    lines = []
    for event in events[:30]:
        icon = "🎬" if event["kind"] == "movie" else "📺"
        detail = event["subtitle"] if event["kind"] == "tv" else event["subtitle"].lower()
        lines.append(f"{icon} **{event['title']}** — {detail} (sorti le {as_date(event['date']):%d/%m})")
    if len(events) > 30:
        lines.append(f"… et {len(events) - 30} autre(s)")
    return {
        "username": "Raidtech Calendar",
        "embeds": [{
            "title": "⚠️ Sorti mais absent de Jellyfin",
            "description": "\n".join(lines),
            "color": 0xE5645A,
        }],
    }


def notify_missing(events):
    """Alert once per missing event. The first run only records the current backlog."""
    missing = [e for e in events if e.get("missing")]
    with db_connect() as db:
        already = {row["event_id"] for row in db.execute("SELECT event_id FROM notified_missing")}
        initialized = db.execute(
            "SELECT 1 FROM sync_state WHERE key='missing_initialized'").fetchone() is not None
    fresh = [e for e in missing if e["id"] not in already]
    if not fresh:
        return []
    sent = False
    if initialized and DISCORD_WEBHOOK_URL:
        try:
            requests.post(DISCORD_WEBHOOK_URL, json=missing_payload(fresh), timeout=15).raise_for_status()
            sent = True
            log.info("Alerte Discord : %s sortie(s) absente(s) de Jellyfin", len(fresh))
        except requests.RequestException as exc:
            log.warning("Alerte Discord impossible : %s", type(exc).__name__)
            return []  # retry on the next sync
    now = iso_now()
    with db_connect() as db:
        db.executemany("INSERT OR REPLACE INTO notified_missing VALUES (?, ?)",
                       [(e["id"], now) for e in fresh])
        set_state(db, "missing_initialized", "1")
        db.execute("DELETE FROM notified_missing WHERE event_id NOT IN (SELECT id FROM events)")
    return fresh if sent else []


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #

def refresh_cache(error=None, warnings=None):
    events, last_sync = load_events()
    with LOCK:
        CACHE.update(events=events, last_sync=last_sync, error=error, warnings=warnings or [])


def perform_sync():
    if not SYNC_LOCK.acquire(blocking=False):
        log.info("Synchronisation déjà en cours")
        return
    try:
        candidates, library, jellyfin_ok, requesters = collect_candidates()
        log.info("%s médias uniques détectés", len(candidates))
        now = datetime.now(timezone.utc)
        updated, failed, skipped = {}, [], 0

        with db_connect() as db:
            previous = {row["media_key"]: row for row in db.execute(
                "SELECT media_key, selection_json, next_check FROM media_sync").fetchall()}

        for (kind, tmdb_id), selection in candidates.items():
            media_key = f"{kind}:{tmdb_id}"
            selection_json = json.dumps(
                {"all_seasons": selection["all_seasons"], "seasons": sorted(selection["seasons"])},
                sort_keys=True)
            old = previous.get(media_key)
            next_check = parse_ts(old["next_check"]) if old else None
            if old and old["selection_json"] == selection_json and next_check and next_check > now:
                skipped += 1
                continue
            try:
                events, idle = build_events(kind, tmdb_id, selection)
            except Exception:
                failed.append(media_key)
                log.exception("Erreur de traitement pour %s", media_key)
                continue
            hours = IDLE_RECHECK_HOURS if idle else MEDIA_CACHE_HOURS
            updated[media_key] = (events, selection_json, (now + timedelta(hours=hours)).isoformat())

        with db_connect() as db:
            for media_key, (events, selection_json, next_check) in updated.items():
                db.execute("DELETE FROM events WHERE media_key=?", (media_key,))
                db.executemany(
                    f"INSERT OR REPLACE INTO events ({', '.join(EVENT_COLUMNS)}) "
                    f"VALUES ({', '.join('?' * len(EVENT_COLUMNS))})",
                    [tuple(event[c] for c in EVENT_COLUMNS) for event in events])
                db.execute("""
                    INSERT INTO media_sync (media_key, selection_json, synced_at, next_check)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(media_key) DO UPDATE SET selection_json=excluded.selection_json,
                    synced_at=excluded.synced_at, next_check=excluded.next_check
                """, (media_key, selection_json, now.isoformat(), next_check))

            # Only prune when every source answered, otherwise a Jellyfin outage
            # would wipe every library-only series from the calendar.
            if jellyfin_ok:
                active = {f"{kind}:{tmdb_id}" for kind, tmdb_id in candidates}
                for table in ("media_sync", "events"):
                    for row in db.execute(f"SELECT DISTINCT media_key FROM {table}").fetchall():
                        if row["media_key"] not in active:
                            db.execute(f"DELETE FROM {table} WHERE media_key=?", (row["media_key"],))
                db.execute("DELETE FROM library")
                db.executemany("INSERT INTO library VALUES (?, ?)", library.items())
            db.execute("DELETE FROM events WHERE date < ?", (window_start().isoformat(),))
            set_state(db, "last_sync", now.isoformat())

        if jellyfin_ok:
            save_availability(*compute_availability(library))

        warnings = list(failed)
        if not jellyfin_ok:
            warnings.append("jellyfin")
        if BOT_API_TOKEN and jellyfin_ok:
            refresh_audience(requesters, library)
        refresh_cache(warnings=warnings)
        if jellyfin_ok:
            try:
                notify_missing(CACHE["events"])
            except Exception:
                log.exception("Erreur lors de l'alerte des sorties manquantes")
        log.info("Synchronisation terminée : %s événements, %s actualisés, %s ignorés, %s erreurs",
                 len(CACHE["events"]), len(updated), skipped, len(failed))
    finally:
        SYNC_LOCK.release()


def sync_once():
    try:
        perform_sync()
    except Exception:
        with LOCK:
            CACHE["error"] = SYNC_ERROR
        log.exception("Échec de synchronisation")


def sync_loop():
    while True:
        sync_once()
        time.sleep(SYNC_SECONDS)


# --------------------------------------------------------------------------- #
# Discord daily digest
# --------------------------------------------------------------------------- #

def digest_payload(events):
    lines = []
    for event in events:
        icon = "🎬" if event["kind"] == "movie" else "📺"
        check = " ✅" if event.get("available") else ""
        detail = event["subtitle"] if event["kind"] == "tv" else event["short"]
        lines.append(f"{icon} **{event['title']}** — {detail}{check}")
    description = "\n".join(lines)
    if len(description) > 4000:
        description = description[:3990].rsplit("\n", 1)[0] + "\n…"
    return {
        "username": "Raidtech Calendar",
        "embeds": [{
            "title": "📅 Au programme aujourd'hui",
            "description": description,
            "color": 0x426DA9,
        }],
    }


def maybe_send_digest():
    now = local_now()
    if not DISCORD_WEBHOOK_URL or not (DIGEST_HOUR <= now.hour < DIGEST_HOUR + 3):
        return False
    today = now.date().isoformat()
    if get_state("last_digest") == today:
        return False
    with db_connect() as db:
        set_state(db, "last_digest", today)
    with LOCK:
        todays = [e for e in CACHE["events"] if e["date"] == today]
    if not todays:
        return False
    try:
        requests.post(DISCORD_WEBHOOK_URL, json=digest_payload(todays), timeout=15).raise_for_status()
        log.info("Récap Discord envoyé (%s événements)", len(todays))
        return True
    except requests.RequestException as exc:
        log.warning("Envoi du récap Discord impossible : %s", type(exc).__name__)
        return False


def digest_loop():
    while True:
        try:
            maybe_send_digest()
        except Exception:
            log.exception("Erreur du récap Discord")
        time.sleep(60)


# --------------------------------------------------------------------------- #
# iCalendar feed
# --------------------------------------------------------------------------- #

def ics_escape(text):
    # A lone \r counts as a line break for some parsers; other control characters are not allowed at all.
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = ICS_CONTROL_CHARS.sub("", text)
    return (text.replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\n", "\\n"))


def ics_fold(line):
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, current = [], b""
    for char in line:
        encoded = char.encode("utf-8")
        limit = 75 if not parts else 74
        if len(current) + len(encoded) > limit:
            parts.append(current.decode("utf-8"))
            current = b""
        current += encoded
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


def media_link(event):
    if not SEERR_PUBLIC_URL:
        return ""
    return f"{SEERR_PUBLIC_URL}/{event['media_type']}/{event['tmdb_id']}"


def build_ics(events, last_sync):
    stamp = (parse_ts(last_sync) or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = stamp.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Raidtech//Calendar//FR",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:Raidtech Calendar",
        f"X-WR-TIMEZONE:{TZ_NAME}", "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H",
    ]
    for event in events:
        start = as_date(event["date"])
        summary = f"{'🎬' if event['kind'] == 'movie' else '📺'} {event['title']} · {event['short']}"
        description = f"{event['subtitle']}\n\n{event['overview']}".strip()
        lines += [
            "BEGIN:VEVENT",
            f"UID:{event['id']}@raidtech-calendar",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
            f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{ics_escape(summary)}",
            f"DESCRIPTION:{ics_escape(description)}",
            "TRANSP:TRANSPARENT",
            f"CATEGORIES:{'Film' if event['kind'] == 'movie' else 'Série'}",
        ]
        link = media_link(event)
        if link:
            lines.append(f"URL:{link}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(ics_fold(line) for line in lines) + "\r\n"


# --------------------------------------------------------------------------- #
# HTTP routes
# --------------------------------------------------------------------------- #

def compute_asset_version():
    digest = hashlib.sha256()
    static_dir = os.path.join(app.root_path, "static")
    for name in sorted(os.listdir(static_dir)):
        with open(os.path.join(static_dir, name), "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()[:10]


ASSET_VERSION = compute_asset_version()


@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    return response


@app.route("/")
def index():
    response = app.make_response(render_template("index.html", v=ASSET_VERSION))
    # The page itself must never be cached by a CDN or the browser: it carries
    # the versioned asset URLs, which can then be cached for as long as needed.
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/api/events")
def api_events():
    with LOCK:
        payload = dict(CACHE)
    payload.update(
        today=local_today().isoformat(),
        past_days=PAST_DAYS,
        links={"seerr": SEERR_PUBLIC_URL, "jellyfin": JELLYFIN_PUBLIC_URL,
               "discord_invite": DISCORD_INVITE_URL, "discord_link": DISCORD_LINK_URL},
    )
    return jsonify(payload)


def event_links(event):
    links = {"tmdb": f"https://www.themoviedb.org/{event['media_type']}/{event['tmdb_id']}"}
    if SEERR_PUBLIC_URL:
        links["seerr"] = media_link(event)
    if JELLYFIN_PUBLIC_URL and event.get("jellyfin_id"):
        links["jellyfin"] = f"{JELLYFIN_PUBLIC_URL}/web/#/details?id={event['jellyfin_id']}"
    return links


def load_audience():
    with db_connect() as db:
        rows = db.execute(
            "SELECT media_key, jellyfin_user_id, seerr_user_id, name, reasons FROM audience").fetchall()
    audience = {}
    for row in rows:
        audience.setdefault(row["media_key"], []).append({
            "jellyfin_user_id": row["jellyfin_user_id"], "seerr_user_id": row["seerr_user_id"],
            "name": row["name"], "reasons": json.loads(row["reasons"]),
        })
    return audience


@app.route("/api/announcements")
def api_announcements():
    """Private feed for the Raidtech Discord bot: recent releases with who to notify."""
    if not BOT_API_TOKEN:
        return jsonify({"error": "BOT_API_TOKEN non configuré"}), 404
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(supplied.encode(), BOT_API_TOKEN.encode()):
        return jsonify({"error": "unauthorized"}), 401
    today = local_today()
    start = (today - timedelta(days=ANNOUNCE_PAST_DAYS)).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    with LOCK:
        events = [dict(e) for e in CACHE["events"] if start <= e["date"] <= end]
        last_sync = CACHE["last_sync"]
    audience = load_audience()
    for event in events:
        event["links"] = event_links(event)
        event["audience"] = audience.get(f"{event['media_type']}:{event['tmdb_id']}", [])
    return jsonify({
        "today": today.isoformat(),
        "last_sync": last_sync,
        "calendar_url": CALENDAR_PUBLIC_URL or request.host_url.rstrip("/"),
        "link_url": DISCORD_LINK_URL,
        "events": events,
    })


@app.route("/calendar.ics")
def calendar_ics():
    kind = request.args.get("type")
    with LOCK:
        events, last_sync = list(CACHE["events"]), CACHE["last_sync"]
    if kind in ("movie", "tv"):
        events = [e for e in events if e["kind"] == kind]
    return Response(build_ics(events, last_sync), mimetype="text/calendar",
                    headers={"Content-Disposition": 'inline; filename="raidtech-calendar.ics"'})


@app.route("/health")
def health():
    with LOCK:
        last_sync, error, warnings = CACHE["last_sync"], CACHE["error"], list(CACHE["warnings"])
    synced = parse_ts(last_sync)
    age = (datetime.now(timezone.utc) - synced).total_seconds() if synced else None
    grace = 3 * SYNC_SECONDS + 900
    stale = (age is None and time.time() - STARTED_AT > 900) or (age is not None and age > grace)
    configured = bool(SEERR_API_KEY and SEERR_URL)
    ok = configured and not stale
    return jsonify({
        "ok": ok,
        "configured": configured,
        "metadata_source": "tmdb" if TMDB_API_KEY else "seerr",
        "database": os.path.exists(DB_PATH),
        "last_sync": last_sync,
        "last_sync_age_seconds": int(age) if age is not None else None,
        "error": error,
        "warnings": warnings,
    }), 200 if ok else 503


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #

_STARTED = False


def warn_weak_token():
    """Only a warning: refusing the token would silently cut the bot off."""
    if BOT_API_TOKEN and len(BOT_API_TOKEN) < MIN_TOKEN_LENGTH:
        log.warning("BOT_API_TOKEN fait moins de %s caractères : génères-en un plus long "
                    "(openssl rand -base64 32)", MIN_TOKEN_LENGTH)


def bootstrap():
    global _STARTED
    if _STARTED:
        return
    _STARTED = True
    warn_weak_token()
    init_db()
    try:
        refresh_cache()
    except Exception:
        log.exception("Impossible de charger le cache SQLite au démarrage")
    if os.environ.get("DISABLE_BACKGROUND") == "1":
        return
    threading.Thread(target=sync_loop, name="sync", daemon=True).start()
    threading.Thread(target=digest_loop, name="digest", daemon=True).start()


if os.environ.get("RAIDTECH_NO_BOOTSTRAP") != "1":
    bootstrap()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("APP_PORT", "30050")), threaded=True)
