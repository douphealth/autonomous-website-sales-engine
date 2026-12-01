"""Static, dependency-free, accessible site renderer (no external requests)."""
from __future__ import annotations

import json
from html import escape

from .content import DEFAULT_PALETTE, PALETTE, SCHEMA_TYPE, TRADE_LABEL, SiteFacts

ICONS = {
    "phone": '<path d="M6.6 10.8a15.1 15.1 0 0 0 6.6 6.6l2.2-2.2a1 1 0 0 1 1-.25 11.4 11.4 0 0 0 3.6.57 1 1 0 0 1 1 1V20a1 1 0 0 1-1 1A17 17 0 0 1 3 4a1 1 0 0 1 1-1h3.5a1 1 0 0 1 1 1c0 1.25.2 2.45.57 3.57a1 1 0 0 1-.25 1z"/>',
    "check": '<path d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/>',
    "pin": '<path d="M12 2a7 7 0 0 0-7 7c0 5.25 7 13 7 13s7-7.75 7-13a7 7 0 0 0-7-7zm0 9.5A2.5 2.5 0 1 1 12 6.5a2.5 2.5 0 0 1 0 5z"/>',
    "mail": '<path d="M20 4H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2zm0 4-8 5-8-5V6l8 5 8-5z"/>',
    "tool": '<path d="M22.7 19 13.6 9.9a6 6 0 0 0-7.9-7.9l3.9 3.9-2.8 2.8-3.9-3.9a6 6 0 0 0 7.9 7.9l9.1 9.1a1 1 0 0 0 1.4 0l1.4-1.4a1 1 0 0 0 0-1.4z"/>',
}
STEPS = [("Call or send a request", "Use the phone number or the form on this page."),
         ("Describe the job", "Share what you need and where you are located."),
         ("Arrange a time", "Agree on next steps directly with the business.")]


def svg(name: str, size: int = 24, label: str = "") -> str:
    aria = f'role="img" aria-label="{escape(label)}"' if label else 'aria-hidden="true" focusable="false"'
    return f'<svg class="i" width="{size}" height="{size}" viewBox="0 0 24 24" {aria}>{ICONS[name]}</svg>'


