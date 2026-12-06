import test from "node:test";
import assert from "node:assert/strict";
import { buildSandbox, loadCommon, makeEl } from "./helpers.mjs";

// F1: anti-bot stub notice (HI.renderAntibotNotice via renderScopeNotice /
// renderPartialNotice, which every results page already calls).

const setup = () => loadCommon(buildSandbox());
const byClass = (card, cls) => card.children.filter(c => c.className.includes(cls));

test("antibot_stub_suspected shows a prominent notice on top, status stays completed", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderPartialNotice(card, { status: "completed", antibot_stub_suspected: true, antibot_stub_signal: "cloudflare" });
  const b = byClass(card, "hi-antibot-banner");
  assert.equal(b.length, 1);
  assert.match(b[0].innerHTML, /антибот-заглушку/);
  assert.match(b[0].innerHTML, /недостоверны/);
  assert.match(b[0].innerHTML, /Cloudflare/);
  assert.equal(card.children[0], b[0], "must be the top-most banner");
});

test("provider wording per signal, with a safe fallback", () => {
  const HI = setup();
  for (const [signal, re] of [["ddos-guard", /DDoS-Guard/], ["js-challenge", /JavaScript-проверка/],
                              ["identical", /одинаковая почти пустая/], ["???", /страница проверки браузера/]]) {
    const card = makeEl("div");
    HI.renderAntibotNotice(card, { antibot_stub_suspected: true, antibot_stub_signal: signal });
    assert.match(byClass(card, "hi-antibot-banner")[0].innerHTML, re, signal);
  }
});

test("F7 is suppressed when a stub is suspected; single-page notice is kept below it", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed", antibot_stub_suspected: true, antibot_stub_signal: "js-challenge",
                                sitemap_not_found: true, robots_found: true });
  assert.equal(byClass(card, "hi-scope-banner").length, 0, "no 'карта сайта не найдена' next to a stub");
  assert.equal(byClass(card, "hi-antibot-banner").length, 1);

  const card2 = makeEl("div");
  HI.renderScopeNotice(card2, { antibot_stub_suspected: true, single_page: true, normalized_url: "https://s.ru/" });
  assert.equal(card2.children.length, 2);
  assert.ok(card2.children[0].className.includes("hi-antibot-banner"));
  assert.ok(card2.children[1].className.includes("hi-scope-banner"));
});

test("no notice without the flag, with an old backend, and none left over from a previous job", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed" });
  assert.equal(byClass(card, "hi-antibot-banner").length, 0);
  HI.renderScopeNotice(card, { antibot_stub_suspected: true, antibot_stub_signal: "cloudflare" });
  HI.renderScopeNotice(card, { antibot_stub_suspected: true, antibot_stub_signal: "cloudflare" });
  assert.equal(byClass(card, "hi-antibot-banner").length, 1, "must not accumulate");
  HI.renderScopeNotice(card, { status: "completed", antibot_stub_suspected: false });
  assert.equal(byClass(card, "hi-antibot-banner").length, 0, "must not leak into the next job");
  HI.renderScopeNotice(card, null);
});

test("the signal value is never injected as HTML", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderAntibotNotice(card, { antibot_stub_suspected: true, antibot_stub_signal: "<img src=x onerror=alert(1)>" });
  assert.doesNotMatch(card.children[0].innerHTML, /<img/);
});
