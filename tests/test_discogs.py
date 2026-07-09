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


def test_catno_type_in_manifest(client):
    m = client.get("/reconcile").get_json()
    assert "catno" in [t["id"] for t in m["defaultTypes"]]


def test_catno_normalization():
    assert recon_discogs.norm_catno("R 25156") == recon_discogs.norm_catno("r-25156")
    assert recon_discogs.norm_catno("R25156") == "r25156"


def test_catno_scoring_exact_and_prefix():
    exact = recon_discogs.score_catno("R-25156", {}, {"catno": "R 25156"})
    prefix = recon_discogs.score_catno("R25156", {}, {"catno": "R 25156-2"})
    assert exact == 100.0
    assert 85 <= prefix < 100


def test_catno_type_routes_to_catno_param(client):
    # capture params passed to the (mocked) search
    seen = {}
    orig = recon_discogs.discogs_get

    def spy(path, params=None):
        if path == "/database/search":
            seen.update(params or {})
        return orig(path, params)

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=spy):
        q = {"q0": {"query": "r-25156", "type": "catno",
                    "properties": [{"pid": "artist", "v": "Barry Sisters"}]}}
        r = client.post("/reconcile", data={"queries": json.dumps(q)})
    assert seen.get("catno") == "r-25156"
    assert seen.get("type") == "release"
    top = r.get_json()["q0"]["result"][0]
    assert top["id"] == "release/1111"
    assert top["match"] is True


def test_catno_query_with_extra_words_still_matches():
    # manual search box: 'rachel recordings r-1' should still score the R-1 release 100
    assert recon_discogs.score_catno("rachel recordings r-1", {}, {"catno": "R-1"}) == 100.0


def test_catno_exact_outranks_prefix():
    exact = recon_discogs.score_catno("R-1", {}, {"catno": "R-1"})
    prefix = recon_discogs.score_catno("R-1", {}, {"catno": "R-10"})
    assert exact == 100.0 and prefix == 90.0 and exact > prefix


def test_label_type_in_manifest(client):
    m = client.get("/reconcile").get_json()
    assert "label" in [t["id"] for t in m["defaultTypes"]]


def test_label_type_routes_to_label_search():
    fake_label_search = {"results": [
        {"id": 7001, "title": "Roulette", "type": "label"},
        {"id": 7002, "title": "Roulette Records (2)", "type": "label"},
    ]}
    seen = {}

    def fake_get(path, params=None):
        if path == "/database/search":
            seen.update(params or {})
            return fake_label_search
        return None

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        client = recon_discogs.app.test_client()
        q = {"q0": {"query": "Roulette", "type": "label"}}
        r = client.post("/reconcile", data={"queries": json.dumps(q)})
    assert seen.get("type") == "label"
    assert seen.get("q") == "Roulette"
    assert "release_title" not in seen
    top = r.get_json()["q0"]["result"][0]
    assert top["id"] == "label/7001"
    assert top["type"][0]["id"] == "label"
    assert top["match"] is True


def test_label_data_extension():
    fake_label = {
        "name": "Roulette",
        "profile": "American record label founded in 1957.",
        "parent_label": {"name": "EMI"},
        "sublabels": [{"name": "Roulette Jazz"}, {"name": "Tico"}],
        "urls": ["https://example.com/roulette"],
        "contact_info": "NYC",
        "uri": "https://www.discogs.com/label/7001",
    }

    def fake_get(path, params=None):
        if path.startswith("/labels/"):
            return fake_label
        return None

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        client = recon_discogs.app.test_client()
        # propose_properties should return label-specific props for type=label
        props = client.get("/reconcile/propose_properties?type=label").get_json()
        assert "profile" in [p["id"] for p in props["properties"]]
        extend = {"ids": ["label/7001"],
                  "properties": [{"id": "profile"}, {"id": "parent_label"},
                                 {"id": "sublabels"}, {"id": "discogs_url"}]}
        r = client.post("/reconcile", data={"extend": json.dumps(extend)})
    body = r.get_json()
    rows = body["rows"]["label/7001"]
    assert rows["profile"][0]["str"].startswith("American record label")
    assert rows["parent_label"][0]["str"] == "EMI"
    assert rows["sublabels"][0]["str"] == "Roulette Jazz, Tico"
    assert rows["discogs_url"][0]["str"] == "https://www.discogs.com/label/7001"
    assert "profile" in [m["id"] for m in body["meta"]]