def css(f: SiteFacts) -> str:
    primary, dark, accent, accent_text = PALETTE.get(f.trade, DEFAULT_PALETTE)
    return f"""
:root{{--p:{primary};--pd:{dark};--a:{accent};--at:{accent_text};--ink:#1a1a1a;--muted:#4a4f57;--bg:#ffffff;--soft:#f3f5f8;--line:#d9dee5;--r:14px}}
*{{box-sizing:border-box}}html{{-webkit-text-size-adjust:100%}}
body{{margin:0;font:400 1.0625rem/1.6 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg)}}
a{{color:var(--p)}}a:hover{{color:var(--pd)}}
:focus-visible{{outline:3px solid var(--a);outline-offset:2px;border-radius:4px}}
.skip{{position:absolute;left:-999px;top:0;background:var(--ink);color:#fff;padding:.6rem 1rem;z-index:99}}.skip:focus{{left:0}}
.wrap{{max-width:72rem;margin:0 auto;padding:0 1.25rem}}
.i{{fill:currentColor;vertical-align:-.2em;flex:none}}
.banner{{background:#fff7d6;color:#3d3300;font-size:.9rem;padding:.55rem 0;border-bottom:1px solid #eadb9c}}
header.top{{background:var(--bg);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:20}}
.bar{{display:flex;align-items:center;justify-content:space-between;gap:1rem;min-height:4.25rem}}
.brand{{font-weight:800;font-size:1.15rem;color:var(--ink);text-decoration:none;line-height:1.2}}
.brand small{{display:block;font-weight:600;font-size:.8rem;color:var(--muted)}}
nav ul{{list-style:none;display:flex;gap:1.25rem;margin:0;padding:0}}nav a{{color:var(--ink);text-decoration:none;font-weight:600}}
nav a:hover{{color:var(--p)}}
.btn{{display:inline-flex;align-items:center;gap:.5rem;min-height:3rem;padding:.75rem 1.25rem;border-radius:999px;font-weight:700;text-decoration:none;border:2px solid transparent;cursor:pointer;font-size:1rem;white-space:nowrap}}
.brand{{min-width:0;overflow-wrap:anywhere}}
.btn-a{{background:var(--a);color:var(--at)}}.btn-a:hover{{filter:brightness(.95);color:var(--at)}}
.btn-o{{border-color:#fff;color:#fff}}.btn-o:hover{{background:#fff;color:var(--pd)}}
.btn-p{{background:var(--p);color:#fff}}.btn-p:hover{{background:var(--pd);color:#fff}}
.hero{{background:linear-gradient(135deg,var(--pd),var(--p));color:#fff;padding:clamp(3rem,8vw,6rem) 0}}
.hero h1{{font-size:clamp(2rem,5vw,3.25rem);line-height:1.1;margin:.25rem 0 1rem;letter-spacing:-.01em}}
.eyebrow{{text-transform:uppercase;letter-spacing:.08em;font-weight:700;font-size:.85rem;opacity:.9;margin:0}}
.lead{{font-size:clamp(1.1rem,2.2vw,1.3rem);max-width:40rem;margin:0 0 1.75rem}}
.ctas{{display:flex;flex-wrap:wrap;gap:.75rem}}
.facts{{display:flex;flex-wrap:wrap;gap:1.5rem;margin:2rem 0 0;padding:0;list-style:none;font-weight:600}}
.facts li{{display:flex;gap:.5rem;align-items:center}}
section{{padding:clamp(2.5rem,6vw,4.5rem) 0}}section.alt{{background:var(--soft)}}
h2{{font-size:clamp(1.6rem,3.2vw,2.2rem);line-height:1.2;margin:0 0 .5rem}}
.sub{{color:var(--muted);margin:0 0 2rem;max-width:44rem}}
.grid{{display:grid;gap:1.25rem;grid-template-columns:repeat(auto-fit,minmax(15rem,1fr))}}
.card{{background:var(--bg);border:1px solid var(--line);border-radius:var(--r);padding:1.5rem;display:flex;flex-direction:column;gap:.5rem}}
.card h3{{margin:0;font-size:1.2rem}}.card p{{margin:0;color:var(--muted)}}
.card a.more{{margin-top:auto;font-weight:700;text-decoration:none}}
.ico{{width:3rem;height:3rem;border-radius:12px;background:var(--soft);color:var(--p);display:grid;place-items:center}}
ol.steps{{list-style:none;counter-reset:s;padding:0;margin:0;display:grid;gap:1.25rem;grid-template-columns:repeat(auto-fit,minmax(14rem,1fr))}}
ol.steps li{{counter-increment:s;background:var(--bg);border-radius:var(--r);padding:1.5rem;border:1px solid var(--line)}}
ol.steps li::before{{content:counter(s);display:grid;place-items:center;width:2.25rem;height:2.25rem;border-radius:50%;background:var(--p);color:#fff;font-weight:800;margin-bottom:.75rem}}
ul.ticks{{list-style:none;padding:0;margin:1rem 0}}ul.ticks li{{display:flex;gap:.6rem;align-items:flex-start;margin:.5rem 0}}ul.ticks .i{{color:var(--p);margin-top:.2rem}}
.split{{display:grid;gap:2rem;grid-template-columns:repeat(auto-fit,minmax(18rem,1fr));align-items:start}}
form{{display:grid;gap:1rem;background:var(--bg);border:1px solid var(--line);border-radius:var(--r);padding:1.5rem}}
label{{font-weight:600;display:grid;gap:.35rem}}
input,textarea{{font:inherit;padding:.75rem .85rem;border:1.5px solid #8a929c;border-radius:10px;width:100%;background:#fff;color:var(--ink)}}
textarea{{min-height:8rem;resize:vertical}}
.note{{font-size:.9rem;color:var(--muted);margin:0}}
.nap{{font-style:normal;display:grid;gap:.6rem}}.nap a,.nap span{{display:flex;gap:.6rem;align-items:center}}
.crumbs{{font-size:.9rem;margin:0 0 1rem}}.crumbs a{{color:#fff}}
footer{{background:#14171b;color:#e7eaee;padding:2.5rem 0 6rem}}footer a{{color:#fff}}
footer .cols{{display:grid;gap:1.5rem;grid-template-columns:repeat(auto-fit,minmax(14rem,1fr))}}
footer h2{{font-size:1.05rem}}footer ul{{list-style:none;padding:0;margin:0;display:grid;gap:.4rem}}
.fine{{font-size:.85rem;color:#c2c8d0;margin-top:2rem}}
.callbar{{position:fixed;left:0;right:0;bottom:0;padding:.6rem;background:var(--bg);border-top:1px solid var(--line);display:flex;gap:.6rem;z-index:30}}
.callbar .btn{{flex:1;justify-content:center}}
@media (min-width:52rem){{.callbar{{display:none}}footer{{padding-bottom:2.5rem}}}}
@media (max-width:40rem){{nav{{display:none}}header.top .btn{{padding:.6rem .9rem;font-size:.95rem}}}}
@media (max-width:23rem){{header.top .btn{{display:none}}}}
@media (prefers-reduced-motion:reduce){{*{{scroll-behavior:auto!important;transition:none!important}}}}
""".strip()


