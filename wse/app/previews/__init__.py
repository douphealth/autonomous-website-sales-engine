"""Profession-specific preview websites (Phase 4).

Public entry points:

* :func:`build_preview` (async, database): render, QA, store a new PreviewSite version and move the
  lead to PREVIEW_BUILT (a suppressed lead raises :class:`SuppressedLeadError`).
* :func:`render_preview` (pure): the files of a preview, for the API's ``/preview/{slug}``.
* :func:`generate_copy` (async): validated LLM copy when a key is set, deterministic copy otherwise.
* :func:`run_qa`, :func:`claim_url_for`, :func:`facts_from_lead`, :func:`screenshot`.

Templates live in ``templates/`` (Jinja2, one per :class:`~wse.app.professions.Family`), styled with
Tailwind utilities compiled at build time by ``tailwind/`` into ``static/preview.css``, which is
inlined into every page.
"""
from __future__ import annotations

from .build import SuppressedLeadError, build_preview
from .claims import scan_text, validate_copy
from .content import FaqItem, Palette, ServiceItem, SiteCopy, deterministic_copy, palette_for, service_catalog
from .copywriter import Copywriter, CopywriterError, choose_provider, generate_copy
from .facts import PreviewFacts, facts_from_lead
from .qa import run_qa
from .render import claim_url_for, jsonld, preview_url, render_preview
from .screenshots import screenshot

__all__ = [
    "Copywriter", "CopywriterError", "FaqItem", "Palette", "PreviewFacts", "ServiceItem", "SiteCopy",
    "SuppressedLeadError", "build_preview", "choose_provider", "claim_url_for", "deterministic_copy", "facts_from_lead",
    "generate_copy", "jsonld", "palette_for", "preview_url", "render_preview", "run_qa", "scan_text",
    "screenshot", "service_catalog", "validate_copy",
]
