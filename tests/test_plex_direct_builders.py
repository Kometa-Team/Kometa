from types import SimpleNamespace
from unittest.mock import MagicMock

import modules.plex as plex_module
from modules.plex import Plex


def test_plex_rating_key_returns_direct_id_tuples():
    plex = Plex.__new__(Plex)
    assert plex.get_rating_keys("plex_rating_key", [123, 456]) == [(123, "ratingKey"), (456, "ratingKey")]


def test_plex_id_returns_metadata_id_tuples():
    plex = Plex.__new__(Plex)
    assert plex.get_rating_keys("plex_id", ["63e3eedd166819851638a316"]) == [("63e3eedd166819851638a316", "plex")]


def test_library_pilots_returns_first_episode_and_skips_shows_without_one(monkeypatch):
    class PilotNotFound(Exception):
        pass

    monkeypatch.setattr(plex_module, "NotFound", PilotNotFound)
    monkeypatch.setattr(plex_module, "logger", MagicMock())
    pilot = SimpleNamespace(ratingKey="pilot")
    show_with_pilot = SimpleNamespace(title="Has pilot", episode=lambda season, episode: pilot)

    def no_pilot(season, episode):
        raise PilotNotFound()

    show_without_pilot = SimpleNamespace(title="No pilot", episode=no_pilot)
    plex = Plex.__new__(Plex)
    plex.get_all = lambda target_keys=None: [show_with_pilot, show_without_pilot]

    assert plex.get_rating_keys("library_pilots", "episode") == [("pilot", "ratingKey")]
