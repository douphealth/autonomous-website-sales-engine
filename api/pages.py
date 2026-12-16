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


def claim_confirm(business: str, kind: str, terms: tuple[str, str] | None = None,
                  includes: str = "") -> HTMLResponse:
    """What the owner sees on opening a claim link. Nothing happens until they press the button (a GET never starts
    a checkout: email security scanners open every link). ``kind`` is stripe | payment_link | booking."""
    lines = [f"This is the website we made for {business}."]
    if kind in ("stripe", "payment_link") and terms is not None:
        label, price = terms
        lines += [f"{label}: {price}." + (f" Includes {includes}." if includes else ""),
                  "You will confirm and pay on Stripe's secure checkout page. Nothing is charged until you do."]
        button = "Continue to secure checkout"
    elif kind == "payment_link":
        lines.append("You will see the price on Stripe's secure checkout page, and nothing is charged until you "
                     "confirm there.")
        button = "Continue to secure checkout"
    else:
        lines.append("Book a short call and we will set it up with you.")
        button = "Book a call"
    # An empty action posts back to this same URL (works behind any path prefix).
    return page("Claim your website", lines, form_action="", button=button)


def checkout_success() -> HTMLResponse:
    return page("Thank you", ["Your payment went through. We will email you the next steps shortly.",
                              "If you have a question in the meantime, reply to the message you received from us."])


def claim_closed() -> HTMLResponse:
    return page("Already claimed", ["This website has already been claimed. Thank you!"])


def remove_confirm() -> HTMLResponse:
    return page("Remove this preview", [
        "This sample website was made without the business's involvement.",
        "Click the button to take it down and stop all further messages to this business from us."],
        form_action="", button="Remove the preview")


def remove_done() -> HTMLResponse:
    return page("Preview removed", ["The preview is taken down and we will not contact this business again. "
                                    "Sorry for the bother."])


def remove_customer() -> HTMLResponse:
    return page("Remove this preview", ["This website belongs to a customer. Reply to any message from us and we "
                                        "will take it down for you."])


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


__all__ = ["PAGE_CSP", "PAGE_HEADERS", "checkout_success", "claim_closed", "claim_confirm", "claim_unavailable",
           "not_found", "page", "ui_fallback", "unsubscribe_confirm", "unsubscribe_done", "unsubscribe_invalid"]
