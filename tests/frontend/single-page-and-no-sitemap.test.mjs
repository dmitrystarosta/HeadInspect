import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { buildSandbox, loadCommon, makeEl, SITE_DIR } from "./helpers.mjs";

// F6 (single-page check) and F7 ("no sitemap found") notices, rendered by
// HI.renderScopeNotice - and through HI.renderPartialNotice, which every
// results page already calls, so they show on the home page and all modules.

function setup() {
  const sandbox = buildSandbox();
  return loadCommon(sandbox);
}

const scope = card => card.children.filter(c => c.className.includes("hi-scope-banner"));

test("single_page: 'Проверена одна страница' with the checked URL", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed", single_page: true, normalized_url: "https://example.ru/page" });
  const b = scope(card);
  assert.equal(b.length, 1);
  assert.match(b[0].innerHTML, /Проверена одна страница/);
  assert.match(b[0].innerHTML, /https:\/\/example\.ru\/page/);
  assert.match(b[0].innerHTML, /снимите галочку/);
});

test("single_page URL is HTML-escaped", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { single_page: true, normalized_url: "https://e.ru/<img src=x onerror=alert(1)>" });
  assert.doesNotMatch(scope(card)[0].innerHTML, /<img/);
});

test("F7 without robots.txt", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed", sitemap_not_found: true, robots_found: false });
  const html = scope(card)[0].innerHTML;
  assert.match(html, /Карта сайта не найдена/);
  assert.match(html, /robots\.txt не найден/);
  assert.match(html, /не обходит сайт по ссылкам/);
  assert.match(html, /\/sitemap\.xml/);
});

test("F7 with robots.txt that has no Sitemap line", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed", sitemap_not_found: true, robots_found: true });
  const html = scope(card)[0].innerHTML;
  assert.match(html, /robots\.txt найден, но в нём нет строки/);
  assert.match(html, /Sitemap:/);
});

test("no notice for a normal audit, and F7 never shown in single-page mode", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed", single_page: false, sitemap_not_found: false });
  assert.equal(scope(card).length, 0);
  HI.renderScopeNotice(card, { status: "completed", single_page: true, sitemap_not_found: true });
  assert.equal(scope(card).length, 1);
  assert.doesNotMatch(scope(card)[0].innerHTML, /Карта сайта не найдена/);
});

test("old backend without the new fields: no notice, no crash", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { status: "completed" });
  HI.renderScopeNotice(card, null);
  assert.equal(scope(card).length, 0);
});

test("scope notice is cleared between jobs rendered into the same card", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderScopeNotice(card, { sitemap_not_found: true, robots_found: false });
  HI.renderScopeNotice(card, { sitemap_not_found: true, robots_found: true });
  assert.equal(scope(card).length, 1, "must not accumulate");
  HI.renderScopeNotice(card, { status: "completed" });
  assert.equal(scope(card).length, 0, "must not leak into the next job");
});

test("renderPartialNotice also renders the scope notice (all module pages get it)", () => {
  const HI = setup();
  const card = makeEl("div");
  HI.renderPartialNotice(card, { status: "completed", sitemap_not_found: true, robots_found: false });
  assert.equal(scope(card).length, 1);
  assert.equal(card.children.length, 1, "no partial banner for a completed audit");
});

// ---- home page wiring (static checks: the DOM stub does not parse HTML) ----

const html = fs.readFileSync(path.join(SITE_DIR, "index.html"), "utf8");
const homeJs = fs.readFileSync(path.join(SITE_DIR, "home.js"), "utf8");

test("home form has the 'Проверить только эту страницу' checkbox with a hint", () => {
  const form = html.slice(html.indexOf('<form id="home-audit-form"'), html.indexOf("</form>"));
  assert.match(form, /<input id="home-single-page" type="checkbox">/);
  assert.match(form, /Проверить только эту страницу/);
  assert.match(form, /class="single-page-hint"/);
});

test("home.js sends single_page only when the box is checked (old request shape otherwise)", () => {
  assert.match(homeJs, /singlePage \? \{ url: url\.href, single_page: true \} : \{ url: url\.href \}/);
});

test("home.js reflects the job's mode in the heading and the checkbox", () => {
  assert.match(homeJs, /singlePageBox\.checked = singlePage/);
  assert.match(homeJs, /Проверка страницы завершена/);
});

// ---- notice spacing: same gaps around every notice at the top of a card ----

test("notices prepended to a results card get no top margin and a uniform bottom gap", () => {
  const css = fs.readFileSync(path.join(SITE_DIR, "styles.css"), "utf8");
  assert.match(css, /\.results-card > \.issue-box \{ margin: 0 0 16px; \}/);
});
