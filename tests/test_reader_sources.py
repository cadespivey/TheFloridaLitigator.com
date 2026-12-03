"""Check the public projection against the issue that exposed these regressions."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_reader_sources_and_repeated_opinions():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = r"""
const assert = require('node:assert/strict');
const {issueItems, readerSources} = require('./src/flwu/data/web/search.js');
const issue = require('./website/updates/update-c5499b2f40c6174a2b08.json');
const cases = issueItems(issue, 'case_law');
const named = name => cases.filter(item => item.title.includes(name));
for (const name of ['Eutsey', 'Safepoint']) assert.equal(named(name).length, 1);
assert.equal(named('Jeremey Masters').length, 2);
const [pdf, listing] = readerSources(named('Eutsey')[0]);
assert.ok(pdf.label.includes('Eutsey') && pdf.label.includes('2025-2833'));
assert.match(pdf.url, /Opinion_2025-2833\.pdf$/);
assert.equal(listing.url, 'https://4dca.flcourts.gov/search/?searchtype=opinions&query=2025-2833');
assert.match(listing.label, /Fourth District Court of Appeal.*2025-2833/);
const flooding = issue.sections.procedural_rules.items.find(item => item.title.includes('flooding'));
const orders = readerSources(flooding);
assert.equal(orders.length, 5);
assert.equal(orders[0].url, 'https://supremecourt.flcourts.gov/Practice-Procedures/Administrative-Orders');
for (const number of [63, 64, 65, 66]) {
  const order = orders.find(source => source.label.includes('AOSC26-' + number));
  assert.ok(order && order.url.includes('AOSC26-' + number));
}
for (const section of Object.keys(issue.sections)) {
  for (const item of issueItems(issue, section)) {
    const sources = readerSources(item);
    assert.ok(sources.length > 0);
    assert.equal(new Set(sources.map(s => s.url)).size, sources.length);
    for (const s of sources) {
      assert.notEqual(s.label, new URL(s.url).hostname);
      assert.ok(!new URL(s.url).pathname.startsWith('/_search'));
    }
  }
}
const preview = {url: 'evidence/test.txt', label: 'Preview'};
assert.deepEqual(readerSources({title:'Saved evidence', citations:[preview, preview]}),
                 [{url:preview.url, label:'Saved evidence'}]);
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True)
