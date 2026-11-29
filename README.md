# Autonomous Website Sales Engine

Independent Python project, no Lovable. Phase 2 expands Overture discovery from Columbus to six approximate Ohio metro markets. It separates candidate discovery, provisional website triage and human-confirmed first-party evidence. Missing website data, DNS or search results never prove website absence.

## Run

Python 3.11+; `python -m pip install -r requirements.txt`; `python -m unittest -v`.
- `python lead_engine.py`: original Columbus pilot.
- `python market_pipeline.py --target 100 --limit 250`: six Ohio markets, global deduplication, aggregate metrics.
- `python market_pipeline.py --output output/candidates.csv`: local private export, never in GitHub Actions.
- `python website_review.py --input output/candidates.csv`: zero-cost email-domain hints, no external requests.
- `python website_review.py --input output/candidates.csv --search-budget 100 --show`: optional transient Brave Web Search triage. Set BRAVE_API_KEY securely in your local environment; explicitly authorize costs and accept provider terms first. No API key, raw lead export or search response belongs in Git or public CI.

The default source existence confidence is 0.75. Bounding boxes are approximate metro areas, not municipal boundaries. Counts may include overlapping source rows; lead IDs and contact identities are globally deduplicated. A source confidence score does not measure purchase probability. Search request budgets include failures, and the run stops on provider errors. Search results are not retained and must not be redirected to a persistent log; Brave storage rights require separate authorization. Directory and social results are not treated as first-party sites. Review actual business identity, operation and official-site ownership independently; never claim that search silence proves no site. No automatic outreach or impersonation.

## Sources and terms

Overture release 2026-11-18.0, schema v2.0.0; [Places documentation](https://docs.overturemaps.org/guides/places/), [attribution/licensing](https://docs.overturemaps.org/attribution/). Source-level metadata retained in local exports. Check licenses before redistribution. [Brave Search API](https://brave.com/search/api/) and [terms](https://api-dashboard.search.brave.com/terms-of-service). The optional search provider is not enabled in CI. Review applicable laws and provider terms before marketing use. Synthetic unit tests do not establish live provider availability or verified lead count. CI runs real discovery and prints aggregates only; insufficient results are reported, never fabricated.

## Free independent OSM cross-check

Phase 3 tests a single dated Ohio OpenStreetMap snapshot from [Geofabrik](https://download.geofabrik.de/north-america/us/ohio.html), November 18, 2026. Install `osmium==4.3.2` and use `python osm_crosscheck.py --osm /path/to/ohio.osm.pbf`. Overture Places has no OSM-derived records, but OSM coverage is incomplete. Matching uses exact normalized name plus phone or city and trade. A listed URL is a website hint, not a verified first-party website; missing tags or records never establish absence. GitHub Actions publishes only aggregate counts and deletes the downloaded snapshot. No paid API or key. OSM data © OpenStreetMap contributors, [ODbL 1.0](https://www.openstreetmap.org/copyright); assess share-alike requirements before distributing any joined database. The test snapshot is pinned for reproducibility; refresh deliberately before production use.

### Public Overpass pilot fallback

The GitHub runner could not reach Geofabrik (curl exit 7); the local PBF reader remains available. For a small test only, `python overpass_pilot.py` makes one bounded query for named trade objects in the six metro boxes via [private.coffee Overpass](https://wiki.openstreetmap.org/wiki/Overpass_API). It records the source timestamp, limits response bytes and stops on server failure, without repeated retries. Public instances must not become the backend for high-volume production; use local extracts or a dedicated instance for that. A missing result or sparse tag is not website verification.

## Autonomous evidence stage (zero-key pilot)

Run `python autonomous_pipeline.py --domain-budget 100` to discover leads and automatically test public DNS records for their existing corporate email domains. Cloudflare's [public DNS-over-HTTPS resolver](https://developers.cloudflare.com/1.1.1.1/encryption/dns-over-https/make-api-requests/dns-json/) needs no API key. Queries are deduplicated, bounded to four per unique domain and use a limited worker pool. This is only a domain hint: DNS cannot identify an official website or establish its absence. The pilot prints aggregate metrics only. For open-web identity verification, retain the optional search adapter; enable it only after confirming provider terms and a hard cost limit. The public repository must not publish raw lead records. No manual lead-by-lead search is part of the automated pipeline. Independent website discovery and a private durable output sink remain required before production.

## Evidence quality and independent archive pilot

Discovery withholds candidates when a second record with the same ID or otherwise eligible normalized name and contact lists a website. This is conservative contradiction detection, not independent verification. `python evidence_fusion.py` combines DNS with up to 12 exact-domain [Common Crawl CDXJ](https://index.commoncrawl.org/) lookups, sequentially with at least five seconds between requests; stop on provider failure. This intentionally limited pilot does not discover unknown domains. For bulk work use the downloadable URL Index instead of public endpoint loops. Historical captures do not establish current identity, ownership or absence. Provider failures and missing data remain unresolved. A scalable authorized name-to-URL source, private persistent evidence history, outcome labels and guarded policy promotion are still required for production learning. No automatic outreach or paid API.

## Local evidence index

`python evidence_index.py` builds a SQLite in-memory index of known first-party website **hints** from the same Overture scan, then looks up candidates by source ID, normalized name/city and contact identity. Alternate names, contact collisions and conflicting domains are handled separately. No additional paid requests. Local-only persistence: `python evidence_index.py --db data/evidence.sqlite3`; the file is private (0600), ignored by Git, never persisted in public CI. The Overture snapshot refresh is transactional, and aggregate run history is retained in the database. An optional independently licensed source may be ingested using `--import-csv PATH --source SOURCE_ID --snapshot SNAPSHOT_ID --db data/evidence.sqlite3`. Required fields: source_key,name,city,trade,website,phone,email,provenance. Imports replace only their own source transactionally. Supply valid provenance and confirm permission to store the data; no independent source is bundled. Historical source records are hints, not current proof. Source match coverage is observable but not a calibrated accuracy or learning model. Independent name-to-URL data and outcome labels remain necessary for trustworthy autonomous verification and continuous policy improvement. No public artifacts or automated outreach.
