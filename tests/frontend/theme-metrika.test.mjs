import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { SITE_DIR, makeEl } from "./helpers.mjs";

// F5: after analytics consent, consent.js sends the visit theme to Yandex
// Metrika as ym(ID, "params", { theme }) and an update when it changes.
// ym is mocked; nothing is loaded from the network.

const CONSENT_JS = fs.readFileSync(path.join(SITE_DIR, "consent.js"), "utf8");

function makeMql(matches, { legacy = false } = {}) {
  const listeners = [];
  const mql = { matches, media: "(prefers-color-scheme: dark)" };
  if (legacy) mql.addListener = fn => listeners.push(fn);
  else mql.addEventListener = (type, fn) => { if (type === "change") listeners.push(fn); };
  mql.fire = next => { mql.matches = next; listeners.forEach(fn => fn({ matches: next })); };
  mql.listeners = listeners;
  return mql;
}

function load({ consent = false, dark = false, legacy = false, noMatchMedia = false } = {}) {
  const store = new Map(consent ? [["headinspect_analytics_consent", "accepted"]] : []);
  const inserted = [];
  const body = makeEl("body");
  let acceptBtn = null;
  const mql = makeMql(dark, { legacy });
  const firstScript = { parentNode: { insertBefore: el => inserted.push(el) } };

  const sandbox = {
    console,
    Date,
    localStorage: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) },
    location: { href: "https://headinspect.ru/" },
    document: {
      readyState: "complete",
      referrer: "",
      scripts: [],
      body,
      createElement: tag => {
        const el = makeEl(tag);
        el.setAttribute = () => {};
        el.querySelector = sel => {
          if (sel === ".analytics-accept") {
            acceptBtn = acceptBtn || { listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } };
            return acceptBtn;
          }
          return null;
        };
        return el;
      },
      getElementsByTagName: () => [firstScript],
      querySelector: () => null,
      addEventListener: () => {},
    },
  };
  body.appendChild = el => { el.remove = () => {}; return el; };
  if (!noMatchMedia) sandbox.matchMedia = () => mql;
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(CONSENT_JS, sandbox, { filename: "consent.js" });
  // The real Metrika snippet defines window.ym as a queue (ym.a) until tag.js
  // loads - which never happens here, so the queue is the record of calls.
  // JSON round-trip: values from the vm context have foreign prototypes.
  return {
    sandbox,
    ymCalls: () => (sandbox.ym ? JSON.parse(JSON.stringify((sandbox.ym.a || []).map(a => Array.from(a)))) : []),
    inserted, mql, accept: () => acceptBtn.listeners.click(),
  };
}

const params = calls => calls.filter(c => c[1] === "params");

test("before consent: no Metrika loaded, no theme sent, no media listener", () => {
  const t = load({ consent: false, dark: true });
  assert.equal(t.sandbox.ym, undefined, "ym must not exist before consent");
  assert.equal(t.inserted.length, 0, "tag.js must not be requested before consent");
  assert.equal(t.mql.listeners.length, 0);
});

test("after clicking 'Принять': init first, then params { theme: 'dark' }", () => {
  const t = load({ consent: false, dark: true });
  t.accept();
  const calls = t.ymCalls();
  assert.equal(calls[0][1], "init");
  assert.deepEqual(params(calls).map(c => [c[0], c[2].theme]), [[111906427, "dark"]]);
  assert.equal(t.inserted.length, 1, "counter loaded exactly once");
});

test("returning visitor with stored consent: light theme sent on load", () => {
  const t = load({ consent: true, dark: false });
  assert.deepEqual(params(t.ymCalls()).map(c => c[2]), [{ theme: "light" }]);
});

test("theme change during the visit sends an update", () => {
  const t = load({ consent: true, dark: false });
  t.mql.fire(true);
  t.mql.fire(false);
  assert.deepEqual(params(t.ymCalls()).map(c => c[2].theme), ["light", "dark", "light"]);
});

test("old Safari addListener API is supported", () => {
  const t = load({ consent: true, dark: true, legacy: true });
  t.mql.fire(false);
  assert.deepEqual(params(t.ymCalls()).map(c => c[2].theme), ["dark", "light"]);
});

test("no matchMedia: counter still works, no theme, no crash", () => {
  const t = load({ consent: true, noMatchMedia: true });
  const calls = t.ymCalls();
  assert.equal(calls[0][1], "init");
  assert.equal(params(calls).length, 0);
});

test("counter is not duplicated: theme tracking lives inside the once-only loadMetrika", () => {
  assert.equal((CONSENT_JS.match(/"init"/g) || []).length, 1);
  const load = CONSENT_JS.slice(CONSENT_JS.indexOf("function loadMetrika"), CONSENT_JS.indexOf("function trackTheme"));
  assert.match(load, /__headinspectMetrikaLoaded/);
  assert.match(load, /trackTheme\(\)/);
});
