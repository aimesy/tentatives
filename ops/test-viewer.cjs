// Local browser regression tests. Requires Playwright and a browser engine.
// All responses, including the county indexes, are in-memory test fixtures.
const playwright = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const site = path.resolve(__dirname, "../site");
const origin = "http://localhost/";
const manifest = [
  { slug: "alpha", label: "Alpha UFC", code: "A" },
  { slug: "beta", label: "Beta", code: "B" },
];
const records = Object.fromEntries(manifest.map(({ slug }, k) => [slug, Array.from({ length: 120 }, (_, i) => ({
  county: slug,
  ruling_id: (10000 * k + i + 1).toString(16).padStart(32, "0"),
  case_title: "Court example " + i,
  case_number: "EX-" + (100 + i),
  dept: "12", hearing_date: "2026-06-01", ruling_index: i || 1,
  judge_name: i % 2 ? "Robin Lake" : "",
  outcome: "other", body_text: "An opening line.",
}))]));
const target = records.alpha[1];
const notice = records.beta[110], published = records.beta[111];
notice.status = "pending";
notice.case_number = published.case_number;
records.beta[113].case_number = notice.case_number;
records.beta[113].status = "no_tentative";
records.beta[112].case_number = notice.case_number;
records.beta[112].dept = "9";
const retired = { ruling_id: "a".repeat(32), hearing_date: "2026-04-01", dept: "5", ruling_index: 2 };
records.alpha[2].former_links = [retired];
records.alpha[3].former_links = [retired];
records.alpha[4].former_links = [{ ...retired, ruling_id: "b".repeat(32), ruling_index: 3 }];
records.alpha[4].index_reference = { case_number: "24CV100001", page: 2, reason: "different" };
target.page_start = 3;
records.alpha.push({ ...target, page_start: 6, ingest_ts: "2026-06-02" });
const link = "?counties=alpha&r=" + target.ruling_id;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

