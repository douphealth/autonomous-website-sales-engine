#!/usr/bin/env node
// Cloudflare Pages build for the Git-connected project (`npm run build`, output `dist`).
//
// Publishes the campaign control plane UI (api/static) as a static site. On Pages the UI has no
// API of its own: it asks the operator for the address and token of the API they run
// (`uvicorn api.main:app`, reachable on localhost or through a tunnel) and calls it with CORS.
// Business data, previews and secrets never come from this build: they live behind that API.
//
// Output (dist/):
//   index.html                 the control plane (api/static/index.html) with the names of the files below,
//                              the engine address (a <meta>, so the page needs no request for it) and an
//                              early connection to that engine
//   static/f/app.<hash>.js     the start file: app.js and every module it needs for the first screen, in one
//   static/f/<page>.<hash>.js  one file for each part that is loaded when it is needed (see "Bundling")
//   static/f/app.<hash>.css    the stylesheet
//   static/favicon.svg         the icon, at the path FastAPI serves it on
//   config.json                {"api_url": "<engine address>"}: the value of WSE_API_URL when it is
//                              an https:// origin (or http://localhost / 127.0.0.1 for testing),
//                              else "". With an address preset, the dashboard only asks for the
//                              access key. Never a secret: it is public, like every file here.
//                              A build of main on Cloudflare adds "production": true, which sends a
//                              one-off deployment address to the project's permanent one.
//   _headers                   noindex, no-referrer, DENY framing, nosniff and a strict CSP; config.json
//                              is revalidated on every load (no-cache); files in static/f/ carry a hash of
//                              their content in the name, so a browser keeps them and never asks again
//   robots.txt                 disallow everything
//   404.html                   a real "Not found" page (no single-page-app fallback)
//
// FastAPI serves api/static as it is; both ways run the same code. Comments, indentation and empty
// lines are taken out here; nothing is renamed, so an error message still names the real function.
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
import { createHash } from 'node:crypto';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Script } from 'node:vm';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const source = join(repo, 'api', 'static');
const out = join(repo, 'dist');

// Every file the UI consists of: path in api/static -> the path the engine serves it on. The stylesheet
// and the scripts are published in static/f/ instead (see "Bundling"); nothing that is not listed is.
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
  'js/search.js': 'static/js/search.js',
  'js/selftest.js': 'static/js/selftest.js',
  'js/services.js': 'static/js/services.js',
  'js/setup.js': 'static/js/setup.js',
  'js/store.js': 'static/js/store.js',
  'js/system.js': 'static/js/system.js',
  'js/texts.js': 'static/js/texts.js',
  'js/today.js': 'static/js/today.js',
  'js/vlist.js': 'static/js/vlist.js',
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

/static/f/*
  Cache-Control: public, max-age=31536000, immutable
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
// The preset address is the one external URL the site may name, in config.json and in the head of index.html.
if (SECRET.test(CONFIG) || JSON.parse(CONFIG).api_url !== preset.url) fail('config.json is not what was configured');
// ---------------------------------------------------------------------------------------------
// Bundling: one start file, one file for each part loaded later
// ---------------------------------------------------------------------------------------------
//
// The scripts are plain modules with a small set of forms: import { a, b as c } from './x.js',
// export const|function|class, and import('./js/x.js') in app.js for the pages loaded later. Any other
// form stops the build. Every module becomes a function that returns what it exports, stored in $M
// under its name; a part loaded later is a file with one function that adds its modules to $M. The start
// file knows the names (with hashes) of those files, they know nothing about it.

/** JavaScript without comments, indentation and empty lines. Texts, templates and patterns stay as they are. */
export function trimScript(code) {
  let text = '';
  let i = 0;
  const templates = []; // depth of braces inside each open ${ }
  let depth = 0;
  // What stands before a slash decides whether it divides or starts a pattern.
  const patternMayStart = () => {
    const before = text.trimEnd();
    return !before || /[=(,[!&|?:;{}+\-*%<>~^]$/.test(before) || /\b(?:return|typeof|case|in|of|do|else|void|throw|new|delete|await)$/.test(before);
  };
  const template = () => {
    // i is after the opening backtick or after the } of a ${ }
    while (i < code.length) {
      const c = code[i];
      if (c === '\\') {
        text += c + code[i + 1];
        i += 2;
      } else if (c === '`') {
        text += c;
        i += 1;
        return;
      } else if (c === '$' && code[i + 1] === '{') {
        text += '${';
        i += 2;
        templates.push(depth);
        depth = 0;
        return;
      } else {
        text += c;
        i += 1;
      }
    }
    fail('a template text does not end');
  };
  while (i < code.length) {
    const c = code[i];
    const two = c + (code[i + 1] || '');
    if (two === '//') {
      while (i < code.length && code[i] !== '\n') i += 1;
    } else if (two === '/*') {
      const end = code.indexOf('*/', i + 2);
      if (end < 0) fail('a comment does not end');
      text += code.slice(i, end).includes('\n') ? '\n' : ' ';
      i = end + 2;
    } else if (c === '"' || c === "'") {
      const from = i;
      i += 1;
      while (code[i] !== c) {
        if (code[i] === '\n' || i >= code.length) fail('a text does not end');
        i += code[i] === '\\' ? 2 : 1;
      }
      i += 1;
      text += code.slice(from, i);
    } else if (c === '`') {
      text += c;
      i += 1;
      template();
    } else if (c === '/' && patternMayStart()) {
      const from = i;
      let set = false;
      i += 1;
      while (code[i] !== '/' || set) {
        if (code[i] === '\n' || i >= code.length) fail('a pattern does not end');
        if (code[i] === '\\') i += 1;
        else if (code[i] === '[') set = true;
        else if (code[i] === ']') set = false;
        i += 1;
      }
      i += 1;
      text += code.slice(from, i);
    } else if (c === '\n') {
      // Line ends stay (they can end a statement); what is empty around them goes.
      text = text.replace(/[ \t]+$/, '');
      if (!text.endsWith('\n')) text += c;
      i += 1;
      while (code[i] === ' ' || code[i] === '\t' || code[i] === '\n') i += 1;
    } else {
      if (c === '{') depth += 1;
      if (c === '}') {
        if (depth === 0 && templates.length) {
          depth = templates.pop();
          text += c;
          i += 1;
          template();
          continue;
        }
        depth -= 1;
      }
      text += c;
      i += 1;
    }
  }
  return text.trim();
}

/** A stylesheet without comments and without the spaces that mean nothing. */
export function trimStyles(css) {
  const kept = [];
  return css.replace(/\/\*[\s\S]*?\*\/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'/g, (part) => {
    if (part.startsWith('/*')) return ' ';
    kept.push(part);
    return `\u0001${kept.length - 1}\u0001`;
  }).replace(/\s+/g, ' ').replace(/ ?([{};]) ?/g, '$1').replace(/, /g, ',').replace(/;}/g, '}').trim()
    .replace(/\u0001(\d+)\u0001/g, (all, n) => kept[Number(n)]);
}

