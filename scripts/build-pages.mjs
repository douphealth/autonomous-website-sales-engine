#!/usr/bin/env node
// Cloudflare Pages build for the Git-connected project (`npm run build`, output `dist`).
//
// This repository holds code only. Preview websites are generated from private
// business data that is never committed, so a Git build cannot (and must not)
// contain them; they are published separately by Direct Upload
// (`python -m wse export-demos --upload`, see docs/CLOUDFLARE_PAGES.md).
//
// The Git deployment therefore publishes only the static `site-shell/`: a
// noindex "Not found" page, a disallow-all robots.txt and security headers.
// The build has no dependencies, needs no network and fails closed: any file in
// `site-shell/` outside the allowlist, or a shell that no longer blocks
// indexing, stops the deployment.
//
// Usage: npm run build   (or: node scripts/build-pages.mjs) -> <repo>/dist
import { lstatSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const shell = join(repo, 'site-shell');
const out = join(repo, 'dist');
const ALLOWED = ['404.html', '_headers', 'index.html', 'robots.txt'];

function fail(message) {
  console.error(`build-pages: ${message}`);
  process.exit(1);
}

const present = readdirSync(shell).sort();
const unexpected = present.filter((name) => !ALLOWED.includes(name));
if (unexpected.length) fail(`unexpected file(s) in site-shell/: ${unexpected.join(', ')}`);
const missing = ALLOWED.filter((name) => !present.includes(name));
if (missing.length) fail(`missing file(s) in site-shell/: ${missing.join(', ')}`);
for (const name of ALLOWED) {
  if (!lstatSync(join(shell, name)).isFile()) fail(`site-shell/${name} is not a regular file`);
}

// Read once, normalized to LF: a Windows checkout may have CRLF, and _headers and
// robots.txt are served exactly as written.
const content = Object.fromEntries(
  ALLOWED.map((name) => [name, readFileSync(join(shell, name), 'utf8').replace(/\r\n/g, '\n')]),
);
if (!/^User-agent: \*$/m.test(content['robots.txt']) || !/^Disallow: \/$/m.test(content['robots.txt'])) {
  fail('robots.txt must disallow all crawlers');
}
for (const page of ['index.html', '404.html']) {
  if (!/<meta name="robots" content="noindex/.test(content[page])) fail(`${page} must carry a noindex robots meta tag`);
  if (/(?:src|href)="(?:https?:)?\/\//i.test(content[page])) fail(`${page} must not load external resources`);
}
if (!/^\/\*$/m.test(content['_headers']) || !/^\s+X-Robots-Tag: noindex/m.test(content['_headers'])) {
  fail('_headers must send X-Robots-Tag: noindex for /*');
}

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });
for (const name of ALLOWED) writeFileSync(join(out, name), content[name]);
console.log(`build-pages: wrote ${ALLOWED.length} files to ${out} (${ALLOWED.join(', ')})`);
