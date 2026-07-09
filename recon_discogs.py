"""
recon_discogs.py — An OpenRefine reconciliation service backed by the Discogs API.

Reconcile album/release titles against Discogs, with supporting columns
bound as structured search filters (not just fuzzy hints):

    artist, year, label, catno, country, format, barcode

Catalog number (catno) is especially powerful for LPs — when present it
often pins the exact pressing.

Setup:
    pip install flask rapidfuzz requests
    # EITHER a personal access token:
    export DISCOGS_TOKEN="your_token_here"
    # OR your app's consumer key/secret:
    export DISCOGS_KEY="your_key"
    export DISCOGS_SECRET="your_secret"
    python recon_discogs.py
    # OpenRefine -> Reconcile -> Add standard service ->
    #   http://localhost:8766/reconcile

In the reconciliation dialog, bind columns to properties by typing the
property name (artist, year, label, catno, ...) in the "As property" box.

Types:
    release (default) — a specific pressing/edition
    master            — the abstract album grouping all pressings
    label             — a record label / imprint

Data extension (Add columns from reconciled values) offers:
    discogs_id, master_id, year, labels, catno, country, formats,
    genres, styles, discogs_url, tracklist_json

Respects Discogs rate limits (60/min with token) with automatic throttling.
"""

import json
import logging
import os
import re
import threading
import time
import unicodedata

import requests as rq
from flask import Flask, request, jsonify
from rapidfuzz import fuzz

HOST = "0.0.0.0"
PORT = 8766
SERVICE_NAME = "Discogs"
USER_AGENT = "ShiraOpenRefineRecon/1.0 (Penn Libraries Judaica DH)"
TOKEN = os.environ.get("DISCOGS_TOKEN", "")
KEY = os.environ.get("DISCOGS_KEY", "")
SECRET = os.environ.get("DISCOGS_SECRET", "")
AUTHED = bool(TOKEN or (KEY and SECRET))

API = "https://api.discogs.com"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("recon")

app = Flask(__name__)
_release_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()

# --- polite rate limiting -------------------------------------------------
_rate_lock = threading.Lock()
_last_request = [0.0]
MIN_INTERVAL = 1.1 if AUTHED else 2.6  # 60/min authenticated, 25/min without