const keyOf = (path) => path.replace(/^js\//, '').replace(/\.js$/, '');

/** One module as a function body: {name, imports: [names], later: [names], code}. */
function readModule(path) {
  const name = keyOf(path);
  if (files[PUBLISH[path]].includes('$M')) fail(`${path} uses the name $M, which this build needs`);
  const imports = [];
  const later = [];
  const exported = [];
  const target = (from) => {
    const file = path === 'app.js' ? from.replace(/^\.\//, '') : `js/${from.replace(/^\.\//, '')}`;
    if (!/^\.\/(?:js\/)?[a-z0-9-]+\.js$/.test(from) || !(file in PUBLISH)) fail(`${path} imports ${from}, which is not a file of the dashboard`);
    return keyOf(file);
  };
  let code = trimScript(files[PUBLISH[path]]);
  code = code.replace(/^import\s*\{([^{}]*)\}\s*from\s*'([^']+)';?$/gm, (all, names, from) => {
    const key = target(from);
    if (!imports.includes(key)) imports.push(key);
    const list = names.split(',').map((n) => n.trim()).filter(Boolean).map((n) => n.replace(/\s+as\s+/, ': '));
    return `const { ${list.join(', ')} } = $M['${key}'];`;
  });
  code = code.replace(/^export\s+(const|class|function|async function)\s+([A-Za-z_$][\w$]*)/gm, (all, kind, id) => {
    exported.push(id);
    return `${kind} ${id}`;
  });
  code = code.replace(/\bimport\('([^']+)'\)/g, (all, from) => {
    const key = target(from);
    if (!later.includes(key)) later.push(key);
    return `partOf('${key}')`;
  });
  if (/^(?:import|export)\b/m.test(code) || /\bimport\s*\(/.test(code)) fail(`${path} uses a form of import or export this build does not know`);
  return { name, imports, later, code: `$M['${name}'] = (() => {\n${code}\nreturn { ${exported.join(', ')} };\n})();` };
}

/** The modules needed for a list of them, each after the ones it uses. */
function inOrder(names, modules, without = []) {
  const done = [];
  const visit = (name, trail) => {
    if (trail.includes(name)) fail(`modules import each other: ${[...trail, name].join(' -> ')}`);
    if (done.includes(name) || without.includes(name)) return;
    for (const next of modules[name].imports) visit(next, [...trail, name]);
    done.push(name);
  };
  for (const name of names) visit(name, []);
  return done;
}

function checkScript(name, code) {
  try {
    // Read, never run: a mistake of trimScript would show here as a syntax error.
    const parsed = new Script(code, { filename: name });
    if (!parsed) fail(`${name} could not be read`);
  } catch (err) {
    fail(`${name} is not a valid script after bundling: ${err.message}`);
  }
}

function hashed(name, ending, text) {
  return `static/f/${name}.${createHash('sha256').update(text).digest('hex').slice(0, 12)}.${ending}`;
}

