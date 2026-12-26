/**
 * Parity between the browser build's inline PROFILES blob and the CLI's
 * profile data under src/defib/profiles/data.
 *
 * web/index.html carries its own hand-maintained copy of the SoC profiles so
 * the page can be deployed as static files. Nothing regenerates it, so it can
 * drift from the CLI — which is exactly how every chip in it ended up with its
 * PRESTEP0 stripped while staying selectable in the dropdown (defib#121).
 *
 * These tests fail when that happens again.
 *
 * Run: node --test web/profile-parity.test.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { SPL_SRAM_LIMIT } = require('./protocol.js');
const { SOCS: SIGMASTAR_SOCS } = require('./sigmastar.js');

const REPO_ROOT = path.join(__dirname, '..');
const DATA_DIR = path.join(REPO_ROOT, 'src', 'defib', 'profiles', 'data');
const MAX_ALIAS_DEPTH = 23;

/**
 * Resolve a chip to its profile object, following alias files.
 *
 * An alias is a profile file whose entire contents are a single token ending
 * in `.json` — e.g. hi3516ev300.json contains just "hi3516ev200.json". Missing
 * this indirection is what made the PRESTEP0 drift invisible: a naive read of
 * hi3516ev300.json finds no PRESTEP0 because it holds no fields at all.
 * Mirrors load_profile() in src/defib/profiles/loader.py.
 */
function resolveProfile(chip, depth = 0) {
  if (depth > MAX_ALIAS_DEPTH) return null;
  const file = path.join(DATA_DIR, `${chip}.json`);
  if (!fs.existsSync(file)) return null;
  const raw = fs.readFileSync(file, 'utf8').trim();
  const tokens = raw.split(/\s+/);
  if (tokens.length === 1 && tokens[0].endsWith('.json')) {
    return resolveProfile(tokens[0].slice(0, -5), depth + 1);
  }
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

/** Pull the inline `const PROFILES = {...};` blob out of web/index.html. */
function readWebProfiles() {
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
  // Tolerate CRLF and trailing whitespace — a checkout with core.autocrlf=true
  // would otherwise fail this on a formatting detail rather than a real drift.
  const m = html.match(/const PROFILES = (\{[\s\S]*?\});[ \t]*\r?$/m);
  assert.ok(m, 'could not locate the PROFILES blob in web/index.html');
  return JSON.parse(m[1]);
}

describe('web PROFILES vs CLI profile data', () => {
  const webProfiles = readWebProfiles();

  it('every chip in the web dropdown has a CLI profile behind it', () => {
    const orphans = Object.keys(webProfiles).filter(c => resolveProfile(c) === null);
    assert.deepEqual(orphans, [],
      `web-only chips with no resolvable CLI profile: ${orphans.join(', ')}`);
  });

  // PRESTEP0 also selects how the bootrom is started: without it the page
  // would try the wrong handshake (defib#121).
  it('every chip has the same data as in the CLI', () => {
    for (const [chip, web] of Object.entries(webProfiles)) {
      const cli = resolveProfile(chip);
      for (const key of ['PRESTEP0', 'DDRSTEP0', 'PRESTEP1', 'ADDRESS', 'FILELEN', 'STEPLEN']) {
        assert.deepEqual(web[key], cli[key], `${chip} ${key}`);
      }
    }
  });
});

describe('SPL SRAM windows', () => {
  // The Web UI caps a -nor SPL at the window the CLI profile sets
  // (SRAMLIMIT); its inline PROFILES carry none, so protocol.js keeps them.
  it('SPL_SRAM_LIMIT names every CLI SRAMLIMIT, with the same value', () => {
    const fromCli = {};
    for (const f of fs.readdirSync(DATA_DIR).filter((n) => n.endsWith('.json'))) {
      const raw = fs.readFileSync(path.join(DATA_DIR, f), 'utf8').trim();
      if (!raw.startsWith('{')) continue;
      const p = JSON.parse(raw);
      if (p.SRAMLIMIT) fromCli[f.replace(/\.json$/, '')] = parseInt(p.SRAMLIMIT, 16);
    }
    assert.ok(Object.keys(fromCli).length > 0);
    assert.deepEqual(SPL_SRAM_LIMIT, fromCli);
  });
});

describe('SigmaStar chips', () => {
  it('SOCS names every CLI profile of that USB family', () => {
    const fromCli = fs.readdirSync(DATA_DIR)
      .map(f => f.replace(/\.json$/, ''))
      .filter(c => resolveProfile(c)?.USB_FAMILY === 'sigmastar');
    assert.deepEqual([...SIGMASTAR_SOCS].sort(), fromCli.sort());
  });
});
