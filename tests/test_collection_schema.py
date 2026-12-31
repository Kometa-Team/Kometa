# tests/test_collection_schema.py
import json
import os

import pytest
from jsonschema import validators
from jsonschema.exceptions import ValidationError, best_match

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "json-schema", "collection-schema.json")
PLAYLIST_SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "json-schema", "playlist-schema.json")

# Each entry keeps the schema itself so its id() cannot be reused by another object.
_VALIDATORS = {}


def validate(instance, schema):
    """Same as jsonschema.validate, but checks and builds each schema's validator once instead of on every call."""
    cached = _VALIDATORS.get(id(schema))
    if cached is None:
        cls = validators.validator_for(schema)
        cls.check_schema(schema)
        cached = _VALIDATORS[id(schema)] = (schema, cls(schema))
    error = best_match(cached[1].iter_errors(instance))
    if error is not None:
        raise error


@pytest.fixture(scope="module")
def collection_schema():
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def playlist_schema():
    with open(PLAYLIST_SCHEMA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _collection_with_discover(discover_block):
    """Wrap a tmdb_discover block in a minimal valid collection document."""
    return {"collections": {"Test": {"tmdb_discover": discover_block}}}


def _collection_with_builder(builder, value):
    return {"collections": {"Test": {builder: value}}}


def test_letterboxd_semantic_builders_pass(collection_schema):
    validate(_collection_with_builder("letterboxd_crew", {"role": "actor", "person": "marlon-brando"}), collection_schema)
    validate(_collection_with_builder("letterboxd_studio", {"studio": "a24", "sort_by": "release_date_newest"}), collection_schema)
    validate(_collection_with_builder("letterboxd_similar", "the-godfather"), collection_schema)


def test_letterboxd_crew_requires_supported_role(collection_schema):
    with pytest.raises(ValidationError):
        validate(_collection_with_builder("letterboxd_crew", {"role": "producer", "person": "albert-s-ruddy"}), collection_schema)


def test_letterboxd_semantic_builder_rejects_wrong_slug_attribute(collection_schema):
    with pytest.raises(ValidationError):
        validate(_collection_with_builder("letterboxd_genre", {"url": "https://letterboxd.com/films/genre/crime/"}), collection_schema)


@pytest.mark.parametrize("builder", ["tracearr_popular", "tracearr_binged", "tracearr_transcoded", "tracearr_watch_time"])
def test_tracearr_builder_passes(collection_schema, builder):
    validate(_collection_with_builder(builder, {"list_days": 30, "list_minimum": 2, "list_size": 20}), collection_schema)


def test_tracearr_builder_rejects_removed_list_buffer(collection_schema):
    with pytest.raises(ValidationError):
        validate(
            _collection_with_builder(
                "tracearr_popular",
                {"list_days": 30, "list_size": 20, "list_buffer": 10},
            ),
            collection_schema,
        )


def test_tracearr_builder_accepts_v2_filters(collection_schema):
    validate(
        _collection_with_builder(
            "tracearr_watch_time",
            {
                "user": "Anthony",
                "watched": True,
                "minimum_progress": 25,
                "maximum_progress": 90,
                "transcode": True,
                "video_decision": "transcode",
                "platform": "Apple TV",
                "genre": "Science Fiction",
            },
        ),
        collection_schema,
    )


def test_tracearr_in_progress_playlist_schema(playlist_schema):
    validate(
        {
            "playlists": {
                "Continue Watching": {
                    "tracearr_in_progress": {
                        "user": "Anthony",
                        "minimum_progress": 10,
                        "maximum_progress": 84,
                        "list_size": 20,
                    }
                }
            }
        },
        playlist_schema,
    )


def test_tracearr_watched_media_collection_and_playlist_schema(collection_schema, playlist_schema):
    value = {"user": "Anthony", "min_state": "partial", "list_days": 30, "list_size": 100}

    validate(_collection_with_builder("tracearr_watched_media", value), collection_schema)
    validate({"playlists": {"Watched Media": {"tracearr_watched_media": value}}}, playlist_schema)


@pytest.mark.parametrize(
    "value",
    ["tt0079945", 174, "tt0079945\n174\ntmdb:154", ["tt0079945", 174, "tmdb:154"]],
)
def test_inline_text_builder_passes_collection_and_playlist_schemas(collection_schema, playlist_schema, value):
    validate(_collection_with_builder("text", value), collection_schema)
    validate({"playlists": {"Test": {"text": value}}}, playlist_schema)


@pytest.mark.parametrize("value", [None, True, 1.5, {}, [], [["tt0079945"]]])
def test_inline_text_builder_rejects_invalid_structures(collection_schema, playlist_schema, value):
    with pytest.raises(ValidationError):
        validate(_collection_with_builder("text", value), collection_schema)
    with pytest.raises(ValidationError):
        validate({"playlists": {"Test": {"text": value}}}, playlist_schema)


def test_text_file_builder_passes_playlist_schema(playlist_schema):
    validate({"playlists": {"Test": {"text_file": ["priority.txt", "overflow.txt"]}}}, playlist_schema)


# ── Property validation ────────────────────────────────────────────────────────


def test_valid_shared_keys_pass(collection_schema):
    doc = _collection_with_discover(
        {
            "limit": 50,
            "sort_by": "popularity.asc",
            "with_genres": "28",
            "vote_average.gte": 7.0,
            "include_adult": False,
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_unknown_key_rejected(collection_schema):
    doc = _collection_with_discover({"limit": 50, "nonexistent_key": "value"})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_limit_must_be_integer(collection_schema):
    doc = _collection_with_discover({"limit": "fifty"})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_vote_average_must_be_number(collection_schema):
    doc = _collection_with_discover({"vote_average.gte": "high"})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_include_adult_must_be_boolean(collection_schema):
    doc = _collection_with_discover({"include_adult": "yes"})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_with_status_out_of_range(collection_schema):
    doc = _collection_with_discover({"with_status": 6})  # max is 5
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_with_type_out_of_range(collection_schema):
    doc = _collection_with_discover({"with_type": 7})  # max is 6
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_year_below_minimum(collection_schema):
    doc = _collection_with_discover({"year": 1799})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_with_status_at_maximum_valid(collection_schema):
    doc = _collection_with_discover({"with_status": 5})  # max is 5
    validate(doc, collection_schema)  # must not raise


def test_with_type_at_maximum_valid(collection_schema):
    doc = _collection_with_discover({"with_type": 6})  # max is 6
    validate(doc, collection_schema)  # must not raise


def test_array_of_blocks_valid(collection_schema):
    doc = _collection_with_discover(
        [
            {"limit": 20, "with_genres": "28"},
            {"limit": 30, "with_genres": "35"},
        ]
    )
    validate(doc, collection_schema)  # must not raise


def test_primary_release_year_below_minimum(collection_schema):
    doc = _collection_with_discover({"primary_release_year": 1799})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_first_air_date_year_below_minimum(collection_schema):
    doc = _collection_with_discover({"first_air_date_year": 1799})
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


# ── Cross-dependency rules ─────────────────────────────────────────────────────


def test_certification_country_without_certification_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "certification_country": "US",
            # missing: certification / certification.lte / certification.gte
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_certification_without_certification_country_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "certification": "PG-13",
            # missing: certification_country
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_certification_lte_without_certification_country_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "certification.lte": "PG-13",
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_certification_gte_without_certification_country_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "certification.gte": "PG-13",
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_certification_pair_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "certification_country": "US",
            "certification": "PG-13",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_certification_country_with_lte_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "certification_country": "US",
            "certification.lte": "R",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_watch_region_without_providers_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "watch_region": "US",
            # missing: with_watch_providers / without_watch_providers / with_watch_monetization_types
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_monetization_types_without_watch_region_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "with_watch_monetization_types": "flatrate",
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_without_watch_providers_without_watch_region_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "without_watch_providers": "8",
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_with_watch_providers_without_watch_region_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "with_watch_providers": "8",
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_watch_region_with_providers_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "watch_region": "US",
            "with_watch_providers": "8",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_watch_region_with_monetization_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "watch_region": "GB",
            "with_watch_monetization_types": "flatrate",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_watch_region_with_without_providers_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "watch_region": "US",
            "without_watch_providers": "9",
        }
    )
    validate(doc, collection_schema)  # must not raise


# ── Mutual exclusion ──────────────────────────────────────────────────────────


def test_movie_only_keys_pass(collection_schema):
    doc = _collection_with_discover(
        {
            "limit": 100,
            "with_cast": "500",
            "primary_release_year": 2023,
            "sort_by": "popularity.desc",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_tv_only_keys_pass(collection_schema):
    doc = _collection_with_discover(
        {
            "limit": 100,
            "with_networks": "213",
            "first_air_date_year": 2023,
            "sort_by": "popularity.desc",
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_mixed_movie_and_tv_keys_rejected(collection_schema):
    doc = _collection_with_discover(
        {
            "primary_release_year": 2023,  # movie-only
            "with_networks": "213",  # TV-only
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_tv_signal_disallows_movie_key(collection_schema):
    doc = _collection_with_discover(
        {
            "first_air_date_year": 2022,  # TV signal
            "with_cast": "500",  # movie-only — must be rejected
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_movie_signal_disallows_tv_key(collection_schema):
    doc = _collection_with_discover(
        {
            "with_cast": "500",  # movie signal
            "include_null_first_air_dates": True,  # TV-only — must be rejected
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_shared_only_allows_all_sort_options(collection_schema):
    """No movie/TV signal — sort_by is unconstrained."""
    doc = _collection_with_discover({"sort_by": "name.asc"})  # TV-only sort option
    validate(doc, collection_schema)  # must not raise (no signal present)


def test_movie_signal_restricts_sort_by(collection_schema):
    doc = _collection_with_discover(
        {
            "with_cast": "500",  # movie signal
            "sort_by": "name.asc",  # TV-only sort option — must be rejected
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_movie_signal_allows_movie_sort(collection_schema):
    doc = _collection_with_discover(
        {
            "with_cast": "500",
            "sort_by": "revenue.desc",  # movie sort option
        }
    )
    validate(doc, collection_schema)  # must not raise


def test_movie_signal_without_sort_by_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "with_cast": "500",  # movie signal, no sort_by specified
        }
    )
    validate(doc, collection_schema)  # must not raise — sort_by constraint only applies when present


def test_tv_signal_without_sort_by_valid(collection_schema):
    doc = _collection_with_discover(
        {
            "with_networks": "213",  # TV signal, no sort_by specified
        }
    )
    validate(doc, collection_schema)  # must not raise — sort_by constraint only applies when present


def test_tv_signal_restricts_sort_by(collection_schema):
    doc = _collection_with_discover(
        {
            "with_networks": "213",  # TV signal
            "sort_by": "revenue.desc",  # movie-only sort option — must be rejected
        }
    )
    with pytest.raises(ValidationError):
        validate(doc, collection_schema)


def test_tv_signal_allows_tv_sort(collection_schema):
    doc = _collection_with_discover(
        {
            "with_networks": "213",
            "sort_by": "name.asc",  # TV sort option
        }
    )
    validate(doc, collection_schema)  # must not raise


@pytest.mark.parametrize(
    "kind,builders",
    [
        ("overlay", {"library_pilots": True, "plex_pilots": True, "server_watchlist": "title.asc"}),
        ("playlist", {"library_pilots": True, "plex_pilots": True}),
    ],
)
def test_pilot_and_watchlist_builders_in_file_schemas(kind, builders):
    path = os.path.join(os.path.dirname(__file__), "..", "json-schema", f"{kind}-schema.json")
    with open(path, encoding="utf-8") as handle:
        schema = json.load(handle)
    for builder, value in builders.items():
        definition = {builder: value}
        if kind == "playlist":
            definition["libraries"] = ["Shows"]
        else:
            definition["overlay"] = {"name": "Pilot"}
        validate({f"{kind}s": {"Pilots": definition}}, schema)
    assert schema["definitions"][f"{kind}-definition"]["properties"]["plex_pilots"]["deprecated"]


def test_mojo_international_accepts_a_country_chart(collection_schema):
    validate(_collection_with_builder("mojo_international", {"range": "monthly", "range_data": "march", "year": 2020, "chart": "germany"}), collection_schema)


def test_mojo_international_rejects_unknown_attributes(collection_schema):
    with pytest.raises(ValidationError):
        validate(_collection_with_builder("mojo_international", {"range": "yearly", "year": 2020, "country": "germany"}), collection_schema)


def test_lidarr_add_missing_in_collection_schema(collection_schema):
    validate({"collections": {"Albums": {"builder_level": "album", "library_all": True, "lidarr_add_missing": True}}}, collection_schema)
    validate({"collections": {"Albums": {"builder_level": "album", "library_all": True, "lidarr_add_missing": False}}}, collection_schema)
    with pytest.raises(ValidationError):
        validate({"collections": {"Albums": {"builder_level": "album", "library_all": True, "lidarr_add_missing": "yes"}}}, collection_schema)


@pytest.mark.parametrize("names", ["Old Movies", ["Old Movies", {"key_name": "Max"}], [{"key_name": "Apple TV+"}], [{"translation_key": "top_100_black_directed"}], [{"key_name": "Christmas", "translation_prefix": "🎅 "}]])
def test_translated_deletion_names(collection_schema, names):
    validate({"collections": {"Test": {"translation_key": "streaming", "delete_collections_named": names}}}, collection_schema)


@pytest.mark.parametrize("entry", [{"key_name": ""}, {"key_name": " "}, {"key_name": 1}, {"key_name": "Max", "extra": True}, {}, {"translation_key": " "}, {"translation_prefix": "🎅 "}, {"key_name": "Christmas", "translation_prefix": 1}])
def test_invalid_translated_deletion_names(collection_schema, entry):
    with pytest.raises(ValidationError):
        validate({"collections": {"Test": {"translation_key": "streaming", "delete_collections_named": [entry]}}}, collection_schema)


@pytest.fixture(scope="module", params=["streaming", "seasonal"])
def deletion_template_schema(request):
    path = os.path.join(os.path.dirname(__file__), "..", "json-schema", "config-schema.json")
    with open(path, encoding="utf-8") as handle:
        schema = json.load(handle)
    return {"$ref": f"#/definitions/{request.param}-template-vars", "definitions": schema["definitions"]}


@pytest.mark.parametrize("field", ["delete_collections_named", "delete_collections_named_hbomax"])
@pytest.mark.parametrize(
    "names,valid",
    [
        ("Old Movies", True),
        (["Old Movies", {"key_name": "Max"}], True),
        ([{"translation_key": "top_100_black_directed"}], True),
        ([{"key_name": "Christmas", "translation_prefix": "🎅 "}], True),
        ([{"key_name": " "}], False),
        ([{"key_name": "Max", "extra": True}], False),
        ([{"translation_prefix": "🎅 "}], False),
    ],
)
def test_defaults_deletion_template_schema(deletion_template_schema, field, names, valid):
    if valid:
        validate({field: names}, deletion_template_schema)
    else:
        with pytest.raises(ValidationError):
            validate({field: names}, deletion_template_schema)