def test_catno_label_matches_loosely():
    # bound label "Pathé" must count as a hit on a candidate labelled
    # "Pathé Actuelle" (loose name match, exact number).
    cand = {"catno": "03673", "label": ["Pathé Actuelle"], "title": "X - Y"}
    score = recon_discogs.score_catno("03673", {"label": "Pathé"}, cand)
    assert score == 100.0


def test_catno_number_outranks_label():
    # The number is strict and dominant: a perfect label on the WRONG number
    # must never beat the right number with a so-so label.
    right_num = {"catno": "03673", "label": ["Some Label"], "title": "A - B"}
    wrong_num = {"catno": "99999", "label": ["Pathé Actuelle"], "title": "A - B"}
    bound = {"label": "Pathé Actuelle"}
    assert recon_discogs.score_catno("03673", bound, right_num) > \
           recon_discogs.score_catno("03673", bound, wrong_num)


def test_catno_empty_catno_search_falls_back_to_freetext():
    rachel = {"id": 5001, "title": "Cantor - Songs", "catno": "R-1",
              "label": ["Rachel Recordings"], "year": "1955", "country": "US"}
    calls = []

    def fake_get(path, params=None):
        calls.append(dict(params or {}))
        if path != "/database/search":
            return None
        if "catno" in params and "q" not in params:
            return {"results": []}            # strict catno search misses
        return {"results": [rachel]}          # free-text fallback finds it

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        client = recon_discogs.app.test_client()
        q = {"q0": {"query": "rachel recordings r-1", "type": "catno"}}
        r = client.post("/reconcile", data={"queries": json.dumps(q)})
    # a free-text (q=) fallback call must have happened
    assert any("q" in c for c in calls)
    top = r.get_json()["q0"]["result"][0]
    assert top["id"] == "release/5001" and top["match"] is True


def test_catno_weak_strict_hits_still_freetext_merges():
    # The "Pathé 03673" case: strict catno= search returns noise (wrong catno),
    # so the right pressing must still be found via the free-text merge.
    noise = {"id": 9, "title": "Someone - Other", "catno": "ABC-1",
             "label": ["Whatever"], "year": "1990", "country": "DE"}
    pathe = {"id": 22263097, "title": "Jennie Goldstein - The Lost Youth",
             "catno": "03673", "label": ["Pathé Actuelle"],
             "year": "1924", "country": "US"}
    calls = []

    def fake_get(path, params=None):
        calls.append(dict(params or {}))
        if path != "/database/search":
            return None
        if "catno" in params and "q" not in params:
            return {"results": [noise]}        # strict catno= returns noise only
        return {"results": [pathe]}            # free-text finds the real one

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        client = recon_discogs.app.test_client()
        q = {"q0": {"query": "Pathe 03673", "type": "catno"}}
        r = client.post("/reconcile", data={"queries": json.dumps(q)})
    assert any("q" in c for c in calls)            # free-text merge happened
    top = r.get_json()["q0"]["result"][0]
    assert top["id"] == "release/22263097" and top["match"] is True


def test_catno_strong_strict_hits_skip_freetext():
    # When the strict catno= search already nails it, don't spend an extra call.
    good = {"id": 5001, "title": "Cantor - Songs", "catno": "R-1",
            "label": ["Rachel Recordings"], "year": "1955", "country": "US"}
    calls = []

    def fake_get(path, params=None):
        calls.append(dict(params or {}))
        if path != "/database/search":
            return None
        return {"results": [good]}

    import unittest.mock as mock
    with mock.patch.object(recon_discogs, "discogs_get", side_effect=fake_get):
        recon_discogs._release_cache.clear()
        client = recon_discogs.app.test_client()
        q = {"q0": {"query": "R-1", "type": "catno"}}
        client.post("/reconcile", data={"queries": json.dumps(q)})
    assert not any("q" in c for c in calls)        # no free-text fallback needed
