import logging
import os
import sys
from datetime import date, timedelta

import pytest
import requests

os.environ["RAIDTECH_NO_BOOTSTRAP"] = "1"
os.environ.setdefault("SEERR_URL", "http://seerr.test")
os.environ.setdefault("SEERR_API_KEY", "test-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as rc  # noqa: E402

TODAY = date(2026, 12, 1)


def d(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "DB_PATH", str(tmp_path / "test.sqlite3"))
    monkeypatch.setattr(rc, "local_today", lambda: TODAY)
    monkeypatch.setattr(rc, "TMDB_API_KEY", "")
    monkeypatch.setattr(rc, "JELLYFIN_URL", "")
    monkeypatch.setattr(rc, "JELLYFIN_API_KEY", "")
    monkeypatch.setattr(rc, "SEERR_PUBLIC_URL", "http://seerr.test")
    rc.init_db()
    rc.CACHE.update(events=[], last_sync=None, error=None, warnings=[])
    yield


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"HTTP {status}", response=response)


class FakeSeerr:
    """Seerr API double, serving camelCase metadata like the real thing."""

    def __init__(self):
        self.calls = []
        self.requests = []
        self.media = {}
        self.seasons = {}
        self.users = []
        self.watchlists = {}

    def __call__(self, path, params=None):
        self.calls.append((path, (params or {}).get("language")))
        if path == "request":
            return {"results": self.requests, "pageInfo": {"results": len(self.requests)}}
        if path == "user":
            return {"results": self.users, "pageInfo": {"results": len(self.users)}}
        if path.startswith("user/") and path.endswith("/watchlist"):
            return {"page": 1, "totalPages": 1, "results": self.watchlists.get(int(path.split("/")[1]), [])}
        parts = path.split("/")
        if len(parts) == 2:
            key = (parts[0], parts[1])
            if key not in self.media:
                raise http_error(404)
            return self.media[key]
        if len(parts) == 4 and parts[2] == "season":
            language = (params or {}).get("language")
            return {"episodes": self.seasons[(parts[1], int(parts[3]), language)]}
        raise AssertionError(path)


def episode(season, number, air, name=None):
    return {"seasonNumber": season, "episodeNumber": number, "airDate": air,
            "name": name or f"Episode title {number}", "overview": ""}


@pytest.fixture
def seerr(monkeypatch):
    fake = FakeSeerr()
    monkeypatch.setattr(rc, "api_get", fake)
    return fake


# ------------------------------------------------------------------ normalisation

def test_tmdb_and_seerr_shapes_match():
    tmdb = {"name": "Show", "poster_path": "/p.jpg", "status": "Returning Series",
            "seasons": [{"season_number": 1, "air_date": "2026-01-01"}],
            "next_episode_to_air": {"season_number": 1, "episode_number": 3, "air_date": "2026-12-05", "name": "x"}}
    seerr = {"name": "Show", "posterPath": "/p.jpg", "status": "Returning Series",
             "seasons": [{"seasonNumber": 1, "airDate": "2026-01-01"}],
             "nextEpisodeToAir": {"seasonNumber": 1, "episodeNumber": 3, "airDate": "2026-12-05", "name": "x"}}
    assert rc.normalize_details("tv", tmdb) == rc.normalize_details("tv", seerr)


def test_long_running_show_only_fetches_recent_seasons():
    details = rc.normalize_details("tv", {
        "name": "Simpsons", "status": "Returning Series",
        "seasons": [{"seasonNumber": n, "airDate": f"{1989 + n}-09-01"} for n in range(0, 38)]
                   + [{"seasonNumber": 38, "airDate": "2026-09-28"}],
    })
    assert rc.relevant_seasons(details, {"all_seasons": True, "seasons": set()}, rc.window_start()) == [38]


def test_ended_show_is_skipped():
    details = rc.normalize_details("tv", {
        "name": "Old", "status": "Ended", "lastAirDate": "2019-05-19",
        "seasons": [{"seasonNumber": 1, "airDate": "2011-04-17"}],
    })
    assert rc.relevant_seasons(details, {"all_seasons": True, "seasons": set()}, rc.window_start()) == []


