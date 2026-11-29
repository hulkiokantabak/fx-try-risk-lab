import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../docs/analytics.js', import.meta.url), 'utf8');
const site = 'https://hulkiokantabak.github.io';
const root = '/fx-try-risk-lab/';
function visit(path, signals = {}, origin = site, hidden = false) {
  const pixels = [];
  const listeners = new Map();
  const document = {
    body: { appendChild: (pixel) => pixels.push(pixel) },
    createElement: (tag) => {
      assert.equal(tag, 'img');
      return {};
    },
    visibilityState: hidden ? 'hidden' : 'visible',
    addEventListener: (event, handler) => listeners.set(event, handler),
    removeEventListener: (event) => listeners.delete(event),
  };
  const context = vm.createContext({
    location: new URL(path, origin),
    navigator: signals,
    window: {},
    document,
  });
  const run = () => vm.runInContext(source, context);
  run();
  return {
    pixels,
    run,
    reveal: () => {
      document.visibilityState = 'visible';
      listeners.get('visibilitychange')?.();
    },
  };
}

test('counts the canonical page once without query, fragment, referrer or cookies', () => {
  const session = visit(root + 'index.html?fixture=do-not-send#private');
  session.run();
  assert.equal(session.pixels.length, 1);
  const pixel = session.pixels[0];
  const url = new URL(pixel.src);
  assert.equal(url.origin + url.pathname, 'https://hulkiokantabak.goatcounter.com/count');
  assert.deepEqual([...url.searchParams.keys()], ['p', 'rnd']);
  assert.equal(url.searchParams.get('p'), root);
  assert.equal(pixel.referrerPolicy, 'no-referrer');
  assert.equal(pixel.crossOrigin, 'anonymous');
});

test('does not count nonpublic hosts, noncanonical paths, automation, or privacy opt-outs', () => {
  for (const signals of [
    { doNotTrack: '1' },
    { msDoNotTrack: 'yes' },
    { globalPrivacyControl: true },
    { webdriver: true },
    { onLine: false },
  ]) assert.equal(visit(root, signals).pixels.length, 0);
  assert.equal(visit(root, {}, 'http://localhost:4173').pixels.length, 0);
  assert.equal(visit(root + 'missing').pixels.length, 0);
  assert.equal(visit('/').pixels.length, 0);
});

test('does not count a hidden page until it becomes visible', () => {
  const session = visit(root, {}, site, true);
  assert.equal(session.pixels.length, 0);
  session.reveal();
  session.reveal();
  assert.equal(session.pixels.length, 1);
});

test('counts the fixed methodology path independently of URL parameters', () => {
  const pathname = root + 'methodology.html';
  const { pixels } = visit(pathname + '?fixture=do-not-send');
  assert.equal(pixels.length, 1);
  assert.equal(new URL(pixels[0].src).searchParams.get('p'), pathname);
});
