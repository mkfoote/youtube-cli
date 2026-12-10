from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from functools import lru_cache
from http.client import HTTPException
from itertools import zip_longest
from threading import Lock
from typing import Any, Callable, Iterable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import MusicMetadata, RecommendationProvider, RecommendedSong, Track
from .text import infer_artist_from_title, normalize_song_text, normalize_title_key, strip_metadata_noise

METADATA_ENRICH_LIMIT = 16
JsonData = dict[str, Any] | list[Any]
RequestParams = dict[str, str | int | float]
JsonFetcher = Callable[[str, RequestParams], JsonData]
_musicbrainz_lock = Lock()
_last_musicbrainz_request = 0.0


def fetch_json(base_url: str, params: RequestParams) -> JsonData:
    global _last_musicbrainz_request
    if base_url.startswith("https://musicbrainz.org/"):
        with _musicbrainz_lock:
            delay = 1.0 - (time.monotonic() - _last_musicbrainz_request)
            if delay > 0:
                time.sleep(delay)
            _last_musicbrainz_request = time.monotonic()
    url = f"{base_url}?{urlencode(params)}"
    request = Request(url, headers={"User-Agent": "youtube-cli/0.1 (https://github.com/mkfoote/youtube-cli)"})
    with urlopen(request, timeout=5) as response:
        data = json.load(response)
    return data if isinstance(data, (dict, list)) else {}


def seed_artist_title(seed: Track) -> tuple[str | None, str]:
    if seed.artist:
        return seed.artist, seed.title
    artist, title = infer_artist_from_title(seed.title)
    return artist, title


def dedupe_recommendations(songs: Iterable[RecommendedSong], *, limit: int) -> list[RecommendedSong]:
    seen: set[str] = set()
    result: list[RecommendedSong] = []
    for song in sorted(songs, key=lambda item: item.score, reverse=True):
        if not song.artist or not song.title:
            continue
        if song.key in seen:
            continue
        seen.add(song.key)
        result.append(song)
        if len(result) >= limit:
            break
    return result