def discogs_get(path: str, params: dict | None = None) -> dict | None:
    with _rate_lock:
        wait = MIN_INTERVAL - (time.time() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.time()
    headers = {"User-Agent": USER_AGENT}
    params = dict(params or {})
    if TOKEN:
        params["token"] = TOKEN
    elif KEY and SECRET:
        headers["Authorization"] = f"Discogs key={KEY}, secret={SECRET}"
    try:
        r = rq.get(f"{API}{path}", params=params, headers=headers, timeout=20)
        if r.status_code == 429:
            log.warning("Discogs 429 rate limited; sleeping 30s")
            time.sleep(30)
            r = rq.get(f"{API}{path}", params=params, headers=headers, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception:
        log.exception("Discogs request FAILED: %s %s", path, params)
        return None


# --- normalization & scoring ----------------------------------------------

def normalize(s: str) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    for pat, rep in [
        (r"tsch|tsh|tch", "ch"),
        (r"sch", "sh"),
        (r"kh|ch(?=[aou])", "h"),
        (r"oi", "oy"),
        (r"ie", "i"),
        (r"w", "v"),
    ]:
        s = re.sub(pat, rep, s)
    return re.sub(r"\s+", " ", s).strip()


# Properties usable both as Discogs search filters and for scoring
FILTER_PROPS = ["artist", "year", "label", "catno", "country", "format", "barcode"]
FILTER_PROP_META = [
    {"id": "artist", "name": "Artist"},
    {"id": "year", "name": "Year"},
    {"id": "label", "name": "Label"},
    {"id": "catno", "name": "Catalog number"},
    {"id": "country", "name": "Country"},
    {"id": "format", "name": "Format (e.g. Vinyl, LP)"},
    {"id": "barcode", "name": "Barcode"},
]


def prop_value(props: list, pid: str) -> str:
    for p in props or []:
        if p.get("pid") == pid:
            v = p.get("v")
            if isinstance(v, list):
                v = " ".join(str(x) for x in v)
            return str(v or "").strip()
    return ""


def norm_catno(s: str) -> str:
    """Catalog numbers vary in spacing/case/punctuation across sources
    ('R 25156', 'R-25156', 'r25156' are the same). Collapse to compare."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def has_catno_match(query_catno: str, hits: list) -> bool:
    """True if some candidate's catno strongly matches a token of the query.
    Used to decide whether a strict `catno=` search actually found the right
    pressing, or just returned weak noise we should supplement with free-text."""
    tokens = {norm_catno(t) for t in re.split(r"\s+", query_catno)}
    tokens.add(norm_catno(query_catno))
    tokens = {t for t in tokens if t}
    for h in hits:
        c = norm_catno(h.get("catno", ""))
        if c and any(c == t or c.startswith(t) or t.startswith(c) for t in tokens):
            return True
    return False


def score_catno(query_catno: str, bound: dict, cand: dict) -> float:
    """Scoring when the reconciled cell IS a catalog number.

    The query may be a clean catno ('R-1'), or it may carry extra words —
    e.g. the manual search box where someone typed 'rachel recordings r-1'.
    So we compare the candidate catno against the whole normalized query AND
    each whitespace token of it, taking the best."""
    c = norm_catno(cand.get("catno", ""))
    q_full = norm_catno(query_catno)
    tokens = [norm_catno(t) for t in re.split(r"\s+", query_catno)]
    candidates_q = [t for t in ([q_full] + tokens) if t]

    if not c or not candidates_q:
        base = 0.0
    elif c in candidates_q:                       # exact match to query or a token
        base = 100.0
    elif any(c.startswith(t) or t.startswith(c) for t in candidates_q):
        base = 90.0                               # prefix (reissue suffixes like -2)
    elif any(c in t or t in c for t in candidates_q):
        base = 85.0                               # one contains the other
    else:
        base = float(max(fuzz.ratio(c, t) for t in candidates_q))

    # Supporting evidence refines/breaks ties but never overrides the catalog
    # number: it stays the strict, dominant signal (weight 0.85), while the
    # artist and label names are matched *loosely* (weight 0.15) — so a bound
    # label of "Pathé" still counts as a hit on "Pathé Actuelle".
    support = []
    if bound.get("artist"):
        cand_title = cand.get("title", "")
        cand_artist = cand_title.split(" - ", 1)[0] if " - " in cand_title else ""
        support.append(fuzz.token_set_ratio(normalize(bound["artist"]),
                                            normalize(cand_artist)))
    if bound.get("label"):
        cand_label = ", ".join(cand.get("label") or [])
        support.append(fuzz.token_set_ratio(normalize(bound["label"]),
                                            normalize(cand_label)))
    if support:
        base = 0.85 * base + 0.15 * (sum(support) / len(support))
    if bound.get("year") and str(cand.get("year", "")) == bound["year"]:
        base = min(100.0, base + 3)
    return base


def score_label(query_name: str, cand: dict) -> float:
    """Scoring when reconciling against Discogs labels. The search result
    'title' is the label name (sometimes with a disambiguation suffix like
    'Columbia (2)', which normalize() strips)."""
    return fuzz.token_set_ratio(normalize(query_name), normalize(cand.get("title", "")))


def score_candidate(query_title: str, bound: dict, cand: dict) -> float:
    # Discogs search result "title" is usually "Artist - Release Title"
    cand_title = cand.get("title", "")
    if " - " in cand_title:
        cand_artist, cand_release = cand_title.split(" - ", 1)
    else:
        cand_artist, cand_release = "", cand_title

    score = fuzz.token_set_ratio(normalize(query_title), normalize(cand_release))

    if bound.get("artist"):
        a = fuzz.token_set_ratio(normalize(bound["artist"]), normalize(cand_artist))
        score = 0.6 * score + 0.4 * a

    # hard evidence boosts
    if bound.get("catno") and cand.get("catno"):
        if normalize(bound["catno"]).replace(" ", "") == \
           normalize(cand["catno"]).replace(" ", ""):
            score = min(100.0, score + 15)
    if bound.get("year") and str(cand.get("year", "")) == bound["year"]:
        score = min(100.0, score + 5)

    return score


# --- reconciliation core ----------------------------------------------------

def candidate_name_desc(cand: dict, is_label: bool) -> tuple[str, str]:
    """Display name + a one-line disambiguating description for a Discogs
    search hit. Shared by reconciliation results and the entity-suggest list."""
    name = cand.get("title", "")
    if is_label:
        return name, ""
    bits = [str(cand.get("year") or ""),
            ", ".join(cand.get("label") or [])[:40],
            cand.get("catno") or "",
            cand.get("country") or ""]
    return name, " · ".join(b for b in bits if b)


def reconcile_one(q: dict) -> dict:
    query_title = q.get("query", "")
    limit = q.get("limit") or 5
    qtype = q.get("type") or "release"
    if isinstance(qtype, list):
        qtype = qtype[0] if qtype else "release"
    if isinstance(qtype, dict):
        qtype = qtype.get("id", "release")

    bound = {pid: prop_value(q.get("properties"), pid) for pid in FILTER_PROPS}

    # "catno" is a search mode, not a Discogs entity type: the cell value is a
    # catalog number, searched via the catno parameter. Results are releases.
    catno_mode = (qtype == "catno")
    label_mode = (qtype == "label")
    result_type = "release" if catno_mode else qtype

    if label_mode:
        # Labels are searched by name via the full-text q parameter; the
        # release-oriented filters (year, catno, ...) don't apply here.
        params = {"type": "label", "q": query_title, "per_page": 10}
    else:
        params = {"type": result_type, "per_page": 50 if catno_mode else 10}
        if catno_mode:
            params["catno"] = query_title
        else:
            params["release_title"] = query_title
        for pid in FILTER_PROPS:
            if bound[pid]:
                params[pid] = bound[pid]

    data = discogs_get("/database/search", params)
    hits = (data or {}).get("results", [])
    mode = "label" if label_mode else ("catno" if catno_mode else "title")
    log.info("search %r [%s] (filters %s) -> %d hits",
             query_title, mode,
             {k: v for k, v in bound.items() if v} or "none",
             len(hits))

    # Fall back to a Discogs full-text (q=) search when the strict search came
    # up empty — or, for catno mode, when it returned hits but none whose
    # catalog number actually matches (e.g. the cell was "Pathé 03673", where
    # the label word defeats a strict catno= lookup). Label search is already a
    # bare name query, so there is nothing to loosen.
    need_loose = not label_mode and (
        not hits or (catno_mode and not has_catno_match(query_title, hits)))
    if need_loose:
        if catno_mode:
            # A bare catno like "R-1" is non-unique across labels, and the typed
            # string may carry the label name ("rachel recordings r-1"). Search
            # full-text over label + catno + title, then merge with strict hits.
            terms = " ".join(t for t in [bound.get("label", ""), query_title] if t)
            loose = discogs_get("/database/search", {
                "q": terms or query_title, "type": "release", "per_page": 50,
            })
            extra = (loose or {}).get("results", [])
            seen = {h.get("id") for h in hits}
            hits = hits + [h for h in extra if h.get("id") not in seen]
        else:
            loose = discogs_get("/database/search", {
                "q": f"{bound.get('artist','')} {query_title}".strip(),
                "type": qtype, "per_page": 10,
            })
            hits = (loose or {}).get("results", []) or hits
        log.info("  loose retry -> %d hits", len(hits))

    results = []
    for cand in hits:
        cid = cand.get("id")
        if cid is None:
            continue
        if label_mode:
            score = score_label(query_title, cand)
        elif catno_mode:
            score = score_catno(query_title, bound, cand)
        else:
            score = score_candidate(query_title, bound, cand)
        name, extra = candidate_name_desc(cand, label_mode)
        if extra:
            name = f"{name} ({extra})"
        results.append({
            "id": f"{result_type}/{cid}",
            "name": name,
            "type": [{"id": result_type, "name": result_type.capitalize()}],
            "score": round(score, 1),
            "match": score >= 95,
        })
    results.sort(key=lambda r: r["score"], reverse=True)
    if results:
        log.info("  top: %.1f  %s", results[0]["score"], results[0]["name"])
    return {"result": results[:limit]}


# --- data extension -----------------------------------------------------------

EXTEND_PROPS = [
    {"id": "discogs_id", "name": "Discogs ID"},
    {"id": "master_id", "name": "Master ID"},
    {"id": "year", "name": "Year"},
    {"id": "labels", "name": "Label(s)"},
    {"id": "catno", "name": "Catalog number"},
    {"id": "country", "name": "Country"},
    {"id": "formats", "name": "Format(s)"},
    {"id": "genres", "name": "Genres"},
    {"id": "styles", "name": "Styles"},
    {"id": "discogs_url", "name": "Discogs URL"},
    {"id": "tracklist_json", "name": "Tracklist (JSON: position/title/duration)"},
]

# Labels are a different entity, so they get their own extension properties.
LABEL_EXTEND_PROPS = [
    {"id": "discogs_id", "name": "Discogs ID"},
    {"id": "profile", "name": "Profile"},
    {"id": "parent_label", "name": "Parent label"},
    {"id": "sublabels", "name": "Sublabels"},
    {"id": "urls", "name": "URLs"},
    {"id": "contact_info", "name": "Contact info"},
    {"id": "discogs_url", "name": "Discogs URL"},
]


def get_entity_cached(entity_id: str) -> dict | None:
    """entity_id like 'release/123' or 'master/456'."""
    with _cache_lock:
        if entity_id in _release_cache:
            return _release_cache[entity_id]
    kind, _, num = entity_id.partition("/")
    collection = {"release": "releases", "master": "masters", "label": "labels"}.get(
        kind, "releases")
    path = f"/{collection}/{num}"
    data = discogs_get(path)
    if data is not None:
        with _cache_lock:
            _release_cache[entity_id] = data
    return data


def extend_entity(entity_id: str, prop_ids: list[str]) -> dict:
    d = get_entity_cached(entity_id)
    if d is None:
        return {pid: [] for pid in prop_ids}
    kind, _, num = entity_id.partition("/")

    def s(v):
        return [{"str": str(v)}] if v not in (None, "", []) else []

    values: dict[str, list] = {}
    for pid in prop_ids:
        if pid == "discogs_id":
            values[pid] = s(num)
        elif pid == "master_id":
            values[pid] = s(d.get("master_id") or (num if kind == "master" else ""))
        elif pid == "year":
            values[pid] = s(d.get("year"))
        elif pid == "labels":
            values[pid] = s(", ".join(l.get("name", "") for l in d.get("labels") or []))
        elif pid == "catno":
            values[pid] = s(", ".join(l.get("catno", "") for l in d.get("labels") or []
                                      if l.get("catno") and l["catno"] != "none"))
        elif pid == "country":
            values[pid] = s(d.get("country"))
        elif pid == "formats":
            values[pid] = s(", ".join(
                f.get("name", "") + (" (" + ", ".join(f.get("descriptions", [])) + ")"
                                     if f.get("descriptions") else "")
                for f in d.get("formats") or []))
        elif pid == "genres":
            values[pid] = s(", ".join(d.get("genres") or []))
        elif pid == "styles":
            values[pid] = s(", ".join(d.get("styles") or []))
        elif pid == "profile":
            values[pid] = s(d.get("profile"))
        elif pid == "parent_label":
            values[pid] = s((d.get("parent_label") or {}).get("name"))
        elif pid == "sublabels":
            values[pid] = s(", ".join(sl.get("name", "") for sl in d.get("sublabels") or []))
        elif pid == "urls":
            values[pid] = s(", ".join(d.get("urls") or []))
        elif pid == "contact_info":
            values[pid] = s(d.get("contact_info"))
        elif pid == "discogs_url":
            values[pid] = s(d.get("uri") or f"https://www.discogs.com/{kind}/{num}")
        elif pid == "tracklist_json":
            tl = [{"position": t.get("position"),
                   "title": t.get("title"),
                   "duration": t.get("duration")}
                  for t in d.get("tracklist") or []]
            values[pid] = s(json.dumps(tl, ensure_ascii=False)) if tl else []
        else:
            values[pid] = []
    return values


# --- flask routes -----------------------------------------------------------

MANIFEST = {
    "versions": ["0.2"],
    "name": SERVICE_NAME,
    "identifierSpace": "https://www.discogs.com/",
    "schemaSpace": "https://www.discogs.com/",
    "defaultTypes": [
        {"id": "release", "name": "Release"},
        {"id": "master", "name": "Master"},
        {"id": "label", "name": "Label"},
        {"id": "catno", "name": "Catalog # (search by catalog number)"},
    ],
    "view": {"url": "https://www.discogs.com/{{id}}"},
    "preview": {
        "url": f"http://localhost:{PORT}/reconcile/preview?id={{{{id}}}}",
        "width": 430,
        "height": 130,
    },
    "suggest": {
        "entity": {
            "service_url": f"http://localhost:{PORT}",
            "service_path": "/reconcile/suggest/entity",
            "flyout_service_path": "/reconcile/flyout/entity",
        },
        "property": {
            "service_url": f"http://localhost:{PORT}",
            "service_path": "/reconcile/suggest/property",
        },
    },
    "extend": {
        "propose_properties": {
            "service_url": f"http://localhost:{PORT}",
            "service_path": "/reconcile/propose_properties",
        },
        "property_settings": [],
    },
}


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def jsonp_or_json(payload):
    callback = request.values.get("callback")
    if callback:
        body = f"{callback}({json.dumps(payload)});"
        return app.response_class(body, mimetype="application/javascript")
    return jsonify(payload)


@app.route("/reconcile", methods=["GET", "POST", "OPTIONS"])
def reconcile():
    if request.method == "OPTIONS":
        return ("", 204)
    queries = request.values.get("queries")
    extend = request.values.get("extend")

    if queries:
        qs = json.loads(queries)
        return jsonp_or_json({key: reconcile_one(q) for key, q in qs.items()})

    if extend:
        payload = json.loads(extend)
        prop_ids = [p["id"] for p in payload.get("properties", [])]
        rows = {eid: extend_entity(eid, prop_ids) for eid in payload.get("ids", [])}
        known = {p["id"]: p for p in EXTEND_PROPS + LABEL_EXTEND_PROPS}
        return jsonp_or_json({
            "meta": [known[pid] for pid in prop_ids if pid in known],
            "rows": rows,
        })

    return jsonp_or_json(MANIFEST)


@app.route("/reconcile/suggest/property")
def suggest_property():
    prefix = (request.args.get("prefix") or "").lower()
    matches = [p for p in FILTER_PROP_META
               if prefix in p["id"] or prefix in p["name"].lower()]
    return jsonp_or_json({
        "code": "/api/status/ok",
        "status": "200 OK",
        "prefix": prefix,
        "result": matches or FILTER_PROP_META,
    })


@app.route("/reconcile/propose_properties")
def propose_properties():
    qtype = request.args.get("type", "release")
    props = LABEL_EXTEND_PROPS if qtype == "label" else EXTEND_PROPS
    return jsonp_or_json({"type": qtype, "properties": props})


SUGGESTABLE_TYPES = {"release", "master", "label"}


@app.route("/reconcile/suggest/entity")
def suggest_entity():
    """Autocomplete for manual matching ("search for match" in OpenRefine):
    given a typed prefix, return live Discogs candidates."""
    prefix = (request.args.get("prefix") or "").strip()
    qtype = request.args.get("type") or "release"
    if qtype == "catno":          # catno is a search mode; entities are releases
        qtype = "release"
    if qtype not in SUGGESTABLE_TYPES:
        qtype = "release"
    if not prefix:
        return jsonp_or_json({"result": []})

    data = discogs_get("/database/search",
                       {"q": prefix, "type": qtype, "per_page": 10})
    result = []
    for cand in (data or {}).get("results", []):
        cid = cand.get("id")
        if cid is None:
            continue
        name, desc = candidate_name_desc(cand, qtype == "label")
        item = {"id": f"{qtype}/{cid}", "name": name}
        if desc:
            item["description"] = desc
        result.append(item)
    return jsonp_or_json({"result": result})


def preview_html(entity_id: str) -> str:
    d = get_entity_cached(entity_id)
    if d is None:
        return "<html><body>Not found</body></html>"

    if entity_id.partition("/")[0] == "label":
        thumb = d.get("thumb") or ((d.get("images") or [{}])[0].get("uri150", ""))
        profile = (d.get("profile") or "")[:200]
        sublabels = ", ".join(sl.get("name", "") for sl in d.get("sublabels") or [])
        parent = (d.get("parent_label") or {}).get("name", "")
        meta = " · ".join(b for b in [f"parent: {parent}" if parent else "",
                                      f"{len(d.get('sublabels') or [])} sublabels"
                                      if sublabels else ""] if b)
        return (
            "<html><body style='font-family:sans-serif;font-size:13px;display:flex;gap:10px'>"
            f"<img src='{thumb}' width='100' height='100' style='object-fit:cover'/>"
            f"<div><b>{d.get('name','')}</b><br/>{meta}<br/>{profile}</div>"
            "</body></html>"
        )

    artists = ", ".join(a.get("name", "") for a in d.get("artists") or [])
    labels = ", ".join(
        f"{l.get('name','')} {l.get('catno','')}".strip()
        for l in d.get("labels") or [])
    thumb = d.get("thumb") or ((d.get("images") or [{}])[0].get("uri150", ""))
    n = len(d.get("tracklist") or [])
    return (
        "<html><body style='font-family:sans-serif;font-size:13px;display:flex;gap:10px'>"
        f"<img src='{thumb}' width='100' height='100' style='object-fit:cover'/>"
        f"<div><b>{d.get('title','')}</b><br/>{artists}<br/>"
        f"{labels}<br/>{d.get('country','')} {d.get('year','')} · {n} tracks</div>"
        "</body></html>"
    )


@app.route("/reconcile/preview")
def preview():
    return preview_html(request.args.get("id", ""))


@app.route("/reconcile/flyout/entity")
def flyout_entity():
    entity_id = request.args.get("id", "")
    return jsonp_or_json({"id": entity_id, "html": preview_html(entity_id)})


if __name__ == "__main__":
    if TOKEN:
        log.info("Authenticated via personal token (60 req/min)")
    elif KEY and SECRET:
        log.info("Authenticated via consumer key/secret (60 req/min)")
    else:
        log.warning("No credentials set — running unauthenticated at 25 req/min. "
                    "Set DISCOGS_TOKEN, or DISCOGS_KEY + DISCOGS_SECRET.")
    print(f"OpenRefine reconciliation endpoint: http://localhost:{PORT}/reconcile")
    app.run(host=HOST, port=PORT, threaded=True)