const modules = {};
for (const path of allowed.filter((p) => p.endsWith('.js'))) {
  const one = readModule(path);
  modules[one.name] = one;
}
const startNames = inOrder(['app'], modules);
const laterPages = modules.app.later;
if (startNames.some((name) => name !== 'app' && modules[name].later.length)) fail('only app.js may load parts later');
if (laterPages.some((name) => startNames.includes(name))) fail(`loaded later but also at the start: ${laterPages.filter((n) => startNames.includes(n)).join(', ')}`);
const lost = Object.keys(modules).filter((name) => !startNames.includes(name) && !inOrder(laterPages, modules, startNames).includes(name));
if (lost.length) fail(`no page uses ${lost.join(', ')}`);

// A module used by one part only travels inside that part's file.
const needs = Object.fromEntries(laterPages.map((page) => [page, inOrder([page], modules, startNames)]));
const users = (name) => laterPages.filter((page) => needs[page].includes(name));
const home = (name) => (!laterPages.includes(name) && users(name).length === 1 ? users(name)[0] : name);
const parts = {};
for (const page of laterPages) for (const name of needs[page]) if (!(parts[home(name)] || []).includes(name)) (parts[home(name)] = parts[home(name)] || []).push(name);

const built = {};
const partFiles = {};
for (const [part, names] of Object.entries(parts)) {
  const body = `($M) => {\n${names.map((name) => modules[name].code).join('\n')}\n}`;
  checkScript(`${part}.js`, `(${body})`);
  const text = `export default ${body};\n`;
  partFiles[part] = `/${hashed(part, 'js', text)}`;
  built[partFiles[part].slice(1)] = text;
}
const partsOf = Object.fromEntries(laterPages.map((page) => [page, [...new Set(needs[page].map(home))]]));
const START = `const $M = {};
const FILES = ${JSON.stringify(partFiles)};
const PARTS = ${JSON.stringify(partsOf)};
const asked = {};
const fetchPart = (name) => {
if (!asked[name]) {
asked[name] = import(FILES[name]).catch(() => import(\`\${FILES[name]}?again=\${Date.now()}\`)).catch((err) => { delete asked[name]; throw err; });
}
return asked[name];
};
const partOf = async (page) => {
const files = await Promise.all(PARTS[page].map(fetchPart));
PARTS[page].forEach((name, i) => { if (!$M[name]) files[i].default($M); });
return $M[page];
};
`;
const startCode = `${START}${startNames.map((name) => modules[name].code).join('\n')}\n`;
checkScript('app.js', startCode);
const startFile = hashed('app', 'js', startCode);
built[startFile] = startCode;
const styles = `${trimStyles(files['static/app.css'])}\n`;
const styleFile = hashed('app', 'css', styles);
built[styleFile] = styles;

/** A page with the published names in it, and without comments and indentation. */
function publishPage(name, html) {
  if (/<(?:pre|textarea)\b[^>]*>(?!<\/)/i.test(html)) fail(`${name}: this build would change the spaces inside <pre> and <textarea>`);
  const swap = (text, from, to) => {
    if (text.split(from).length !== 2) fail(`${name} must contain exactly one ${from}`);
    return text.replace(from, () => to);
  };
  let page = html.replace(/<!--[\s\S]*?-->/g, '').replace(/\n\s+/g, '\n');
  page = swap(page, '<link rel="stylesheet" href="/static/app.css">', `<link rel="stylesheet" href="/${styleFile}">`);
  if (name !== 'index.html') return page;
  const config = CONFIG.trim().replace(/&/g, '&amp;').replace(/"/g, '&quot;');
  const early = preset.url ? `<link rel="preconnect" href="${preset.url}" crossorigin>\n` : '';
  return swap(page, '<script type="module" src="/static/app.js"></script>',
    `<meta name="wse-config" content="${config}">\n${early}<script type="module" src="/${startFile}"></script>`);
}

const output = {
  ...built,
  'index.html': publishPage('index.html', files['index.html']),
  '404.html': publishPage('404.html', files['404.html']),
  'static/favicon.svg': files['static/favicon.svg'],
  'robots.txt': files['robots.txt'],
  _headers: files._headers,
  'config.json': CONFIG,
};
for (const [name, text] of Object.entries(output)) {
  if (SECRET.test(text)) fail(`${name} contains something that looks like a secret`);
  const plain = name.endsWith('.html') ? withoutDocLinks(name, text).split(preset.url || '\u0000').join('') : name === 'config.json' ? '' : text;
  const external = externalUrls(plain);
  if (external.length) fail(`${name} references external URL(s) after bundling: ${external.slice(0, 3).join(', ')}`);
  if (name.startsWith('static/f/') && !/^static\/f\/[a-z-]+\.[0-9a-f]{12}\.(?:js|css)$/.test(name)) fail(`internal: ${name} is not a fingerprinted name`);
}

rmSync(out, { recursive: true, force: true });
for (const [name, text] of Object.entries(output)) {
  const target = join(out, ...name.split('/'));
  mkdirSync(dirname(target), { recursive: true });
  writeFileSync(target, text);
}
const names = Object.keys(output).sort();
console.log(`build-pages: wrote ${names.length} files to ${out} (${names.join(', ')})`);
