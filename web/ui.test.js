const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

test('progress label remains visible and follows progress updates', () => {
  assert.match(html, /<div class="progress-label" id="progress-label">0%<\/div>/);
  const match = html.match(/function setProgress\(sent, total, label\) \{[\s\S]*?\n\}/);
  assert.ok(match);
  const elements = { 'progress-bar': { style: {} }, 'progress-label': {} };
  const context = { document: { getElementById: id => elements[id] } };
  vm.runInNewContext(match[0] + "\nsetProgress(1, 4, 'SPL');", context);
  assert.equal(elements['progress-bar'].style.width, '25%');
  assert.equal(elements['progress-label'].textContent, 'SPL 25%');
  assert.match(html, /getElementById\('progress-label'\)\.textContent = '0%'/);
});

test('dump button keeps its label after a dump', () => {
  assert.match(html, /id="dump-flash-btn"[^>]*>Dump flash<\/button>/);
  assert.match(html, /btn\.textContent = 'Dump flash'/);
});
