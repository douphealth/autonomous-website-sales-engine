#!/usr/bin/env node
// Cloudflare Pages build for the Git-connected project (`npm run build`, output `dist`).
//
// Publishes the campaign control plane UI (api/static) as a static site. On Pages the UI has no
// API of its own: it asks the operator for the address and token of the API they run
// (`uvicorn api.main:app`, reachable on localhost or through a tunnel) and calls it with CORS.
// Business data, previews and secrets never come from this build: they live behind that API.
//
// Output (dist/):
//   index.html                 the control plane (api/static/index.html)
//   static/...                 its stylesheet, scripts and icon, at the same /static/ paths that
//                              FastAPI serves them on
//   config.json                {"api_url": "<engine address>"}: the value of WSE_API_URL when it is
//                              an https:// origin (or http://localhost / 127.0.0.1 for testing),
//                              else "". With an address preset, the dashboard only asks for the
//                              access key. Never a secret: it is public, like every file here.
//                              A build of main on Cloudflare adds "production": true, which sends a
//                              one-off deployment address to the project's permanent one.
//   _headers                   noindex, no-referrer, DENY framing, nosniff and a strict CSP;
//                              config.json is revalidated on every load (no-cache)
//   robots.txt                 disallow everything
//   404.html                   a real "Not found" page (no single-page-app fallback)
//
// The build has no dependencies, needs no network and fails closed: any file in api/static that
// is not on the allowlist below (or a symlink, or a missing file), an external resource, inline
// script or style, an HTML-parsing sink in the scripts, or anything that looks like a secret
// stops the deployment before dist/ is written.
//
// _headers format: https://developers.cloudflare.com/pages/configuration/headers/
// (a URL pattern line followed by indented "Name: value" lines; at most 2,000 characters a line).
//
// Usage: npm run build   (or: node scripts/build-pages.mjs) -> <repo>/dist
//        WSE_API_URL=https://engine.example.com npm run build   (preset the engine address)
import { lstatSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const source = join(repo, 'api', 'static');
const out = join(repo, 'dist');

// Every file the UI consists of: path in api/static -> published path in dist/.
const PUBLISH = {
  'index.html': 'index.html',
  'app.css': 'static/app.css',
  'app.js': 'static/app.js',
  'favicon.svg': 'static/favicon.svg',
  'js/api.js': 'static/js/api.js',
  'js/autopilot.js': 'static/js/autopilot.js',
  'js/campaign.js': 'static/js/campaign.js',
  'js/campaigns.js': 'static/js/campaigns.js',
  'js/charts.js': 'static/js/charts.js',
  'js/connect.js': 'static/js/connect.js',
  'js/dom.js': 'static/js/dom.js',
  'js/helpers.js': 'static/js/helpers.js',
  'js/inbox.js': 'static/js/inbox.js',
  'js/lead.js': 'static/js/lead.js',
  'js/leads.js': 'static/js/leads.js',
  'js/outreach.js': 'static/js/outreach.js',
  'js/overview.js': 'static/js/overview.js',
  'js/revenue.js': 'static/js/revenue.js',
  'js/scale.js': 'static/js/scale.js',
  'js/selftest.js': 'static/js/selftest.js',
  'js/setup.js': 'static/js/setup.js',
  'js/system.js': 'static/js/system.js',
  'js/welcome.js': 'static/js/welcome.js',
  'js/widgets.js': 'static/js/widgets.js',
};
// Files the build writes itself (not copied from api/static).
const GENERATED = ['config.json', '_headers', 'robots.txt', '404.html'];
const MAX_BYTES = 512 * 1024;

/**
 * The engine address to preset in config.json: an https:// origin (no path, query, fragment or
 * credentials), or a plain-http loopback origin for local testing. Anything else returns '' with
 * the reason, so a typo can never point the dashboard at an unexpected or insecure address.
 */
export function presetApiUrl(raw) {
  const text = String(raw ?? '').trim();
  if (!text) return { url: '', reason: '' };
  let url;
  try {
    url = new URL(text);
  } catch {
    return { url: '', reason: 'it is not a valid URL' };
  }
  if (url.username || url.password) return { url: '', reason: 'it contains credentials' };
  if (url.search || url.hash) return { url: '', reason: 'it has a query string or fragment' };
  if (url.pathname !== '/' && url.pathname !== '') return { url: '', reason: 'it has a path (use the origin only)' };
  const host = url.hostname.toLowerCase();
  const loopback = host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
  if (url.protocol === 'https:') return { url: url.origin, reason: '' };
  if (url.protocol === 'http:' && loopback) return { url: url.origin, reason: '' };
  return { url: '', reason: 'only https:// addresses (or http://localhost for testing) are allowed' };
}

// connect-src and frame-src allow http: and https: because the operator's API (and the preview
// pages it serves) can be on localhost or on any tunnel host; everything else is same-origin.
const CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self' data: http: https:",
  "connect-src 'self' http: https:",
  'frame-src http: https:',
  "object-src 'none'",
  "base-uri 'none'",
  "frame-ancestors 'none'",
].join('; ');