class ListenBrainzRecommendationProvider:
    CATALOG_URL = "https://labs.api.listenbrainz.org/acr-lookup/json"
    SIMILAR_URL = "https://labs.api.listenbrainz.org/similar-recordings/json"
    ARTIST_SEARCH_URL = "https://musicbrainz.org/ws/2/artist/"
    RADIO_URL = "https://api.listenbrainz.org/1/lb-radio/artist"
    METADATA_URL = "https://api.listenbrainz.org/1/metadata/recording/"
    SIMILARITY_ALGORITHM = (
        "session_based_days_7500_session_300_contribution_5_threshold_15_limit_50_skip_30"
        "_top_n_listeners_1000"
    )

    def __init__(self, *, fetcher: JsonFetcher = fetch_json, verbose: bool = False) -> None:
        self.verbose = verbose
        # URL and parameter pairs form a cache key without changing the fetcher's interface.
        self._fetch = lru_cache(maxsize=128)(lambda url, params: fetcher(url, dict(params)))

    def recommendations(self, seed: Track, *, limit: int) -> list[RecommendedSong]:
        artist, title = seed_artist_title(seed)
        if not artist or not title or limit <= 0:
            return []

        # YouTube may supply both an artist field and a video title prefixed by it.
        title_artist, title_without_artist = infer_artist_from_title(title)
        if title_artist and catalog_key(title_artist) == catalog_key(artist):
            title = title_without_artist

        recording_id, artist_id = self._lookup_seed(artist, title)
        similar = self._similar_tracks(recording_id) if recording_id else []
        seed_key = RecommendedSong(artist, title, "", 0).key
        songs = self._rank(similar, seed_key=seed_key, source="listenbrainz-track", base_score=100)
        if len(songs) < min(limit, 6):
            artist_id = artist_id or self._find_artist(artist)
            if artist_id:
                songs.extend(
                    self._rank(
                        self._artist_radio(artist_id),
                        seed_key=seed_key,
                        source="listenbrainz-radio",
                        base_score=min((song.score for song in songs), default=100) - 1,
                    )
                )
        return dedupe_recommendations(songs, limit=limit)

    def _request(self, url: str, **params: str | int | float) -> JsonData:
        try:
            return self._fetch(url, tuple(params.items()))
        except (HTTPException, OSError, ValueError) as exc:
            if self.verbose:
                print(f"Recommendation lookup failed at {url}: {exc}", file=sys.stderr)
            return {}

    def _lookup_seed(self, artist: str, title: str) -> tuple[str | None, str | None]:
        # Preserve titles containing meaningful parentheses, then try the title without video tags.
        for candidate in dict.fromkeys((title, strip_metadata_noise(title))):
            if not candidate:
                continue
            rows = self._request(self.CATALOG_URL, artist_credit_name=artist, recording_name=candidate)
            for row in json_rows(rows):
                recording_id = mbid(row.get("recording_mbid"))
                if recording_id:
                    artists = row.get("artist_mbids")
                    artist_id = mbid(artists[0]) if isinstance(artists, list) and artists else None
                    return recording_id, artist_id
        return None, None

    def _find_artist(self, artist: str) -> str | None:
        escaped = artist.replace("\\", "\\\\").replace('"', '\\"')
        data = self._request(self.ARTIST_SEARCH_URL, query=f'artist:"{escaped}"', fmt="json", limit=8)
        if not isinstance(data, dict):
            return None
        for row in json_rows(data.get("artists")):
            if catalog_key(row.get("name")) == catalog_key(artist):
                return mbid(row.get("id"))
        return None

    def _similar_tracks(self, recording_id: str) -> list[tuple[str, str]]:
        rows = self._request(self.SIMILAR_URL, recording_mbids=recording_id, algorithm=self.SIMILARITY_ALGORITHM)
        return [
            (text(row.get("artist_credit_name")), text(row.get("recording_name")))
            for row in json_rows(rows)
            if mbid(row.get("recording_mbid")) != recording_id
        ]

    def _artist_radio(self, artist_id: str) -> list[tuple[str, str]]:
        groups = self._request(
            f"{self.RADIO_URL}/{artist_id}",
            mode="easy",
            max_similar_artists=6,
            max_recordings_per_artist=4,
            pop_begin=50,
            pop_end=100,
        )
        if not isinstance(groups, dict):
            return []
        # Interleave artists before requesting one batch of recording titles and credits.
        artist_tracks = [json_rows(rows) for rows in groups.values()]
        recording_ids = dict.fromkeys(
            recording_id
            for group in zip_longest(*artist_tracks)
            for row in group
            if row is not None and (recording_id := mbid(row.get("recording_mbid")))
        )
        if not recording_ids:
            return []
        metadata = self._request(self.METADATA_URL, recording_mbids=",".join(recording_ids), inc="artist")
        if not isinstance(metadata, dict):
            return []
        tracks: list[tuple[str, str]] = []
        for recording_id in recording_ids:
            item = metadata.get(recording_id)
            if not isinstance(item, dict):
                continue
            credit, recording = item.get("artist"), item.get("recording")
            if isinstance(credit, dict) and isinstance(recording, dict):
                tracks.append((text(credit.get("name")), text(recording.get("name"))))
        return tracks

    @staticmethod
    def _rank(
        tracks: list[tuple[str, str]], *, seed_key: str, source: str, base_score: float,
    ) -> list[RecommendedSong]:
        seen = {seed_key}
        artist_counts: Counter[str] = Counter()
        songs: list[RecommendedSong] = []
        for artist, title in tracks:
            if not artist or not title:
                continue
            artist_key = catalog_key(artist)
            score = base_score - len(songs) - 6 * artist_counts[artist_key]
            song = RecommendedSong(artist, title, source, score)
            if song.key in seen:
                continue
            seen.add(song.key)
            artist_counts[artist_key] += 1
            songs.append(song)
        return songs


