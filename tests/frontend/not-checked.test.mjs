import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { buildSandbox, loadCommon, makeEl, SITE_DIR } from "./helpers.mjs";

// Task 11: pages a stopped audit never reached are listed in the partial
// notice and mentioned in the summaries - never silently missing.

const partial = card => card.children.find(c => c.className.includes("hi-partial-banner"));

test("partial notice lists the not-reached URLs in a collapsed block, escaped", () => {
  const HI = loadCommon(buildSandbox());
  const card = makeEl("div");
  HI.renderPartialNotice(card, {
    status: "completed_partial",
    partial_reason: "Проверка достигла лимита времени HeadInspect (98 секунд)…",
    not_checked_count: 2,
    not_checked_urls: ["https://s.ru/a", "https://s.ru/<img src=x onerror=alert(1)>"],
  });
  const html = partial(card).innerHTML;
  assert.match(html, /<details class="hi-not-checked"><summary>Не проверено \(не дошла очередь\): 2<\/summary>/);
  assert.match(html, /<li>https:\/\/s\.ru\/a<\/li>/);
  assert.doesNotMatch(html, /<img/);
});

test("no list for a partial audit without not-reached pages, or with an old backend", () => {
  const HI = loadCommon(buildSandbox());
  const card = makeEl("div");
  HI.renderPartialNotice(card, { status: "completed_partial", partial_reason: "Sitemap указан…" });
  assert.doesNotMatch(partial(card).innerHTML, /hi-not-checked/);
});

const homeJs = fs.readFileSync(path.join(SITE_DIR, "home.js"), "utf8");

test("home summary line and module texts mention not-reached pages", () => {
  assert.match(homeJs, /не проверено \(не дошла очередь\): \$\{notReached\}/);
  assert.match(homeJs, /Не проверено \(не дошла очередь\): \$\{notReached\} — итоги только по проверенным страницам\./);
  assert.match(homeJs, /status\?\.not_checked_count/);
});