const HEADERS = `/*
  Content-Security-Policy: ${CSP}
  X-Robots-Tag: noindex, nofollow
  X-Content-Type-Options: nosniff
  Referrer-Policy: no-referrer
  X-Frame-Options: DENY
  Cross-Origin-Opener-Policy: same-origin
  Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=()

/config.json
  Cache-Control: no-cache
`;

const ROBOTS = 'User-agent: *\nDisallow: /\n';

const NOT_FOUND = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
<title>Not found · Sales Engine</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/app.css">
</head>
<body>
<main class="connect">
<div class="connect__card card">
<h1>Not found</h1>
<p class="muted">There is nothing at this address.</p>
<p><a class="btn btn--primary" href="/">Open the control plane</a></p>
</div>
</main>
</body>
</html>
`;

const SVG_NAMESPACE = 'http://www.w3.org/2000/svg';
// The only off-site addresses the page may name: the server guide and the Windows download, on the
// connect screen. Allowed exactly, only in index.html, and only as the href of an <a> that opens in
// a new tab with rel="noopener noreferrer" (a link the owner chooses to follow, never a resource the
// page loads). Mirrored in tests/app/test_phase6_ui.py (DOC_LINKS).
const DOC_LINKS = Object.freeze([
  'https://github.com/douphealth/autonomous-website-sales-engine/blob/main/docs/DEPLOY_VPS.md',
  'https://github.com/douphealth/autonomous-website-sales-engine/archive/refs/heads/main.zip',
]);
const LOOPBACK = /^(?:localhost|127(?:\.[0-9]{1,3}){3}|\[::1\])(?::[0-9]+)?$/i;
const SECRET = /(sk_live_[0-9a-zA-Z]{8,}|rk_live_[0-9a-zA-Z]{8,}|gh[pousr]_[0-9A-Za-z]{30,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)/;
const SINKS = /\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\s*\(|new\s+Function\b|set(?:Timeout|Interval)\s*\(\s*['"`])/;

function fail(message) {
  console.error(`build-pages: ${message}`);
  process.exit(1);
}

/** All files under dir as POSIX paths relative to it; symlinks and special files fail the build. */
function walk(dir, prefix = '') {
  const found = [];
  for (const name of readdirSync(dir).sort()) {
    const rel = prefix ? `${prefix}/${name}` : name;
    const stat = lstatSync(join(dir, name));
    if (stat.isSymbolicLink()) fail(`api/static/${rel} is a symbolic link`);
    if (stat.isDirectory()) found.push(...walk(join(dir, name), rel));
    else if (stat.isFile()) found.push(rel);
    else fail(`api/static/${rel} is not a regular file`);
  }
  return found;
}

/** Code without its comment-only lines, so documentation links in comments are allowed. */
function withoutCommentLines(text) {
  return text.split('\n').filter((line) => !/^\s*(\/\/|\/\*|\*)/.test(line)).join('\n');
}