def jsonld(f: SiteFacts, url: str) -> str:
    address = {"@type": "PostalAddress", "addressLocality": f.city, "addressRegion": f.region, "addressCountry": "US"}
    if f.postcode:
        address["postalCode"] = f.postcode
    if f.street:
        address["streetAddress"] = f.street
    data = {"@context": "https://schema.org", "@type": SCHEMA_TYPE.get(f.trade, "HomeAndConstructionBusiness"),
            "name": f.name, "telephone": "+1" + f.phone_digits, "address": address,
            "areaServed": {"@type": "City", "name": f"{f.city}, {f.region}"}, "url": url,
            "makesOffer": [{"@type": "Offer", "itemOffered": {"@type": "Service", "name": s["name"]}} for s in f.services]}
    if f.lat is not None and f.lon is not None:
        data["geo"] = {"@type": "GeoCoordinates", "latitude": round(f.lat, 5), "longitude": round(f.lon, 5)}
    if f.email:
        data["email"] = f.email
    return json.dumps(data, separators=(",", ":"))


def page(f: SiteFacts, *, title: str, description: str, body: str, root: str, path: str, demo: bool,
         base_url: str, extra_ld: list[dict] | None = None) -> str:
    trade = TRADE_LABEL.get(f.trade, "Home Services")
    canonical = base_url.rstrip("/") + "/" + path
    robots = '<meta name="robots" content="noindex,nofollow">' if demo else ""
    banner = (f'<div class="banner" role="note"><div class="wrap"><strong>Preview website</strong> prepared for '
              f'{escape(f.name)} from public listing information. Details must be confirmed by the owner before '
              f'publishing.</div></div>') if demo else ""
    lds = [jsonld(f, base_url)] + [json.dumps(x, separators=(",", ":")) for x in (extra_ld or [])]
    ld_tags = "".join(f'<script type="application/ld+json">{x.replace("</", "<" + chr(92) + "/")}</script>' for x in lds)
    tel = "tel:+1" + f.phone_digits
    nav = (f'<nav aria-label="Main"><ul><li><a href="{root}#services">Services</a></li>'
           f'<li><a href="{root}contact/">Contact</a></li></ul></nav>')
    form_js = ("<script>document.querySelectorAll('form[data-preview]').forEach(function(f){f.addEventListener('submit',"
               "function(e){e.preventDefault();var m=f.querySelector('.status');m.textContent='Preview only: this form is "
               "not connected yet.';m.focus();});});</script>") if demo else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title>
<meta name="description" content="{escape(description)}">
{robots}
<link rel="canonical" href="{escape(canonical)}">
<meta property="og:title" content="{escape(title)}">
<meta property="og:description" content="{escape(description)}">
<meta property="og:type" content="website">
<meta name="theme-color" content="{PALETTE.get(f.trade, DEFAULT_PALETTE)[0]}">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%23{PALETTE.get(f.trade, DEFAULT_PALETTE)[0][1:]}'/%3E%3C/svg%3E">
<style>{css(f)}</style>
{ld_tags}
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
{banner}
<header class="top"><div class="wrap bar">
<a class="brand" href="{root}">{escape(f.name)}<small>{escape(trade)} · {escape(f.city)}, {escape(f.region)}</small></a>
{nav}
<a class="btn btn-p" href="{tel}">{svg('phone', 20)}<span>{escape(f.phone)}</span></a>
</div></header>
<main id="main">
{body}
</main>
<footer><div class="wrap">
<div class="cols">
<div><h2>{escape(f.name)}</h2><address class="nap">
<a href="{tel}">{svg('phone', 18)}{escape(f.phone)}</a>
{f'<a href="mailto:{escape(f.email)}">{svg("mail", 18)}{escape(f.email)}</a>' if f.email else ''}
<span>{svg('pin', 18)}{escape(", ".join(x for x in (f.street, f.city, f.region + (" " + f.postcode if f.postcode else "")) if x))}</span>
</address></div>
<div><h2>Services</h2><ul>{''.join(f'<li><a href="{root}services/{s["slug"]}/">{escape(s["name"])}</a></li>' for s in f.services)}</ul></div>
<div><h2>Information</h2><ul><li><a href="{root}contact/">Contact</a></li><li><a href="{root}privacy/">Privacy</a></li></ul></div>
</div>
<p class="fine">Business details shown come from {escape(f.facts_source)}.</p>
</div></footer>
<div class="callbar"><a class="btn btn-p" href="{tel}">{svg('phone', 20)}Call now</a><a class="btn btn-a" href="{root}contact/">Request a quote</a></div>
{form_js}
</body>
</html>
"""


def quote_form(f: SiteFacts, demo: bool, endpoint: str = "") -> str:
    action = "#" if demo or not endpoint else escape(endpoint)
    attrs = ' data-preview="1"' if demo else ""
    return f"""<form action="{action}" method="post"{attrs} aria-describedby="form-note">
