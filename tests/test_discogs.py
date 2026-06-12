"""Offline tests for recon_discogs.py (Discogs API is mocked)."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import recon_discogs  # noqa: E402

FAKE_SEARCH = {"results": [
    {"id": 1111, "title": "The Barry Sisters - Their Greatest Yiddish Hits",
     "year": "1962", "label": ["Roulette"], "catno": "R 25156", "country": "US"},
    {"id": 2222, "title": "The Barry Sisters - Side By Side",
     "year": "1959", "label": ["Roulette"], "catno": "R 25080", "country": "US"},
]}
FAKE_RELEASE = {
    "title": "Their Greatest Yiddish Hits",
    "artists": [{"name": "The Barry Sisters"}],
    "year": 1962, "country": "US", "master_id": 333,
    "labels": [{"name": "Roulette", "catno": "R 25156"}],
    "formats": [{"name": "Vinyl", "descriptions": ["LP", "Mono"]}],
    "genres": ["Folk, World, & Country"], "styles": ["Yiddish"],
    "uri": "https://www.discogs.com/release/1111",
    "tracklist": [
        {"position": "A1", "title": "Chiribim Chiribom", "duration": "2:45"},
    ],
}


def fake_get(path, params=None):
    if path == "/database/search":
        return FAKE_SEARCH
    if path.startswith("/releases/"):
        return FAKE_RELEASE
    return None


@pytest.fixture()
def client():
    with patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        yield recon_discogs.app.test_client()


def test_manifest_declares_suggest_and_extend(client):
    m = client.get("/reconcile").get_json()
    assert m["suggest"]["property"]["service_path"] == "/reconcile/suggest/property"
    assert m["extend"]


def test_catno_match_boosts_to_automatch(client):
    queries = {"q0": {
        "query": "Greatest Yiddish Hits",
        "type": "release",
        "properties": [
            {"pid": "artist", "v": "Barry Sisters"},
            {"pid": "catno", "v": "R25156"},   # no space — normalization test
            {"pid": "year", "v": "1962"},
        ],
    }}
    r = client.post("/reconcile", data={"queries": json.dumps(queries)})
    results = r.get_json()["q0"]["result"]
    assert results[0]["id"] == "release/1111"
    assert results[0]["match"] is True
    assert results[1]["match"] is False


def test_property_suggest(client):
    r = client.get("/reconcile/suggest/property?prefix=cat").get_json()
    assert [p["id"] for p in r["result"]] == ["catno"]
    r = client.get("/reconcile/suggest/property?prefix=").get_json()
    assert "artist" in [p["id"] for p in r["result"]]


def test_data_extension(client):
    extend = {"ids": ["release/1111"],
              "properties": [{"id": "catno"}, {"id": "styles"},
                             {"id": "tracklist_json"}]}
    r = client.post("/reconcile", data={"extend": json.dumps(extend)})
    rows = r.get_json()["rows"]["release/1111"]
    assert rows["catno"][0]["str"] == "R 25156"
    assert rows["styles"][0]["str"] == "Yiddish"
    assert json.loads(rows["tracklist_json"][0]["str"])[0]["position"] == "A1"