def test_requested_seasons_restrict_selection():
    details = rc.normalize_details("tv", {
        "name": "S", "seasons": [{"seasonNumber": 1, "airDate": d(-500)}, {"seasonNumber": 2, "airDate": d(10)}],
    })
    assert rc.relevant_seasons(details, {"all_seasons": False, "seasons": {1}}, rc.window_start()) == []
    assert rc.relevant_seasons(details, {"all_seasons": False, "seasons": {2}}, rc.window_start()) == [2]


# ------------------------------------------------------------------ movies

def test_movie_cinema_and_digital_dates_for_region():
    details = rc.normalize_details("movie", {"title": "M", "releaseDate": d(-20), "releases": {"results": [
        {"iso_3166_1": "US", "release_dates": [{"type": 3, "release_date": d(-20)}, {"type": 4, "release_date": d(25)}]},
        {"iso_3166_1": "FR", "release_dates": [{"type": 3, "release_date": d(5)}]},
    ]}})
    assert rc.movie_release_events(details) == [
        (d(5), "Cinéma", "Sortie au cinéma"),
        (d(25), "Numérique", "Sortie numérique (VOD / streaming)"),
    ]


def test_streaming_only_movie_has_single_event():
    details = rc.normalize_details("movie", {"title": "M", "release_dates": {"results": [
        {"iso_3166_1": "FR", "release_dates": [{"type": 4, "release_date": d(3) + "T00:00:00.000Z"}]},
    ]}})
    assert rc.movie_release_events(details) == [(d(3), "Streaming", "Sortie en streaming / VOD")]


# ------------------------------------------------------------------ tv events

def test_tv_events_keep_recent_past_and_fill_generic_names(seerr):
    seerr.media[("tv", "10")] = {"name": "Anime", "posterPath": "/a.jpg", "status": "Returning Series",
                                 "seasons": [{"seasonNumber": 1, "airDate": d(-60)}]}
    seerr.seasons[("10", 1, "fr-FR")] = [
        episode(1, 1, d(-60), "Épisode 1"), episode(1, 2, d(-3), "Épisode 2"), episode(1, 3, d(4), "Le titre FR"),
    ]
    seerr.seasons[("10", 1, "en-US")] = [
        episode(1, 1, d(-60), "Pilot"), episode(1, 2, d(-3), "The Second"), episode(1, 3, d(4), "EN title"),
    ]
    events, idle = rc.build_events("tv", "10", {"all_seasons": True, "seasons": set()})
    assert not idle
    assert [(e["short"], e["subtitle"]) for e in events] == [
        ("S01E02", "S01E02 · The Second"),
        ("S01E03", "S01E03 · Le titre FR"),
    ]


def test_seerr_request_seasons_given_as_objects(seerr):
    seerr.requests = [{"type": "tv", "media": {"mediaType": "tv", "tmdbId": 5},
                       "seasons": [{"id": 1, "seasonNumber": 2}, {"id": 2, "seasonNumber": 3}]}]
    candidates, _, ok, _ = rc.collect_candidates()
    assert ok
    assert candidates[("tv", "5")] == {"seasons": {2, 3}, "all_seasons": False}


# ------------------------------------------------------------------ full sync