def json_rows(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def catalog_key(value: Any) -> str:
    return "".join(char for char in text(value).casefold() if char.isalnum())


def mbid(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
        return value
    return None


class MusicBrainzEnricher:
    API_URL = "https://musicbrainz.org/ws/2/recording/"

    def __init__(
        self,
        *,
        fetcher: JsonFetcher = fetch_json,
        verbose: bool = False,
    ) -> None:
        self.fetcher = fetcher
        self.verbose = verbose
        self.cache: dict[tuple[str, str], MusicMetadata] = {}

    def enrich(self, seed: Track, songs: list[RecommendedSong]) -> list[RecommendedSong]:
        seed_artist, seed_title = seed_artist_title(seed)
        if not seed_artist:
            return songs
        seed_metadata = self.lookup(seed_artist, seed_title)
        seed_year = seed_metadata.year
        seed_tags = set(seed_metadata.tags)
        if seed_year is None and not seed_tags:
            return songs

        enriched: list[RecommendedSong] = []
        for song in songs:
            metadata = self.lookup(song.artist, song.title)
            score = song.score
            if seed_year is not None and metadata.year is not None:
                year_distance = abs(seed_year - metadata.year)
                if year_distance <= 7:
                    score += 18 - year_distance
                elif year_distance > 15:
                    score -= 6
            if seed_tags and metadata.tags:
                overlap = seed_tags & set(metadata.tags)
                score += min(12, len(overlap) * 4)
            enriched.append(
                RecommendedSong(
                    artist=song.artist,
                    title=song.title,
                    source=song.source,
                    score=score,
                    year=metadata.year,
                    tags=metadata.tags,
                )
            )
        return dedupe_recommendations(enriched, limit=len(enriched))

    def lookup(self, artist: str, title: str) -> MusicMetadata:
        key = (normalize_song_text(artist), normalize_title_key(title, artist))
        if key in self.cache:
            return self.cache[key]
        query = f'recording:"{title}" AND artist:"{artist}"'
        try:
            data = self.fetcher(
                self.API_URL,
                {"query": query, "fmt": "json", "limit": 3},
            )
        except Exception as exc:
            if self.verbose:
                print(f"MusicBrainz lookup failed artist={artist!r} title={title!r}: {exc}", file=sys.stderr)
            metadata = MusicMetadata()
        else:
            metadata = parse_musicbrainz_recording_metadata(data) if isinstance(data, dict) else MusicMetadata()
        self.cache[key] = metadata
        return metadata


def parse_musicbrainz_recording_metadata(data: dict[str, Any]) -> MusicMetadata:
    recordings = data.get("recordings", [])
    if not isinstance(recordings, list) or not recordings:
        return MusicMetadata()
    best = recordings[0]
    if not isinstance(best, dict):
        return MusicMetadata()
    year = parse_year(best.get("first-release-date"))
    if year is None:
        for release in best.get("releases", []) if isinstance(best.get("releases"), list) else []:
            if isinstance(release, dict):
                year = parse_year(release.get("date"))
                if year is not None:
                    break
    tags = tuple(
        tag.get("name", "").strip().lower()
        for tag in best.get("tags", [])
        if isinstance(tag, dict) and isinstance(tag.get("name"), str) and tag.get("name", "").strip()
    )
    return MusicMetadata(year=year, tags=tags)


def parse_year(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = re.match(r"^(\d{4})", value)
    if not match:
        return None
    year = int(match.group(1))
    return year if 1800 <= year <= 2100 else None


def enabled_recommenders() -> set[str]:
    enabled = {
        item.strip().lower()
        for item in os.environ.get("YOUTUBE_CLI_RECOMMENDER", "listenbrainz,youtube").split(",")
        if item.strip()
    }
    if "lastfm" in enabled:
        enabled.remove("lastfm")
        enabled.add("listenbrainz")
    return enabled


def build_recommendation_providers(*, verbose: bool) -> list[RecommendationProvider]:
    if "listenbrainz" in enabled_recommenders():
        return [ListenBrainzRecommendationProvider(verbose=verbose)]
    return []


def build_metadata_enricher(*, verbose: bool) -> MusicBrainzEnricher | None:
    if "musicbrainz" not in enabled_recommenders():
        return None
    return MusicBrainzEnricher(verbose=verbose)
