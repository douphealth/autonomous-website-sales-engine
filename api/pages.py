"""Small server-rendered pages for public routes (claim, unsubscribe, not found, UI fallback).

Every dynamic value is HTML-escaped. The pages load nothing external, run no script and cannot be framed.
"""
from __future__ import annotations

from html import escape

from fastapi.responses import HTMLResponse

PAGE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'")
PAGE_HEADERS = {"Content-Security-Policy": PAGE_CSP, "Referrer-Policy": "no-referrer",
                "X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store", "X-Frame-Options": "DENY"}

_STYLE = ("body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;margin:0;background:#f6f7f9;"
          "color:#1d2430}main{max-width:34rem;margin:12vh auto;padding:2rem;background:#fff;border-radius:12px;"
          "box-shadow:0 1px 3px rgba(0,0,0,.12)}h1{font-size:1.4rem;margin:0 0 .75rem}p{line-height:1.5}"
          "button{font:inherit;padding:.6rem 1.2rem;border:0;border-radius:8px;background:#1d4ed8;color:#fff;"
          "cursor:pointer}button:focus{outline:3px solid #93c5fd}a{color:#1d4ed8}")


def page(title: str, paragraphs: list[str], *, status: int = 200, form_action: str | None = None,
         button: str | None = None) -> HTMLResponse:
    """A minimal page; ``paragraphs`` are plain text (escaped here)."""
    body = "".join(f"<p>{escape(p)}</p>" for p in paragraphs)
    if form_action is not None and button is not None:
        body += (f'<form method="post" action="{escape(form_action, quote=True)}">'
                 f'<button type="submit">{escape(button)}</button></form>')
    html = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\">"
            f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
            f"<body><main><h1>{escape(title)}</h1>{body}</main></body></html>")
    return HTMLResponse(html, status_code=status, headers=PAGE_HEADERS)


def not_found() -> HTMLResponse:
    return page("Page not found", ["This page does not exist or is no longer available."], status=404)


def claim_unavailable(contact: str | None) -> HTMLResponse:
    lines = ["Thanks for your interest in this website preview.",
             "Online checkout is not available right now. Reply to the message you received and we will set it "
             "up with you."]
    if contact:
        lines.append(f"You can also write to {contact}.")
    return page("Claim this website", lines)


def claim_closed() -> HTMLResponse:
    return page("Already claimed", ["This website has already been claimed. Thank you!"])


def unsubscribe_confirm() -> HTMLResponse:
    # An empty action posts back to this same URL (works behind any path prefix).
    return page("Unsubscribe", ["Click the button to stop all further messages from us."],
                form_action="", button="Unsubscribe")


def unsubscribe_done() -> HTMLResponse:
    return page("You are unsubscribed", ["You will not receive any more messages from us. Sorry for the bother."])


def unsubscribe_invalid() -> HTMLResponse:
    return page("Unsubscribe", ["This unsubscribe link is not valid. To stop messages, reply \"unsubscribe\" to the "
                                "message you received and we will remove you right away."])


def ui_fallback() -> HTMLResponse:
    return page("Campaign app", ["The web UI is not installed here (api/static/index.html is missing).",
                                 "The API is running: see GET /api/health and GET /api/config."])


__all__ = ["PAGE_CSP", "PAGE_HEADERS", "claim_closed", "claim_unavailable", "not_found", "page", "ui_fallback",
           "unsubscribe_confirm", "unsubscribe_done", "unsubscribe_invalid"]