<label>Your name<input name="name" autocomplete="name" required></label>
<label>Phone<input name="phone" type="tel" autocomplete="tel" required></label>
<label>Email (optional)<input name="email" type="email" autocomplete="email"></label>
<label>How can we help?<textarea name="message" required></textarea></label>
<button class="btn btn-p" type="submit">Send request</button>
<p class="note" id="form-note">Prefer to talk? Call <a href="tel:+1{f.phone_digits}">{escape(f.phone)}</a>. See the <a href="privacy/">privacy notice</a>.</p>
<p class="note status" tabindex="-1" aria-live="polite"></p>
</form>"""


def render_site(f: SiteFacts, *, demo: bool, base_url: str, form_endpoint: str = "") -> dict[str, str]:
    """Return {relative_path: content} for the whole site."""
    trade = TRADE_LABEL.get(f.trade, "Home Services")
    files: dict[str, str] = {}
    tel = "tel:+1" + f.phone_digits
    service_names = ", ".join(s["name"].lower() for s in f.services[:3])
    cards = "".join(f"""<article class="card"><div class="ico">{svg('tool', 26)}</div><h3>{escape(s['name'])}</h3>
<p>{escape(s['summary'])}</p><a class="more" href="services/{s['slug']}/">{escape(s['name'])} details<span aria-hidden="true"> →</span></a></article>"""
                    for s in f.services)
    steps = "".join(f"<li><h3>{escape(a)}</h3><p>{escape(b)}</p></li>" for a, b in STEPS)
    home = f"""<section class="hero"><div class="wrap">
<p class="eyebrow">{escape(trade)} in {escape(f.city)}, {escape(f.region)}</p>
<h1>{escape(f.name)}</h1>
<p class="lead">{escape(trade)} services in and around {escape(f.city)}, including {escape(service_names)}.</p>
<div class="ctas"><a class="btn btn-a" href="{tel}">{svg('phone', 20)}Call {escape(f.phone)}</a>
<a class="btn btn-o" href="contact/">Request a quote</a></div>
<ul class="facts"><li>{svg('pin', 20)}{escape(f.city)}, {escape(f.region)}</li><li>{svg('phone', 20)}{escape(f.phone)}</li></ul>
</div></section>
<section id="services"><div class="wrap"><h2>Services</h2>
<p class="sub">{'Draft service list for the owner to confirm.' if demo else 'What we can help with.'}</p>
<div class="grid">{cards}</div></div></section>
<section class="alt"><div class="wrap"><h2>How to get started</h2><p class="sub">Three simple steps.</p><ol class="steps">{steps}</ol></div></section>
<section id="contact"><div class="wrap split"><div><h2>Contact {escape(f.name)}</h2>
<p class="sub">Call during business hours or send a request.</p>
<address class="nap"><a href="{tel}">{svg('phone', 20)}{escape(f.phone)}</a>
{f'<a href="mailto:{escape(f.email)}">{svg("mail", 20)}{escape(f.email)}</a>' if f.email else ''}
<span>{svg('pin', 20)}Serving {escape(f.city)}, {escape(f.region)}{(' ' + escape(f.postcode)) if f.postcode else ''}</span></address></div>
{quote_form(f, demo, form_endpoint)}</div></section>"""
    files["index.html"] = page(f, title=f"{trade} in {f.city}, {f.region} | {f.name}"[:65],
                               description=f"{f.name}: {trade.lower()} in {f.city}, {f.region}. Call {f.phone} or request a quote online."[:160],
                               body=home, root="", path="", demo=demo, base_url=base_url)
    for s in f.services:
        others = "".join(f'<li><a href="../{o["slug"]}/">{escape(o["name"])}</a></li>' for o in f.services if o is not s)
        details = "".join(f"<li>{svg('check', 20)}<span>{escape(d)}</span></li>" for d in s["details"])
        body = f"""<section class="hero"><div class="wrap">