async function test(browser) {
  const page = await browser.newPage({ viewport: { width: 375, height: 800 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  const texts = [];
  let failManifest = true, failCounty = true, failText = true;
  const visible = (sel) => page.waitForSelector(sel, { state: "visible" });
  const ready = () => page.waitForFunction(() => document.querySelector("#results-wrap").getAttribute("aria-busy") === "false");
  const go = async (query) => {
    await page.goto(origin + query);
    await ready();
  };
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/*", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.hostname !== "localhost") return route.abort();
    if (url.pathname === "/counties.json") {
      if (failManifest) return route.fulfill({ status: 503 });
      return route.fulfill({ json: manifest });
    }
    const index = /^\/data\/(\w+)\/summary\.json$/.exec(url.pathname);
    if (index) {
      if (req.method() === "HEAD") return route.fulfill({ body: "" });
      if (failCounty) return route.fulfill({ status: 404 });
      if (index[1] === "alpha") await sleep(250);
      return route.fulfill({ json: records[index[1]] });
    }
    const text = /\/ruling-text\/\w+\/(\w+)\.json$/.exec(url.pathname);
    if (text) {
      texts.push(text[1]);
      if (failText) return route.fulfill({ status: 503 });
      const row = Object.values(records).flat().find((r) => r.ruling_id === text[1]);
      return route.fulfill({ json: { ...row, full_text: "Complete " + row.case_number } });
    }
    const name = url.pathname === "/" ? "index.html" : path.basename(url.pathname);
    const file = path.join(site, name);
    return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404 });
  });

  await page.goto(origin + link);
  await visible("#loading-retry");
  failManifest = false;
  await page.click("#loading-retry");
  await visible("#county-load-retry");
  assert.match(await page.innerText("#county-load-label"), /404/);
  assert.ok(page.url().includes(target.ruling_id));
  assert.equal(texts.length, 0);
  failCounty = false;
  await page.click("#county-load-retry");
  await visible("#modal-full button");
  failText = false;
  await page.click("#modal-full button");
  await visible("#overlay.open");
  await page.waitForFunction(() => document.querySelector("#modal-full").textContent === "Complete EX-101");
  assert.deepEqual(texts, [target.ruling_id, target.ruling_id]);
  assert.match(await page.innerText("#modal-meta"), /p\.3, p\.6/);
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector("#overlay.open") && !new URL(location.href).searchParams.has("r"));

  await go("?counties=all&rows=50&page=4");
  assert.equal(await page.innerText("#page-info"), "page 4 / 5");
  assert.equal(await page.locator(".rec-main").count(), 50);
  assert.equal(texts.length, 2);
  await page.locator(".judge-link").first().click();
  assert.match(await page.innerText("#result-count"), /120 of 240/);
  assert.equal(await page.locator(".judge-link").first().getAttribute("aria-pressed"), "true");
  await page.locator(".judge-link").first().press("Enter");
  assert.equal(await page.locator(".judge-link").first().getAttribute("aria-pressed"), "false");
  assert.equal(await page.locator("#overlay.open").count(), 0);
  assert.equal(texts.length, 2);
  await page.click('[data-filter-col="judge"]');
  await page.click('[data-value="Robin Lake"] .cf-only');
  assert.match(await page.innerText("#result-count"), /120 of 240/);
  await page.fill("#q", "rob?n**l*ke");
  await page.waitForFunction(() => new URL(location.href).searchParams.has("q"));
  assert.match(await page.innerText("#result-count"), /120 of 240/);
  await page.click("#reset");
  await page.click('[data-filter-col="judge"]');
  await page.click('[data-value=""] .cf-only');
  await go(new URL(page.url()).search);
  assert.match(await page.innerText("#result-count"), /120 of 240/);

  for (const previous of [retired.ruling_id, "A-260401-D5-2", "A-260401-D5-2-aaaaaaaa"]) {
    await go("?counties=alpha&r=" + previous);
    assert.equal(await page.locator("#link-choices button").count(), 2);
    assert.match(await page.innerText("#link-detail"), /earlier calendar/);
  }
  await go("?counties=alpha&r=" + "b".repeat(32));
  assert.equal(await page.locator("#link-choices button").count(), 1);
  assert.match(await page.innerText("#link-detail"), /part of this ruling/);
  await go("?r=A-260601-D12-1");
  assert.equal(await page.locator("#link-choices button").count(), 2);
  assert.equal(texts.length, 2);
  await page.locator("#link-choices button").last().click();
  await visible("#overlay.open");
  assert.equal(await page.locator("#modal-share").getAttribute("data-id"), target.ruling_id);
  await page.waitForFunction(() => document.querySelector("#modal-full").textContent === "Complete EX-101");
  const short = await page.textContent("#modal-id");
  assert.notEqual(short, "A-260601-D12-1");
  await go("?r=" + encodeURIComponent(short));
  await visible("#overlay.open");
  assert.equal(await page.locator("#modal-share").getAttribute("data-id"), target.ruling_id);
  await page.waitForFunction(() => document.querySelector("#modal-full").textContent === "Complete EX-101");

  await go("?counties=alpha&r=missing");
  await visible("#link-message");
  assert.equal(await page.locator("#overlay.open").count(), 0);
  await go("?counties=beta&r=" + notice.ruling_id);
  await visible("#overlay.open");
  assert.match(await page.innerText("#stats"), /118 published · 1 no tentative · 1 pending/);
  const match = page.locator("#modal-previous-versions [data-hearing-record]");
  assert.equal(await match.count(), 1);
  assert.equal(await match.getAttribute("data-hearing-record"), published.ruling_id);
  await match.click();
  await page.waitForFunction((rid) => new URL(location.href).searchParams.get("r") === rid, published.ruling_id);
  await page.waitForFunction(() => document.querySelector("#modal-full").textContent === "Complete EX-211");
  assert.equal(await page.locator(".hearing-links").count(), 0);
  const before = texts.length;
  await go("?counties=all&view=dossier&r=" + target.ruling_id);
  await page.waitForFunction(() => document.querySelector("#modal-full").textContent === "Complete EX-101");
  assert.deepEqual(texts.slice(before), [target.ruling_id]);

  await go("?counties=alpha&view=table");
  await page.locator(".rec-main .case-title-link").first().click();
  await visible("#case-overlay.open");
  assert.equal(await page.locator("#case-history-list .ch-row").count(), 1);
  await page.keyboard.press("Escape");
  await page.click("#dl-btn");
  await page.click("#counties-none");
  await visible("#directory");
  assert.equal(await page.locator("#county-links a").count(), manifest.length);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.locator("#county-links a").last().click();
  await visible("#results-body .rec-main");
  assert.equal(await page.locator(".rec-main .col-county").first().textContent(), "Beta");
  await page.click("#browse-counties");
  await visible("#directory");
  await page.locator("#q").fill("Alpha UFC");
  await visible("#county-links a.county-match");
  assert.equal(await page.locator("#county-links .county-match").getAttribute("href"),
    "?counties=alpha&q=Alpha+UFC");
  await go("?counties=alpha-ufc&q=Alpha+UFC");
  await visible("#results-body .rec-main");
  assert.equal(await page.locator(".rec-main .col-county").first().textContent(), "Alpha UFC");
  assert.match(await page.innerText("#result-count"), /120 rulings/);
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const browser = await playwright[process.env.BROWSER || "chromium"].launch({
    executablePath: process.env.BROWSER_PATH || undefined,
    headless: process.env.HEADED !== "1",
  });
  try {
    await test(browser);
    console.log("Viewer browser checks passed.");
  } finally {
    await browser.close();
  }
})().catch((err) => { console.error(err); process.exitCode = 1; });
