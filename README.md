# openrefine-recon-discogs

An [OpenRefine reconciliation service](https://reconciliation-api.github.io/specs/latest/)
for [Discogs](https://www.discogs.com) releases, masters, and labels, with supporting
columns bound as **structured search filters** — not just fuzzy hints.

Built for [Shira](https://shira.wikibase.cloud) (Jewish & Yiddish LP recordings,
Penn Libraries Judaica DH), generic for any music catalog.

## Quick start

```bash
pip install -r requirements.txt

# EITHER a personal token (discogs.com → Settings → Developers):
export DISCOGS_TOKEN="..."
# OR your app's consumer key/secret:
export DISCOGS_KEY="..." ; export DISCOGS_SECRET="..."

python recon_discogs.py
```

OpenRefine → Reconcile → Add standard service →
`http://localhost:8766/reconcile`

## Usage notes

- Two types: **release** (a specific pressing — usually right for cataloged
  physical LPs) and **master** (the abstract album).
- A **label** type reconciles a column of record-label / imprint names
  against Discogs labels (searched by name). Data extension then offers
  label fields: `profile`, `parent_label`, `sublabels`, `urls`,
  `contact_info`, `discogs_id`, `discogs_url`.
- A third type, **catno**, treats the reconciled cell itself as a catalog
  number (searched via Discogs's `catno` parameter, returning releases).
  Pick it when your primary column *is* the catalog number — for LPs this
  is often the cleanest near-unique key. Matching is spacing/case/punctuation
  insensitive (`R 25156` = `r-25156` = `R25156`); an exact match scores 100,
  a prefix match (reissue suffixes like `-2`) scores 90, and any bound
  `artist`/`year` refines ties.
  - **Bind your label column too.** A catalog number alone is *not* unique
    on Discogs — every label has its own `R-1`. `label` + `catno` together
    is the real key, so binding the label column dramatically improves
    precision and surfaces the right pressing above near-misses like `R-10`.
  - The scorer is token-aware: if a query carries extra words (e.g. typing
    `rachel recordings r-1` into the manual search box), the catno token is
    still matched. When a strict `catno` search returns nothing, the service
    automatically falls back to a Discogs full-text search over
    label + catno + title.
- Bind columns via **As property** (the box autocompletes): `artist`,
  `year`, `label`, `catno`, `country`, `format`, `barcode`. These become
  real Discogs search parameters, narrowing the candidate pool itself.
- An exact catalog-number match (whitespace-insensitive) adds +15 to the
  score; year agreement +5. Catno + artist is close to a unique key for LPs.
- If strict filters return nothing, a loose free-text retry runs
  automatically (and is logged).
- Data extension: `discogs_id`, `master_id`, `year`, `labels`, `catno`,
  `country`, `formats`, `genres`, `styles`, `discogs_url`, `tracklist_json`.
- Self-throttles to Discogs limits (60 req/min authenticated, 25 anonymous).

## Tests

`pip install pytest && pytest` — fully offline, the Discogs API is mocked.

## License

MIT