<p class="crumbs"><a href="../../">Home</a> / <span>{escape(s['name'])}</span></p>
<h1>{escape(s['name'])} in {escape(f.city)}, {escape(f.region)}</h1>
<p class="lead">{escape(s['summary'])}</p>
<div class="ctas"><a class="btn btn-a" href="{tel}">{svg('phone', 20)}Call {escape(f.phone)}</a><a class="btn btn-o" href="../../contact/">Request a quote</a></div>
</div></section>
<section><div class="wrap split"><div><h2>What this covers</h2><ul class="ticks">{details}</ul>
{'<p class="note">Draft description for the owner to confirm.</p>' if demo else ''}</div>
<div><h2>Other services</h2><ul class="ticks">{others}</ul></div></div></section>"""
        crumbs = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": base_url},
            {"@type": "ListItem", "position": 2, "name": s["name"], "item": base_url.rstrip("/") + f"/services/{s['slug']}/"}]}
        files[f"services/{s['slug']}/index.html"] = page(
            f, title=f"{s['name']} in {f.city}, {f.region} | {f.name}"[:65],
            description=f"{s['summary']} {f.name}, {f.city}, {f.region}. Call {f.phone}."[:160],
            body=body, root="../../", path=f"services/{s['slug']}/", demo=demo, base_url=base_url, extra_ld=[crumbs])
    contact = f"""<section class="hero"><div class="wrap"><p class="crumbs"><a href="../">Home</a> / <span>Contact</span></p>
<h1>Contact {escape(f.name)}</h1><p class="lead">Call <a class="btn btn-a" href="{tel}">{svg('phone', 20)}{escape(f.phone)}</a> or send a request below.</p></div></section>
<section><div class="wrap split"><address class="nap"><a href="{tel}">{svg('phone', 20)}{escape(f.phone)}</a>
{f'<a href="mailto:{escape(f.email)}">{svg("mail", 20)}{escape(f.email)}</a>' if f.email else ''}
<span>{svg('pin', 20)}{escape(f.city)}, {escape(f.region)}{(' ' + escape(f.postcode)) if f.postcode else ''}</span></address>
{quote_form(f, demo, form_endpoint).replace('href="privacy/"', 'href="../privacy/"')}</div></section>"""
    files["contact/index.html"] = page(f, title=f"Contact {f.name} | {f.city}, {f.region}"[:65],
                                       description=f"Contact {f.name} in {f.city}, {f.region}. Call {f.phone} or send a quote request."[:160],
                                       body=contact, root="../", path="contact/", demo=demo, base_url=base_url)
    privacy = f"""<section><div class="wrap"><h1>Privacy notice</h1>
<p>Information you send through the request form (name, phone, email and message) is used only to respond to your request to {escape(f.name)}.
It is not sold or shared for marketing. To ask for your information to be deleted, call {escape(f.phone)}.</p>
<p><a href="../">Back to home</a></p></div></section>"""
    files["privacy/index.html"] = page(f, title=f"Privacy | {f.name}"[:65], description=f"How {f.name} handles information sent through this website."[:160],
                                       body=privacy, root="../", path="privacy/", demo=demo, base_url=base_url)
    files["404.html"] = page(f, title=f"Page not found | {f.name}"[:65],
                             description=f"The page you requested was not found on the {f.name} website. Call {f.phone}."[:160],
                             body=f'<section><div class="wrap"><h1>Page not found</h1><p><a href="{escape(base_url)}">Go to the home page</a> or call <a href="{tel}">{escape(f.phone)}</a>.</p></div></section>',
                             root="", path="404.html", demo=demo, base_url=base_url)
    urls = [""] + [f"services/{s['slug']}/" for s in f.services] + ["contact/", "privacy/"]
    files["sitemap.xml"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                            + "".join(f"<url><loc>{escape(base_url.rstrip('/') + '/' + u)}</loc></url>" for u in urls) + "</urlset>\n")
    files["robots.txt"] = ("User-agent: *\nDisallow: /\n" if demo
                           else f"User-agent: *\nAllow: /\nSitemap: {base_url.rstrip('/')}/sitemap.xml\n")
    return files
