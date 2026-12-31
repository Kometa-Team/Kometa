"""Defaults reuse existing translations for cleanup; user deletion strings stay exact."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ruamel.yaml import YAML

from modules.builder import CollectionBuilder
from modules.util import BuilderValidationError
from tests.conftest import FakeLogger
from tests.factories import make_builder, make_datafile, make_library_builder

PROVIDERS = [("channel4", "All 4"), ("paramount", "Showtime"), ("itvx", "BritBox"), ("hbomax", "Max"), ("appletv", "Apple TV+")]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def streaming():
    return YAML(typ="safe").load(ROOT / "defaults/both/streaming.yml")


def deletion_entries(streaming, key, library_type, overrides=None):
    dynamic = streaming["dynamic_collections"]["Streaming"]
    variables = {"name": "streaming", "key": key, "key_name": dynamic["data"][key]}
    for name, values in dynamic["template_variables"].items():
        if key in values or "default" in values:
            variables[name] = deepcopy(values.get(key, values.get("default")))
    df = make_datafile(library=SimpleNamespace(type=library_type, name="Streaming"), templates={"streaming": (streaming["templates"]["streaming"], {})}, temp_vars=overrides or {})
    return df.apply_template(dynamic["data"][key], key, {}, [variables], {})["delete_collections_named"]


def build_collection(monkeypatch, library_type, language, current, entries, *, fallback=None, translation_data=None, **extra):
    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    english = {
        "collections": {"streaming": {"name": "<<key_name>> <<library_translationU>>s", "summary": "Streaming on <<key_name>>"}},
        "key_names": {},
        "variables": {"library_translation": {"movie": "movie", "show": "show"}},
    }
    italian = {
        "collections": {"streaming": {"name": "<<library_translationU>> di <<key_name>>"}},
        "key_names": {},
        "variables": {"library_translation": {"movie": "film", "show": "serie"}},
    }
    if fallback == "name":
        italian["collections"]["streaming"].pop("name")
    elif fallback == "collection":
        italian["collections"] = {}
    elif fallback == "variable":
        italian["variables"] = {}
    config = MagicMock()
    translation_data = translation_data or {"en": english, "it": italian}
    config.GitHub.translation_keys = list(translation_data)
    config.GitHub.translation_yaml.side_effect = lambda lang: deepcopy(translation_data[lang])
    config.no_report = config.no_missing = True
    data = {"library_all": True, "translation_key": "streaming", "key_name": current, "delete_collections_named": deepcopy(entries), **extra}
    for attribute in ["translation_key", "key_name"]:
        if data.get(attribute) is None:
            data.pop(attribute)
    library = MagicMock()
    library.type = library_type
    library.is_show, library.is_movie, library.is_music = library_type == "Show", library_type == "Movie", False
    library.mass_collection_mode = None
    library.minimum_items = 1
    library.collection_order = "release"
    library.sync_mode = "sync"
    library.default_collection_order = None
    library.split.side_effect = lambda key: (key, "", key)
    metadata = MagicMock(language=language)
    return CollectionBuilder(config, metadata, "Picks", data, library=library)


def searched_names(builder):
    # The first lookup loads the current collection before deletion processing.
    return [call.args[0] for call in builder.library.get_collection.call_args_list if call.kwargs.get("force_search")][1:]


@pytest.mark.parametrize("key,legacy", PROVIDERS)
@pytest.mark.parametrize("library_type", ["Movie", "Show"])
@pytest.mark.parametrize("language", ["en", "it"])
def test_streaming_provider_migrations(monkeypatch, streaming, key, legacy, library_type, language):
    entries = deletion_entries(streaming, key, library_type)
    original = deepcopy(entries)
    current = streaming["dynamic_collections"]["Streaming"]["data"][key]
    builder = build_collection(monkeypatch, library_type, language, current, entries)
    names = searched_names(builder)
    assert f"{legacy} Movies" in names
    assert f"{legacy} Shows" in names
    if language == "it":
        assert f"{'Film' if library_type == 'Movie' else 'Serie'} di {legacy}" in names
    assert builder.name == (f"{current} {library_type}s" if language == "en" else f"{'Film' if library_type == 'Movie' else 'Serie'} di {current}")
    assert builder.name not in names
    assert not any("<<" in name or "key_name" in name for name in names)
    assert entries == original


@pytest.mark.parametrize("fallback", ["name", "collection", "variable"])
@pytest.mark.parametrize("library_type", ["Movie", "Show"])
def test_missing_translations_keep_existing_fallback(monkeypatch, library_type, fallback):
    builder = build_collection(monkeypatch, library_type, "it", "HBO Max", [{"key_name": "Max"}], fallback=fallback)
    names = searched_names(builder)
    assert f"Max {library_type}s" in names
    if fallback == "variable":
        assert f"{library_type} di Max" in names
        assert builder.name == f"{library_type} di HBO Max"
    else:
        assert builder.name == f"HBO Max {library_type}s"
    assert len(names) == len(set(names))


@pytest.mark.parametrize("override", [{"delete_collections_named": ["Custom old collection", "Max Movies"]}, {"delete_collections_named_hbomax": ["Custom old collection", "Max Movies"]}])
def test_user_deletion_override_remains_exact(monkeypatch, streaming, override):
    entries = deletion_entries(streaming, "hbomax", "Movie", override)
    assert entries == ["Custom old collection", "Max Movies"]
    builder = build_collection(monkeypatch, "Movie", "it", "HBO Max", entries)
    assert searched_names(builder) == ["Custom old collection", "Max Movies", "HBO Max Movies"]


def test_current_collection_is_protected_with_custom_name(monkeypatch):
    builder = build_collection(monkeypatch, "Movie", "it", "HBO Max", [{"key_name": "Max"}, "FILM DI MAX", "Film di Max"], name="Film di Max")
    assert builder.name == "Film di Max"
    assert "Max Movies" in searched_names(builder)
    assert not any(name.casefold() == builder.name.casefold() for name in searched_names(builder))


def test_exact_deletion_strings_without_translation(monkeypatch):
    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    builder = make_library_builder(monkeypatch, {"library_all": True, "delete_collections_named": ["Old Name", "Picks"]})
    assert searched_names(builder) == ["Old Name"]


@pytest.mark.parametrize("entry", [{"key_name": ""}, {"key_name": " "}, {"key_name": None}, {"key_name": 12}, {"key_name": "Max", "typo": True}])
def test_invalid_translation_entry_fails_before_deleting(monkeypatch, entry):
    deletion = MagicMock()
    monkeypatch.setattr(CollectionBuilder, "_delete_collections_named", deletion)
    with pytest.raises(BuilderValidationError, match="key_name"):
        build_collection(monkeypatch, "Movie", "it", "HBO Max", ["Old Name", entry])
    deletion.assert_not_called()


def test_key_name_entry_requires_translation_key(monkeypatch):
    with pytest.raises(BuilderValidationError, match="require a translation_key"):
        build_collection(monkeypatch, "Movie", "it", "HBO Max", [{"key_name": "Max"}], translation_key=None)


def test_deletion_uses_exact_lookup_and_keeps_current_collection(monkeypatch):
    monkeypatch.setattr("modules.builder.logger", FakeLogger())
    library = MagicMock()
    legacy = SimpleNamespace(title="Film di Max")
    library.get_collection.return_value = legacy
    builder = make_builder(library=library, name="Film di HBO Max")
    builder._delete_collections_named(["Film di HBO Max", "FILM DI HBO MAX", "Film di Max"])
    library.get_collection.assert_called_once_with("Film di Max", force_search=True)
    library.delete_collection.assert_called_once_with(legacy)


@pytest.mark.parametrize("names", ["Custom old collection", ["Custom old collection", "<<key_name>> Movies"]])
def test_literal_deletion_names_are_not_interpolated(monkeypatch, names):
    builder = build_collection(monkeypatch, "Movie", "it", "HBO Max", names)
    expected = names if isinstance(names, list) else [names]
    assert searched_names(builder) == expected + ["HBO Max Movies"]


@pytest.fixture
def other_translations():
    # Small snapshots of existing translation entries; no production translations are added.
    english_names = {
        "seasonal": "<<key_name>> <<library_translationU>>s",
        "network": "<<key_name>>",
        "letterboxd_top_250": "Letterboxd Top 250",
        "letterboxd_top_500": "Letterboxd Top 500",
        "top_100_black_directed": "Top 100 Black-Directed",
        "top_250_black_directed": "Top 250 Black-Directed",
        "top_100_animation": "Top 100 Animation",
        "top_250_animation": "Top 250 Animation",
        "golden_picture": "Golden Globes Best Picture Winners",
    }
    french_names = {
        **english_names,
        "seasonal": "<<library_translationU>>s <<key_name>>",
        "top_100_black_directed": "Top 100 des réalisateurs noirs",
        "top_250_black_directed": "Top 250 des réalisateurs noirs",
        "top_250_animation": "Top 250 des animations",
        "golden_picture": "Gagnants du meilleur film aux Golden Globes",
    }
    italian_names = {"seasonal": "<<library_translationU>> per <<key_name>>", "network": "<<key_name>>"}
    return {
        lang: {
            "collections": {key: {"name": name, "summary": ""} for key, name in names.items()},
            "key_names": dict(zip(["new_years_day", "christmas", "lgbtq_pride_month"], keys)),
            "variables": {"library_translation": {"movie": library_word}},
        }
        for lang, names, library_word, keys in [
            ("en", english_names, "movie", ["New Year's Day", "Christmas", "LGBTQ+ Pride Month"]),
            ("fr", french_names, "film", ["Le jour de l'An", "Noël", "Mois des fiertés"]),
            ("it", italian_names, "film", ["Capodanno", "Natale", "Mese del Pride LGBTQ+"]),
        ]
    }


@pytest.fixture
def seasonal():
    return YAML(typ="safe").load(ROOT / "defaults/movie/seasonal.yml")


SEASONS = ["years", "valentine", "patrick", "easter", "mother", "memorial", "father", "independence", "labor", "halloween", "veteran", "thanksgiving", "christmas", "aapi", "disabilities", "black_history", "lgbtq", "latinx", "women"]


@pytest.mark.parametrize("key", SEASONS)
@pytest.mark.parametrize("language", ["en", "fr", "it"])
def test_seasonal_legacy_prefixes(monkeypatch, seasonal, other_translations, key, language):
    dynamic = seasonal["dynamic_collections"]["Seasonal"]
    variables = {"name": "holiday", "key": key, "key_name": dynamic["data"][key]}
    for name, values in dynamic["template_variables"].items():
        if key in values or "default" in values:
            variables[name] = deepcopy(values.get(key, values.get("default")))
    df = make_datafile(library=SimpleNamespace(type="Movie", name="Movies"), templates={"holiday": (seasonal["templates"]["holiday"], {})})
    expanded = df.apply_template(dynamic["data"][key], key, {}, [variables], {})
    entries = expanded["delete_collections_named"]
    assert entries[1]["translation_key"] == "seasonal"
    builder = build_collection(monkeypatch, "Movie", language, dynamic["data"][key], entries, translation_data=other_translations, translation_key="seasonal", translation_prefix=expanded["translation_prefix"])
    names = searched_names(builder)
    assert entries[0] in names  # Existing literal English cleanup is retained, including older holiday wording.
    for entry in entries[1:]:
        assert entry["translation_prefix"] + builder.name in names
    assert builder.name not in names
    if key == "years" and language == "it":
        assert "🎊 Film per Capodanno" in names
    if key == "christmas" and language == "fr":
        assert "🎅 Films Noël" in names


@pytest.mark.parametrize("language", ["en", "fr", "it"])
@pytest.mark.parametrize(
    "current,legacy_key,old_name", [("Letterboxd Top 500", "letterboxd_top_250", "Letterboxd Top 250"), ("Top 250 Black-Directed", "top_100_black_directed", "Top 100 Black-Directed"), ("Top 250 Animation", "top_100_animation", "Top 100 Animation")]
)
def test_letterboxd_legacy_translation_keys(monkeypatch, other_translations, language, current, legacy_key, old_name):
    defaults = YAML(typ="safe").load(ROOT / "defaults/chart/letterboxd.yml")
    definition = defaults["collections"][current]
    translation_key = next(call["translation_key"] for call in definition["template"] if "translation_key" in call)
    builder = build_collection(monkeypatch, "Movie", language, None, definition["delete_collections_named"], translation_data=other_translations, translation_key=translation_key)
    expected = other_translations[language]["collections"].get(legacy_key, other_translations["en"]["collections"][legacy_key])["name"]
    names = searched_names(builder)
    assert old_name in names
    assert expected in names
    assert builder.name not in names
    assert len(names) == len(set(names))


@pytest.mark.parametrize("language", ["en", "fr"])
def test_network_and_universe_literal_cleanup_is_unchanged(monkeypatch, other_translations, language):
    network = YAML(typ="safe").load(ROOT / "defaults/show/network.yml")["dynamic_collections"]["Network"]["template_variables"]["delete_collections_named"]
    for current, legacy in network.items():
        builder = build_collection(monkeypatch, "Show", language, str(current), legacy, translation_data=other_translations, translation_key="network")
        assert searched_names(builder) == [legacy]
    universe = YAML(typ="safe").load(ROOT / "defaults/both/universe.yml")["dynamic_collections"]["Universe Collections"]
    for key, legacy in universe["template_variables"]["delete_collections_named"].items():
        current = universe["data"][key]
        builder = build_collection(monkeypatch, "Movie", language, None, legacy, translation_data=other_translations, translation_key=None, name=current)
        assert builder.name == current
        assert searched_names(builder) == [legacy]


@pytest.mark.parametrize("language", ["en", "fr"])
def test_golden_globes_keeps_current_localized_title(monkeypatch, other_translations, language):
    defaults = YAML(typ="safe").load(ROOT / "defaults/award/golden.yml")
    entries = defaults["collections"]["Golden Globes Best Picture Winners"]["delete_collections_named"]
    builder = build_collection(monkeypatch, "Movie", language, None, entries, translation_data=other_translations, translation_key="golden_picture")
    assert "Golden Globe Best Motion Pictures" in searched_names(builder)
    assert builder.name not in searched_names(builder)


@pytest.mark.parametrize("entry", [{"translation_key": ""}, {"translation_key": "missing"}, {"translation_prefix": "🎊 "}, {"key_name": "Max", "translation_prefix": None}, {"key_name": "Max", "translation_prefix": 1}])
def test_invalid_legacy_translation_entries_do_not_delete(monkeypatch, entry):
    deletion = MagicMock()
    monkeypatch.setattr(CollectionBuilder, "_delete_collections_named", deletion)
    with pytest.raises(BuilderValidationError, match="delete_collections_named"):
        build_collection(monkeypatch, "Movie", "it", "HBO Max", ["Old Name", entry])
    deletion.assert_not_called()


def test_prefix_override_protects_current_collection(monkeypatch, other_translations):
    builder = build_collection(monkeypatch, "Movie", "it", "New Year's Day", [{"key_name": "New Year's Day", "translation_prefix": "🎊 "}], translation_data=other_translations, translation_key="seasonal", translation_prefix="🎊 ")
    assert builder.name == "🎊 Film per Capodanno"
    assert builder.name not in searched_names(builder)


def test_explicit_legacy_translation_without_current_translation_key(monkeypatch, other_translations):
    builder = build_collection(monkeypatch, "Movie", "fr", None, [{"translation_key": "top_100_black_directed"}], translation_data=other_translations, translation_key=None)
    assert "Top 100 des réalisateurs noirs" in searched_names(builder)


@pytest.mark.parametrize("missing", ["name", "collection"])
def test_legacy_translation_falls_back_to_english(monkeypatch, other_translations, missing):
    if missing == "name":
        other_translations["fr"]["collections"]["top_100_black_directed"].pop("name")
    else:
        other_translations["fr"]["collections"].pop("top_100_black_directed")
    builder = build_collection(monkeypatch, "Movie", "fr", None, [{"translation_key": "top_100_black_directed"}], translation_data=other_translations, translation_key="top_250_black_directed")
    assert searched_names(builder) == ["Top 100 Black-Directed", "Top 250 Black-Directed"]
    assert builder.name == "Top 250 des réalisateurs noirs"