/** URLs that would point outside this site and the operator's own machine. */
function externalUrls(text) {
  const urls = text.match(/(?:\bhttps?:)?\/\/[^\s"'`<>)\\]+/gi) || [];
  return urls.filter((url) => {
    if (!/^(?:https?:)?\/\/[a-z0-9[]/i.test(url)) return false;
    if (url === SVG_NAMESPACE) return false;
    const host = url.replace(/^(?:https?:)?\/\//i, '').split(/[/?#]/)[0].replace(/[.,;:!]+$/, '');
    return !LOOPBACK.test(host);
  });
}

/** html with the href of each allowed documentation link (see DOC_LINKS) taken out of its <a> tag. */
function withoutDocLinks(name, html) {
  return html.replace(/<a\b[^>]*>/gi, (tag) => {
    const href = /\shref="([^"]*)"/.exec(tag);
    if (!href || !DOC_LINKS.includes(href[1])) return tag;
    if (name !== 'index.html') fail(`${name} must not link to ${href[1]}`);
    if (!/\srel="noopener noreferrer"/.test(tag) || !/\starget="_blank"/.test(tag)) {
      fail(`${name}: the link to ${href[1]} needs target="_blank" rel="noopener noreferrer"`);
    }
    return tag.replace(href[0], '');
  });
}

function checkHtml(name, html) {
  if (!html.includes('<meta name="robots" content="noindex, nofollow">')) fail(`${name} must carry a noindex robots meta tag`);
  if (/(?:src|href|action|srcset|poster|data)\s*=\s*["']?\s*(?:https?:)?\/\//i.test(withoutDocLinks(name, html))) {
    fail(`${name} must not load external resources`);
  }
  if (/<script\b(?![^>]*\bsrc=)[^>]*>/i.test(html)) fail(`${name} must not contain inline scripts`);
  if (/<style\b/i.test(html) || /\sstyle\s*=/i.test(html)) fail(`${name} must not contain inline styles`);
  if (/\son[a-z]+\s*=/i.test(html)) fail(`${name} must not contain inline event handlers`);
}

const present = walk(source);
const allowed = Object.keys(PUBLISH);
const unexpected = present.filter((rel) => !allowed.includes(rel));
if (unexpected.length) fail(`unexpected file(s) in api/static/: ${unexpected.join(', ')}`);
const missing = allowed.filter((rel) => !present.includes(rel));
if (missing.length) fail(`missing file(s) in api/static/: ${missing.join(', ')}`);

// Read once, normalized to LF: a Windows checkout may have CRLF.
const files = {};
for (const rel of allowed) {
  const raw = readFileSync(join(source, rel));
  if (raw.length > MAX_BYTES) fail(`api/static/${rel} is larger than ${MAX_BYTES} bytes`);
  files[PUBLISH[rel]] = raw.toString('utf8').replace(/\r\n/g, '\n');
}
files['_headers'] = HEADERS;
files['robots.txt'] = ROBOTS;
files['404.html'] = NOT_FOUND;

// config.json: the engine address the deployment presets (WSE_API_URL), or "" to ask the owner.
const preset = presetApiUrl(process.env.WSE_API_URL);
if (preset.reason) {
  console.warn(`build-pages: WSE_API_URL ignored (${preset.reason}); config.json leaves the engine address empty`);
}
const production = process.env.CF_PAGES === '1' && process.env.CF_PAGES_BRANCH === 'main';
const CONFIG = `${JSON.stringify({ api_url: preset.url, ...(production ? { production } : {}) })}\n`;
if (Object.keys(files).some((name) => !GENERATED.includes(name) && !Object.values(PUBLISH).includes(name))) {
  fail('internal: an output file is neither published nor generated');
}

for (const [name, text] of Object.entries(files)) {
  if (SECRET.test(text)) fail(`${name} contains something that looks like a secret`);
  if (text.includes('\u0000')) fail(`${name} is not a text file`);
  const code = name.endsWith('.js') ? withoutCommentLines(text) : name.endsWith('.html') ? withoutDocLinks(name, text) : text;
  const external = externalUrls(name.endsWith('.css') ? text.replace(/\/\*[\s\S]*?\*\//g, '') : code);
  if (external.length) fail(`${name} references external URL(s): ${external.slice(0, 3).join(', ')}`);
  if (name.endsWith('.js') && SINKS.test(code)) fail(`${name} uses an HTML or code sink (${code.match(SINKS)[1]})`);
  if (name.endsWith('.html')) checkHtml(name, text);
}
if (!/^User-agent: \*$/m.test(files['robots.txt']) || !/^Disallow: \/$/m.test(files['robots.txt'])) {
  fail('robots.txt must disallow all crawlers');
}
if (!/^\/\*$/m.test(files['_headers']) || !/^\s+X-Robots-Tag: noindex/m.test(files['_headers'])) {
  fail('_headers must send X-Robots-Tag: noindex for /*');
}
if (files['_headers'].split('\n').some((line) => line.length > 2000)) fail('_headers has a line over 2,000 characters');
if (!/^\/config\.json\n {2}Cache-Control: no-cache$/m.test(files['_headers'])) fail('_headers must revalidate config.json');
// The preset address is the one external URL the site may name, and only in config.json.
if (SECRET.test(CONFIG) || JSON.parse(CONFIG).api_url !== preset.url) fail('config.json is not what was configured');
files['config.json'] = CONFIG;

rmSync(out, { recursive: true, force: true });
for (const [name, text] of Object.entries(files)) {
  const target = join(out, ...name.split('/'));
  mkdirSync(dirname(target), { recursive: true });
  writeFileSync(target, text);
}
const names = Object.keys(files).sort();
console.log(`build-pages: wrote ${names.length} files to ${out} (${names.join(', ')})`);
