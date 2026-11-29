# Autonomous Website Sales Engine

Independent Python project, no Lovable. Phase 1: Columbus, Ohio-area plumbers and electricians with no website listed in Overture. A missing website is NOT proof that a business lacks a website. Verify identity, operations and official sites independently before outreach or site generation.

## Run

Python 3.11+; `python -m pip install -r requirements.txt`; `python -m unittest -v`; `python lead_engine.py` prints counts. Local-only export: `python lead_engine.py --output output/candidates.csv`. No raw records or credentials in GitHub Actions or Git. The bounding box is an approximate metro pilot, not a municipal boundary. Default minimum confidence 0.75, target 100; flags allow different US regions/bounding boxes. Category matching is a heuristic; source confidence measures existence, not conversion probability.

## Provenance and privacy

Overture release 2026-11-18.0, schema v2.0.0; [Places documentation](https://docs.overturemaps.org/guides/places/), [attribution/licensing](https://docs.overturemaps.org/attribution/). Source metadata retained in local exports. Review applicable source licenses before redistribution. No automatic outreach, public lead lists or business impersonation. CI reports only aggregated counts. A synthetic test pass does not validate live extraction. Insufficient candidates are reported rather than fabricated. No claims of verified website absence until independent review.
