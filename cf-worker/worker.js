// Preview host: serves preview.<your-domain>/<slug>/... from Workers KV.
//
// Published by scripts/deploy_preview_cf.py, which writes one KV entry per file under the key
// "<slug>/<path>" (for example "joes-plumbing-3f2a/index.html") and uploads this module with the
// namespace bound as PREVIEWS. Everything else is a 404. Every response is noindex and carries
// strict security headers; previews are self-contained pages (inline CSS, no scripts to run), so
// the Content-Security-Policy allows nothing but inline styles and data: images.
//
// Runtime APIs: module Worker `export default { fetch }` and KV `env.PREVIEWS.get(key)`
// (https://developers.cloudflare.com/kv/api/read-key-value-pairs/).
//
// robots.txt deliberately allows crawling. Previews are kept out of search results by noindex
// (X-Robots-Tag header and the robots meta tag), and a crawler only sees noindex on pages it may
// fetch: "For the noindex rule to be effective, the page or resource must not be blocked by a
// robots.txt file" (https://developers.google.com/search/docs/crawling-indexing/block-indexing).
// "Disallow: /" would let a preview URL linked from elsewhere be indexed as a bare URL.
const ROBOTS_TXT = 'User-agent: *\nAllow: /\n';

const SLUG = /^[a-z0-9](?:[a-z0-9-]{0,198}[a-z0-9])?$/;
const SEGMENT = /^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$/;
const TYPES = {
  html: 'text/html; charset=utf-8',
  txt: 'text/plain; charset=utf-8',
  xml: 'application/xml; charset=utf-8',
  json: 'application/json; charset=utf-8',
};

export const SECURITY_HEADERS = {
  'X-Robots-Tag': 'noindex, nofollow, noarchive',
  'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'DENY',
  'Cross-Origin-Opener-Policy': 'same-origin',
  'Strict-Transport-Security': 'max-age=31536000',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()',
  'Content-Security-Policy':
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
};

const NOT_FOUND_HTML =
  '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width, initial-scale=1">' +
  '<meta name="robots" content="noindex, nofollow"><title>Not found</title></head>' +
  '<body><main><h1>Not found</h1><p>There is no preview at this address.</p></main></body></html>';

function respond(body, status, contentType, extra = {}) {
  return new Response(body, {
    status,
    headers: { ...SECURITY_HEADERS, 'Content-Type': contentType, ...extra },
  });
}

function notFound(method) {
  return respond(method === 'HEAD' ? null : NOT_FOUND_HTML, 404, TYPES.html, { 'Cache-Control': 'no-store' });
}

// "/<slug>/<path>" -> { slug, key } ; "/<slug>" -> { redirect } ; anything else -> null.
export function route(pathname) {
  let path;
  try {
    path = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  const parts = path.split('/');
  // parts[0] is "" (leading slash)
  if (parts.length < 2 || parts[0] !== '' || !SLUG.test(parts[1])) return null;
  const slug = parts[1];
  if (parts.length === 2) return { redirect: `/${slug}/` };
  const rest = parts.slice(2);
  if (rest[rest.length - 1] === '') rest[rest.length - 1] = 'index.html';
  if (!rest.every((s) => SEGMENT.test(s) && s !== '.' && s !== '..')) return null;
  return { slug, key: `${slug}/${rest.join('/')}` };
}

export default {
  async fetch(request, env) {
    const method = request.method;
    if (method !== 'GET' && method !== 'HEAD') {
      return respond('Method not allowed', 405, TYPES.txt, { Allow: 'GET, HEAD' });
    }
    const url = new URL(request.url);
    if (url.pathname === '/robots.txt') {
      return respond(method === 'HEAD' ? null : ROBOTS_TXT, 200, TYPES.txt, {
        'Cache-Control': 'public, max-age=3600',
      });
    }
    const target = route(url.pathname);
    if (target === null) return notFound(method);
    if (target.redirect) {
      return respond(null, 301, TYPES.txt, { Location: target.redirect + url.search });
    }
    const ext = target.key.slice(target.key.lastIndexOf('.') + 1).toLowerCase();
    const type = TYPES[ext];
    if (!type) return notFound(method);
    const body = await env.PREVIEWS.get(target.key, { type: 'text' });
    if (body === null) return notFound(method);
    return respond(method === 'HEAD' ? null : body, 200, type, { 'Cache-Control': 'public, max-age=300' });
  },
};
