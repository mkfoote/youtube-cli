import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from youtube_cli.app import (
    MixCandidate,
    MusicBrainzEnricher,
    RecommendedSong,
    Track,
    MixPrefetcher,
    parse_musicbrainz_recording_metadata,
)
from youtube_cli.recommendations import ListenBrainzRecommendationProvider


ROADS = "8a49dba0-253a-4535-b87f-78bb035336ce"
PORTISHEAD = "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11"
TEARDROP = "f3bba4cd-8018-468b-902e-bc8f029593e5"


class RecommendationTests(unittest.TestCase):
    def test_listenbrainz_uses_catalog_match_and_spreads_out_repeat_artists(self) -> None:
        calls = []

        def fetcher(url, params):
            calls.append((url, params))
            if url == provider.CATALOG_URL:
                self.assertEqual(params, {"artist_credit_name": "Portishead", "recording_name": "Roads"})
                return [{"recording_mbid": ROADS, "artist_mbids": [PORTISHEAD]}]
            self.assertEqual(url, provider.SIMILAR_URL)
            self.assertEqual(params["recording_mbids"], ROADS)
            return [
                {"recording_mbid": ROADS, "artist_credit_name": "Portishead", "recording_name": "Roads"},
                {"artist_credit_name": "Massive Attack", "recording_name": "Teardrop"},
                {"artist_credit_name": "Massive Attack", "recording_name": "Teardrop (Remastered)"},
                {"artist_credit_name": "Massive Attack", "recording_name": "Angel"},
                {"artist_credit_name": "Zero 7", "recording_name": "In the Waiting Line"},
            ]

        provider = ListenBrainzRecommendationProvider(fetcher=fetcher)
        seed = Track("Portishead - Roads (Official Audio)", "stream", "seed", artist="Portishead")
        songs = provider.recommendations(seed, limit=3)

        self.assertEqual([song.label for song in songs], [
            "Massive Attack - Teardrop", "Zero 7 - In the Waiting Line", "Massive Attack - Angel",
        ])
        self.assertEqual(provider.recommendations(seed, limit=3), songs)
        self.assertEqual(len(calls), 2)

    def test_listenbrainz_uses_artist_radio_when_recording_has_no_match(self) -> None:
        calls = []

        def fetcher(url, params):
            calls.append(url)
            if url == provider.CATALOG_URL:
                return [{"recording_mbid": None}]
            if url == provider.ARTIST_SEARCH_URL:
                return {"artists": [{"name": "Portishead", "id": PORTISHEAD}]}
            if url == f"{provider.RADIO_URL}/{PORTISHEAD}":
                return {"artist": [{"recording_mbid": TEARDROP}, {"recording_mbid": ROADS}]}
            self.assertEqual(url, provider.METADATA_URL)
            self.assertEqual(params["recording_mbids"], f"{TEARDROP},{ROADS}")
            return {
                TEARDROP: {"artist": {"name": "Massive Attack"}, "recording": {"name": "Teardrop"}},
                ROADS: {"artist": {"name": "Portishead"}, "recording": {"name": "Roads"}},
            }

        provider = ListenBrainzRecommendationProvider(fetcher=fetcher)
        seed = Track("Unknown Song", "stream", "seed", artist="Portishead")

        songs = provider.recommendations(seed, limit=4)

        self.assertEqual([song.label for song in songs], ["Massive Attack - Teardrop", "Portishead - Roads"])
        self.assertTrue(all(song.source == "listenbrainz-radio" for song in songs))
        self.assertEqual(len(calls), 4)

    def test_prefetch_tops_up_listenbrainz_results_from_youtube(self) -> None:
        def fetcher(url, _params):
            if url == provider.CATALOG_URL:
                return [{"recording_mbid": ROADS, "artist_mbids": [PORTISHEAD]}]
            if url == provider.SIMILAR_URL:
                return [{"artist_credit_name": "Massive Attack", "recording_name": "Teardrop"}]
            raise TimeoutError("Radio unavailable")

        class Client:
            verbose = False
            seen = set()

            def resolve_recommended_song(self, song):
                return Track(song.title, "stream", "recommended", artist=song.artist)

            def mix_candidates(self, seed):
                yield MixCandidate("youtube", "related", 0)

            def resolve(self, url):
                return Track("Angel", "stream", url, artist="Massive Attack")

        provider = ListenBrainzRecommendationProvider(fetcher=fetcher)
        prefetcher = MixPrefetcher(Client(), buffer_size=2, recommendation_providers=[provider])
        seed = Track("Roads", "stream", "seed", artist="Portishead")

        self.assertEqual(prefetcher._prefetch_from_seed(seed), 2)
        self.assertEqual([track.title for track in prefetcher.snapshot()], ["Teardrop", "Angel"])

    def test_musicbrainz_metadata_parser_reads_year_and_tags(self) -> None:
        metadata = parse_musicbrainz_recording_metadata(
            {
                "recordings": [
                    {
                        "first-release-date": "1997-06-16",
                        "tags": [{"name": "alternative rock"}, {"name": "britpop"}],
                    }
                ]
            }
        )

        self.assertEqual(metadata.year, 1997)
        self.assertEqual(metadata.tags, ("alternative rock", "britpop"))

    def test_musicbrainz_enrichment_boosts_same_era_candidates(self) -> None:
        def fetcher(_url, params):
            query = params["query"]
            if "Seed Song" in query:
                return {"recordings": [{"first-release-date": "1974-01-01"}]}
            if "Same Era" in query:
                return {"recordings": [{"first-release-date": "1976-01-01"}]}
            if "Far Away" in query:
                return {"recordings": [{"first-release-date": "2005-01-01"}]}
            return {}

        enricher = MusicBrainzEnricher(fetcher=fetcher)
        seed = Track("Seed Song", "stream", "https://example.com/seed", artist="Seed Artist")
        songs = [
            RecommendedSong("Artist", "Far Away", "test", 50),
            RecommendedSong("Artist", "Same Era", "test", 50),
        ]

        enriched = enricher.enrich(seed, songs)

        self.assertEqual(enriched[0].title, "Same Era")
        self.assertGreater(enriched[0].score, enriched[1].score)

    def test_prefetch_uses_recommendation_provider_before_youtube_fallback(self) -> None:
        class Provider:
            def recommendations(self, seed, *, limit):
                return [RecommendedSong("Artist", "Recommended", "test", 100)]

        class Client:
            verbose = False

            def __init__(self):
                self.seen = set()
                self.fallback_called = False

            def resolve_recommended_song(self, song):
                return Track(song.title, "stream", f"https://example.com/{song.title}", artist=song.artist)

            def mix_candidates(self, seed):
                self.fallback_called = True
                return iter(())

        client = Client()
        prefetcher = MixPrefetcher(client, buffer_size=1, recommendation_providers=[Provider()])
        seed = Track("Seed", "stream", "https://example.com/seed", artist="Seed Artist")

        produced = prefetcher._prefetch_from_seed(seed)

        self.assertEqual(produced, 1)
        self.assertFalse(client.fallback_called)
        self.assertEqual(prefetcher.snapshot()[0].label, "Artist - Recommended")


if __name__ == "__main__":
    unittest.main()