def setup_library(monkeypatch, seerr, jellyfin_down=False):
    monkeypatch.setattr(rc, "JELLYFIN_URL", "http://jf.test")
    monkeypatch.setattr(rc, "JELLYFIN_API_KEY", "jf")
    seerr.media[("tv", "20")] = {"name": "Library Show", "status": "Returning Series",
                                 "seasons": [{"seasonNumber": 1, "airDate": d(-10)}]}
    seerr.seasons[("20", 1, "fr-FR")] = [episode(1, 1, d(-10)), episode(1, 2, d(-3)), episode(1, 3, d(4))]
    seerr.media[("movie", "30")] = {"title": "Requested Movie", "releaseDate": d(12)}
    seerr.requests = [{"type": "movie", "media": {"mediaType": "movie", "tmdbId": 30}},
                      {"type": "movie", "media": {"mediaType": "movie", "tmdbId": 404}}]

    def jellyfin(path, params=None):
        if jellyfin_down:
            raise requests.ConnectionError("down")
        if path == "Items":
            return {"TotalRecordCount": 2, "Items": [
                {"Type": "Series", "Id": "jf-series", "ProviderIds": {"Tmdb": "20"}},
                {"Type": "Movie", "Id": "jf-old", "ProviderIds": {"Tmdb": "99"}, "PremiereDate": "1999-01-01T00:00:00Z"},
            ]}
        if path == "Shows/jf-series/Episodes":
            return {"Items": [
                {"Id": "ep1", "ParentIndexNumber": 1, "IndexNumber": 1, "LocationType": "FileSystem"},
                {"Id": "ep2", "ParentIndexNumber": 1, "IndexNumber": 2, "LocationType": "Virtual"},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(rc, "jellyfin_get", jellyfin)


def test_full_sync_with_availability(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    rc.perform_sync()
    events = {e["id"]: e for e in rc.CACHE["events"]}
    assert set(events) == {"tv-20-s1-e1", "tv-20-s1-e2", "tv-20-s1-e3", "movie-30-0"}
    assert events["tv-20-s1-e1"]["available"] is True
    assert events["tv-20-s1-e1"]["jellyfin_id"] == "ep1"
    assert events["tv-20-s1-e2"]["available"] is False  # virtual = missing
    assert events["tv-20-s1-e2"]["jellyfin_id"] == "jf-series"
    assert events["movie-30-0"]["jellyfin_id"] is None
    assert rc.CACHE["warnings"] == []  # 404 is not an error
    # old library movie never hits the metadata API
    assert not any(path == "movie/99" for path, _ in seerr.calls)

    # second sync: nothing is due, no metadata calls
    seerr.calls.clear()
    rc.perform_sync()
    assert [path for path, _ in seerr.calls] == ["request"]


def test_missing_flags(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    rc.perform_sync()
    missing = {e["id"]: e["missing"] for e in rc.CACHE["events"]}
    assert missing == {
        "tv-20-s1-e1": False,  # in Jellyfin
        "tv-20-s1-e2": True,   # aired 3 days ago, only a virtual item
        "tv-20-s1-e3": False,  # not aired yet
        "movie-30-0": False,   # theatrical release, not expected yet
    }


def test_missing_alerts_skip_backlog_then_fire_once(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    monkeypatch.setattr(rc, "DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    sent = []
    monkeypatch.setattr(rc.requests, "post", lambda url, json, timeout: sent.append(json) or type(
        "R", (), {"raise_for_status": lambda self: None})())
    rc.perform_sync()
    assert sent == []  # first run only records the existing backlog

    seerr.seasons[("20", 1, "fr-FR")].append(episode(1, 4, d(-5)))
    with rc.db_connect() as db:
        db.execute("UPDATE media_sync SET next_check='2000-01-01T00:00:00+00:00'")
        db.execute("DELETE FROM season_cache")
    rc.perform_sync()
    assert len(sent) == 1
    description = sent[0]["embeds"][0]["description"]
    assert "S01E04" in description and "S01E02" not in description

    rc.perform_sync()
    assert len(sent) == 1  # never twice


def test_failed_episode_check_keeps_previous_availability(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    rc.perform_sync()
    original = rc.jellyfin_get

    def flaky(path, params=None):
        if path.startswith("Shows/"):
            raise requests.ConnectionError("timeout")
        return original(path, params)

    monkeypatch.setattr(rc, "jellyfin_get", flaky)
    rc.perform_sync()
    events = {e["id"]: e for e in rc.CACHE["events"]}
    assert events["tv-20-s1-e1"]["available"] is True
    assert events["tv-20-s1-e1"]["missing"] is False


def setup_audience(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    monkeypatch.setattr(rc, "BOT_API_TOKEN", "s3cret")
    monkeypatch.setattr(rc, "JELLYFIN_PUBLIC_URL", "https://jf.test")
    seerr.requests[0]["requestedBy"] = {"id": 1, "jellyfinUserId": "AAAA-1111"}
    seerr.users = [
        {"id": 1, "displayName": "Alice", "jellyfinUserId": "aaaa-1111"},
        {"id": 2, "displayName": "Bob", "jellyfinUserId": None},
    ]
    seerr.watchlists = {2: [{"mediaType": "tv", "tmdbId": 20}]}
    library_jellyfin = rc.jellyfin_get
    recent = (rc.datetime.now(rc.timezone.utc) - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    old = (rc.datetime.now(rc.timezone.utc) - timedelta(days=200)).isoformat().replace("+00:00", "Z")

    def jellyfin(path, params=None):
        params = params or {}
        if path == "Users":
            return [{"Id": "aaaa1111", "Name": "alice"}, {"Id": "cccc3333", "Name": "carol"},
                    {"Id": "dddd4444", "Name": "dave"}, {"Id": "eeee", "Name": "off", "Policy": {"IsDisabled": True}}]
        if path == "Items" and "userId" in params:
            user, filters = params["userId"], params["Filters"]
            if user == "cccc3333" and filters == "IsFavorite":
                return {"Items": [{"Id": "jf-series"}]}
            if user == "dddd4444" and filters == "IsPlayed":
                return {"Items": [{"SeriesId": "jf-series", "UserData": {"LastPlayedDate": recent}}]}
            if user == "aaaa1111" and filters == "IsPlayed":
                return {"Items": [{"SeriesId": "jf-series", "UserData": {"LastPlayedDate": old}}]}
            return {"Items": []}
        return library_jellyfin(path, params)

    monkeypatch.setattr(rc, "jellyfin_get", jellyfin)


def test_audience_and_announcements(monkeypatch, seerr):
    setup_audience(monkeypatch, seerr)
    rc.perform_sync()
    client = rc.app.test_client()
    assert client.get("/api/announcements").status_code == 401
    assert client.get("/api/announcements", headers={"Authorization": "Bearer nope"}).status_code == 401
    data = client.get("/api/announcements", headers={"Authorization": "Bearer s3cret"}).json
    events = {e["id"]: e for e in data["events"]}
    assert "movie-30-0" not in events  # 12 days ahead, outside the window
    assert "tv-20-s1-e1" not in events  # 10 days ago, outside the window
    episode = events["tv-20-s1-e2"]
    assert episode["missing"] is True
    assert episode["links"]["jellyfin"].endswith("id=jf-series")  # series page until the episode lands
    who = {(p["name"], tuple(p["reasons"])) for p in episode["audience"]}
    assert who == {("Bob", ("watchlist",)), ("carol", ("favorite",)), ("dave", ("watching",))}
    bob = next(p for p in episode["audience"] if p["name"] == "Bob")
    assert bob == {"jellyfin_user_id": None, "seerr_user_id": 2, "name": "Bob", "reasons": ["watchlist"]}


def test_requesters_are_merged_with_their_jellyfin_account(monkeypatch, seerr):
    setup_audience(monkeypatch, seerr)
    audience = rc.compute_audience(["movie:30"], {"movie:30": {1: "aaaa1111"}}, {"tv:20": "jf-series"})
    assert list(audience["movie:30"].values()) == [{
        "jellyfin_user_id": "aaaa1111", "seerr_user_id": 1, "name": "Alice", "reasons": ["requested"]}]


def test_announcements_disabled_without_token():
    assert rc.app.test_client().get("/api/announcements").status_code == 404


def test_discord_links_exposed(monkeypatch):
    monkeypatch.setattr(rc, "DISCORD_INVITE_URL", "https://discord.gg/x")
    monkeypatch.setattr(rc, "DISCORD_LINK_URL", "https://jf.test/web/#/mypreferencesmenu")
    links = rc.app.test_client().get("/api/events").json["links"]
    assert links["discord_invite"] == "https://discord.gg/x"
    assert links["discord_link"].endswith("mypreferencesmenu")


def test_jellyfin_outage_does_not_wipe_library_events(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    rc.perform_sync()
    before = {e["id"] for e in rc.CACHE["events"]}
    setup_library(monkeypatch, seerr, jellyfin_down=True)
    with rc.db_connect() as db:
        db.execute("UPDATE media_sync SET next_check='2000-01-01T00:00:00+00:00'")
    rc.perform_sync()
    assert {e["id"] for e in rc.CACHE["events"]} == before
    assert rc.CACHE["warnings"] == ["jellyfin"]


# ------------------------------------------------------------------ http

def test_ics_feed_is_valid(monkeypatch, seerr):
    setup_library(monkeypatch, seerr)
    rc.perform_sync()
    client = rc.app.test_client()
    body = client.get("/calendar.ics").get_data(as_text=True)
    assert body.startswith("BEGIN:VCALENDAR\r\n") and body.endswith("END:VCALENDAR\r\n")
    assert body.count("BEGIN:VEVENT") == 4
    assert "DTSTART;VALUE=DATE:" + d(12).replace("-", "") in body
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))
    movies = client.get("/calendar.ics?type=movie").get_data(as_text=True)
    assert movies.count("BEGIN:VEVENT") == 1


def test_ics_escaping_and_folding():
    assert rc.ics_escape("a,b;c\nd\\") == "a\\,b\\;c\\nd\\\\"
    folded = rc.ics_fold("SUMMARY:" + "é" * 80)
    assert all(len(part.encode()) <= 75 for part in folded.split("\r\n"))
    assert folded.replace("\r\n ", "") == "SUMMARY:" + "é" * 80


def test_health_reports_stale_sync(monkeypatch):
    client = rc.app.test_client()
    monkeypatch.setattr(rc, "STARTED_AT", 0)
    assert client.get("/health").status_code == 503
    rc.CACHE["last_sync"] = rc.iso_now()
    response = client.get("/health")
    assert response.status_code == 200 and response.json["ok"] is True


def test_pages_render():
    client = rc.app.test_client()
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-cache"
    html = page.get_data(as_text=True)
    assert f"/static/app.js?v={rc.ASSET_VERSION}" in html
    assert f"/static/style.css?v={rc.ASSET_VERSION}" in html
    data = client.get("/api/events").json
    assert data["links"]["seerr"] == "http://seerr.test"
    assert data["today"] == TODAY.isoformat()


def test_digest_payload_and_window(monkeypatch):
    monkeypatch.setattr(rc, "DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    sent = []
    monkeypatch.setattr(rc.requests, "post", lambda url, json, timeout: sent.append(json) or type(
        "R", (), {"raise_for_status": lambda self: None})())
    rc.CACHE["events"] = [{"date": rc.local_now().date().isoformat(), "kind": "tv", "title": "Show",
                           "short": "S01E01", "subtitle": "S01E01 · Pilot", "available": True}]
    monkeypatch.setattr(rc, "DIGEST_HOUR", rc.local_now().hour)
    assert rc.maybe_send_digest() is True
    assert "**Show** — S01E01 · Pilot ✅" in sent[0]["embeds"][0]["description"]
    assert rc.maybe_send_digest() is False  # once a day


# ------------------------------------------------------------------ security

def test_tmdb_key_never_reaches_the_logs(monkeypatch, caplog):
    monkeypatch.setattr(rc, "TMDB_API_KEY", "fake-v3-key")
    monkeypatch.setattr(rc, "TMDB_BASE_URL", "http://127.0.0.1:9")  # nothing listens there: real retries
    monkeypatch.setattr(rc.HTTP.get_adapter("http://"), "max_retries", rc.Retry(total=1, backoff_factor=0))
    caplog.set_level(logging.DEBUG)  # like LOG_LEVEL=DEBUG: only the root logger changes
    with pytest.raises(requests.ConnectionError) as error:
        rc.tmdb_api_get("tv/1")
    assert "fake-v3-key" not in caplog.text
    assert "fake-v3-key" not in str(error.value)


def test_sync_error_details_are_logged_but_not_public(monkeypatch, caplog):
    def broken():
        raise requests.ConnectionError("HTTPConnectionPool(host='seerr.internal', port=5055)")

    monkeypatch.setattr(rc, "perform_sync", broken)
    rc.sync_once()
    client = rc.app.test_client()
    for path in ("/health", "/api/events"):
        response = client.get(path)
        assert response.json["error"] == rc.SYNC_ERROR
        assert "seerr.internal" not in response.get_data(as_text=True)
    assert "seerr.internal" in caplog.text


def test_ics_escape_neutralises_every_line_break():
    assert rc.ics_escape("a\rEND:VEVENT\r\nb\nc") == "a\\nEND:VEVENT\\nb\\nc"
    assert rc.ics_escape("a\x00\x0b\x0c\x1fb\tc") == "ab\tc"


@pytest.mark.parametrize("path", ["/", "/api/events", "/api/announcements", "/calendar.ics", "/health", "/static/app.js"])
def test_security_headers_on_every_response(path):
    headers = rc.app.test_client().get(path).headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    policy = headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy and "https://image.tmdb.org" in policy
    assert "unsafe-inline" not in policy
    assert "frame-ancestors" not in policy  # embedded in Jellyfin


@pytest.mark.parametrize("token, warned", [("", False), ("short", True), ("x" * 32, False)])
def test_short_bot_token_logs_a_warning(monkeypatch, caplog, token, warned):
    monkeypatch.setattr(rc, "BOT_API_TOKEN", token)
    rc.warn_weak_token()
    assert ("BOT_API_TOKEN" in caplog.text) is warned
    assert "short" not in caplog.text
