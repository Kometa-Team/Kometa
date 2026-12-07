"""Template checks for ``defaults/overlays/streaming.yml``.

The template default is ``region: US``. Prime Video's TMDb provider ID is 9 in
AT, DE, GB, JP and US and 119 everywhere else, so the US default must query 9.
"""

from pathlib import Path

import pytest
import yaml

from tests.test_meta import make_datafile

STREAMING_FILE = Path(__file__).resolve().parent.parent / "defaults" / "overlays" / "streaming.yml"


def _providers(**variables):
    template = yaml.safe_load(STREAMING_FILE.read_text(encoding="utf-8"))["templates"]["mdb_streaming"]
    df = make_datafile(templates={"mdb_streaming": (template, {})}, data_type="Overlay")
    template_call = [{"name": "mdb_streaming", "key": "amazon", "tmdb_key": 9, **variables}]
    result = df.apply_template("Prime Video", "Prime Video", {}, template_call, {})
    return result["tmdb_discover"]["with_watch_providers"], result["tmdb_discover"]["watch_region"]


@pytest.mark.parametrize(
    "variables, expected",
    [
        ({}, (9, "US")),
        ({"region": "US"}, (9, "US")),
        ({"region": "DE"}, (9, "DE")),
        ({"region": "FR"}, (119, "FR")),
    ],
)
def test_prime_video_uses_the_provider_id_of_the_region(variables, expected):
    assert _providers(**variables) == expected
