"use strict";

// Parent-run isolated browser gate. No live endpoint or existing browser attachment.
// node tests\watch_outputs_browser_accept.cjs <fixture.json> <report.json>
// WATCH_PLAYWRIGHT_MODULE must point to the session-only Playwright installation.
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const {inspect} = require("node:util");

function errorDetails(error) {
  const bounded = value => typeof value === "string" ? value.slice(0, 8000)
    : inspect(value, {depth: 3, maxArrayLength: 20, maxStringLength: 2000}).slice(0, 8000);
  return {
    name: error?.name, message: bounded(error?.message ?? error), code: error?.code,
    stack: error?.stack?.slice(0, 12000), actual: bounded(error?.actual),
    expected: bounded(error?.expected), operator: error?.operator,
  };
}

async function withReport(reportPath, execute) {
  const absolute = path.resolve(reportPath);
  fs.mkdirSync(path.dirname(absolute), {recursive: true});
  const fd = fs.openSync(absolute, "wx");
  const state = {
    report: {schema_version: "watch-output-browser-acceptance-v2", passed: false,
      phase: "initialization", started_at: new Date().toISOString(), report_path: absolute},
    browser: null, page: null,
  };
  let failure, persisted = false;
  try {
    await execute(state);
    state.report.passed = true;
  } catch (error) {
    failure = error;
    state.report.failure = errorDetails(error);
    if (state.page) {
      try {
        state.report.page_diagnostics = await state.page.evaluate(() => ({
          url: location.href,
          request_status: document.getElementById("outputs-request-status")?.textContent,
          detail_status: document.getElementById("outputs-detail-status")?.textContent,
          detail_headings: [...document.querySelectorAll("#outputs-detail h4")].map(node => node.textContent),
          detail_text: document.getElementById("outputs-detail")?.textContent.slice(0, 16000),
          panel_hidden: document.getElementById("outputs-panel")?.hidden,
          document_width: document.documentElement.scrollWidth,
          viewport_width: document.documentElement.clientWidth,
        }));
      } catch (diagnosticError) {
        state.report.diagnostics_error = errorDetails(diagnosticError);
      }
    }
  } finally {
    if (state.browser) {
      try { await state.browser.close(); }
      catch (error) {
        state.report.cleanup_error = errorDetails(error);
        state.report.failure ||= errorDetails(error);
        failure ||= error;
        state.report.passed = false;
      }
    }
    state.report.completed_at = new Date().toISOString();
    try {
      fs.writeFileSync(fd, JSON.stringify(state.report, null, 2) + "\n", "utf8");
      fs.fsyncSync(fd);
      persisted = true;
    } catch (error) {
      console.error("Could not persist browser gate report:", error);
      failure ||= error;
    } finally { fs.closeSync(fd); }
  }
  if (failure) {
    if (persisted) console.error(`Failed browser gate report retained at ${absolute}`);
    throw failure;
  }
  console.log(JSON.stringify(state.report));
  return state.report;
}

async function main() {
  const [fixturePath, reportPath] = process.argv.slice(2);
  assert.ok(reportPath, "Provide fixture JSON and a NEW exclusive report JSON path; existing reports are never overwritten.");
  return withReport(reportPath, async state => {
    assert.ok(fixturePath, "Provide an explicit fixture JSON path.");
    assert.ok(process.env.WATCH_PLAYWRIGHT_MODULE, "Set WATCH_PLAYWRIGHT_MODULE to the existing session Playwright module.");
    const {chromium} = require(process.env.WATCH_PLAYWRIGHT_MODULE);
    const fixtureBytes = fs.readFileSync(fixturePath);
    const fixture = JSON.parse(fixtureBytes.toString("utf8"));
    const root = path.resolve(__dirname, "..");
    const requests = [], errors = [], dialogs = [], routeErrors = [];
    Object.assign(state.report, {
      fixture_path: path.resolve(fixturePath),
      fixture_sha256: createHash("sha256").update(fixtureBytes).digest("hex"),
      script_sha256: createHash("sha256").update(fs.readFileSync(__filename)).digest("hex"),
      requests, page_errors: errors, dialogs, route_errors: routeErrors,
    });
    let views = fixture.views, assessmentPages = {};
    const first = views.cases.data.cases[0];
    assert.ok(first, "Positive facade fixture must include a case.");
    assert.ok(fixture.escaping_views, "Regenerate browser-fixture.json: the source-preserving escaping response fixture is required.");
    state.report.phase = "browser-launch";
    const browser = state.browser = await chromium.launch({channel: "msedge", headless: true});
    const context = await browser.newContext({
      viewport: {width: 375, height: 812}, colorScheme: "dark", reducedMotion: "reduce",
    });
    const page = state.page = await context.newPage();
    page.setDefaultTimeout(15000);
    page.on("pageerror", error => errors.push(error.message));
    page.on("dialog", async dialog => { dialogs.push(dialog.message()); await dialog.dismiss(); });
    await context.route("**/*", async route => {
      try {
        const url = new URL(route.request().url());
        assert.equal(url.origin, "http://outputs-fixture.local", "External/live requests are prohibited.");
        assert.equal(route.request().method(), "GET", "Fixture gate prohibits all mutation requests.");
        if (url.pathname === "/watch") return await route.fulfill({contentType: "text/html", body: fixture.html});
        if (url.pathname.startsWith("/static/")) {
          const file = path.basename(url.pathname);
          assert.ok(/^watch(?:-[a-z]+)?\.(?:css|js)$/.test(file), `Unexpected static asset: ${file}`);
          return await route.fulfill({
            contentType: file.endsWith(".css") ? "text/css" : "application/javascript",
            body: fs.readFileSync(path.join(root, "agentic_itops", "review", "static", file)),
          });
        }
        requests.push(url.pathname + url.search);
        if (url.pathname === "/api/watch") return await route.fulfill({json: fixture.collection});
        assert.ok(url.pathname.startsWith("/api/watch/outputs"), `Unexpected API route: ${url.pathname}`);
        assert.equal(url.searchParams.get("watch_id") || "midstream-observations-v1", fixture.watch_id, "Output request must retain exact scope.");
        const operation = url.pathname.split("/").at(-1);
        const key = operation === "outputs" ? "status" : operation;
        const assessmentAfter = url.searchParams.get("assessment_after");
        if (key === "read_case" && assessmentAfter) {
          assert.equal(url.searchParams.get("limit"), "4", "Manual assessment paging must remain bounded to four.");
          assert.ok(assessmentPages[assessmentAfter], `Missing actual facade assessment page: ${assessmentAfter}`);
          return await route.fulfill({json: assessmentPages[assessmentAfter]});
        }
        assert.ok(views[key], `Fixture does not contain operation ${key}`);
        return await route.fulfill({json: views[key]});
      } catch (error) {
        routeErrors.push({url: route.request().url(), ...errorDetails(error)});
        try { await route.abort("failed"); }
        catch (abortError) { routeErrors.push(errorDetails(abortError)); }
      }
    });
    const base = `http://outputs-fixture.local/watch?watch_id=${encodeURIComponent(fixture.watch_id)}&scoutTheme=dark`;
    const waitList = () => page.locator("#outputs-request-status").filter({hasText: "Retained case view refreshed"}).waitFor();
    const waitCase = () => page.locator("#outputs-detail-status").filter({hasText: "Retained case loaded"}).waitFor();
    state.report.phase = "initial-case-list";
    await page.goto(base);
    await waitList();
    assert.equal(requests.filter(url => url.startsWith("/api/watch/outputs")).length, 2, "Initial output view must request only status and bounded cases.");
    const card = page.locator(`.output-case[data-case-id="${first.case_id}"]`);
    assert.equal(await card.count(), 1, `Expected exactly one stable case card for ${first.case_id}.`);
    for (const label of ["Numerical condition (current view)", "AI assessment state", "Delivery state", "Human case state"]) {
      assert.ok((await card.textContent()).includes(label), `Missing independent case state label: ${label}`);
    }
    state.report.phase = "material-detail-and-mobile";
    await card.getByRole("button", {name: "Read case timeline", exact: true}).click();
    await waitCase();
    const detail = page.locator("#outputs-detail");
    assert.ok((await detail.textContent()).includes(first.latest_revision.projection.source.snapshot_id), "Material detail must retain exact historical snapshot identity.");
    assert.ok((await detail.textContent()).includes(first.latest_revision.projection.source.revision_id), "Material detail must retain exact historical numerical revision identity.");
    await detail.locator("details").evaluateAll(nodes => nodes.forEach(node => { node.open = true; }));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 375, "Expanded evidence must scroll within wrappers, not overflow the 375px document.");
    state.report.phase = "notification-preview";
    await detail.getByRole("button", {name: "Read notification previews", exact: true}).click();
    await page.locator("#outputs-detail-status").filter({hasText: "Historical notification previews loaded"}).waitFor();
    assert.match(await detail.textContent(), /not sent/i, "Preview detail must explicitly deny delivery.");
    assert.ok(!(await page.locator("#outputs").getByRole("button").allTextContents()).some(name => /^(send|acknowledge|close case|retry)/i.test(name)), "Read-only output UI must not expose mutation controls.");
    const preview = views.notification_previews.data.previews[0];
    if (preview) {
      assert.ok((await detail.textContent()).includes(preview.subject), "Preview subject must appear as literal text.");
      assert.ok((await detail.textContent()).includes(preview.case_revision_id), "Preview must retain its material revision binding.");
    }
    const countBeforeRefresh = await page.locator(".output-case").count();
    if (fixture.no_op_views) {
      state.report.phase = "no-op-latest-receipt";
      views = fixture.no_op_views;
      await page.getByRole("button", {name: "Refresh cases", exact: true}).click();
      await waitList();
      assert.equal(await card.count(), 1, "A newer no-op receipt must not duplicate the stable case.");
      await card.getByRole("button", {name: "Read case timeline", exact: true}).click();
      await waitCase();
      const head = views.read_case.data.case;
      assert.notEqual(head.projection.source.snapshot_id, head.latest_revision.projection.source.snapshot_id, "No-op fixture must contain a genuinely newer observed snapshot.");
      assert.ok((await detail.textContent()).includes(head.projection.source.snapshot_id), "Latest receipt identity must remain visible after a semantic no-op.");
      assert.ok((await detail.textContent()).includes(head.latest_revision.projection.source.snapshot_id), "Immutable material source identity must remain visible after a semantic no-op.");
      assert.ok((await detail.textContent()).includes("Latest observed receipt — separate from material history"), "Receipt and material source must be explicitly distinguished.");
    }
    state.report.phase = "material-update";
    if (fixture.changed_views) views = fixture.changed_views;
    await page.getByRole("button", {name: "Refresh cases", exact: true}).click();
    await waitList();
    assert.equal(await page.locator(".output-case").count(), countBeforeRefresh, "Material updates must replace, not append, case cards.");
    assert.equal(await card.count(), 1, "Material updates must keep the same stable case card.");
    const newest = views.cases.data.cases.find(item => item.case_id === first.case_id);
    assert.ok((await card.textContent()).includes(`Revision ${newest.sequence}`), "The stable case card must display its new material sequence.");

    state.report.phase = "case-query-deep-link";
    await page.goto(`${base}&case_id=${first.case_id}#outputs`);
    await waitCase();
    assert.ok((await page.locator("#outputs-detail").textContent()).includes(first.case_id), "Deep link must load the exact requested case.");
    assert.equal(await page.locator("#outputs-panel").isVisible(), true, "Valid query deep link must open case detail.");

    state.report.phase = "escaping-source-bound-preview";
    const unsafe = "<img src=x onerror=alert(1)>";
    const canonicalCase = structuredClone(views.read_case.data.case);
    assert.deepEqual(fixture.escaping_views.read_case.data.case, canonicalCase, "Escaping fixture must not alter bound case/entity/source identities.");
    views = fixture.escaping_views;
    const detailReadsBefore = requests.filter(url => url.includes("/read_case?")).length;
    // Navigating to the same fragment-bearing URL can be same-document navigation.
    await page.reload();
    await waitCase();
    assert.equal(requests.filter(url => url.includes("/read_case?")).length, detailReadsBefore + 1,
      "The escaping probe must make a fresh detail read, not match the prior document's success status.");
    const entity = canonicalCase.projection.entity;
    assert.equal(await detail.locator("h4").first().textContent(), `${entity.entity_id} · ${entity.location_id}`,
      "The escaping probe must preserve the canonical evidence-bound entity heading.");
    await detail.getByRole("button", {name: "Read notification previews", exact: true}).click();
    await page.locator("#outputs-detail-status").filter({hasText: "Historical notification previews loaded"}).waitFor();
    const previewCard = detail.locator("article.evidence-card").first();
    assert.equal(await previewCard.locator("h4").textContent(), unsafe, "Untrusted preview subject must render the exact attack string as literal text.");
    assert.equal(await previewCard.locator("p").first().textContent(), unsafe, "Untrusted preview body must render the exact attack string as literal text.");
    assert.equal(await page.locator("#outputs img").count(), 0, "Literal preview text must never create an IMG element.");
    const safeLink = new URL(await previewCard.getByRole("link", {name: "Open exact stable case"}).getAttribute("href"), page.url());
    assert.equal(safeLink.origin, new URL(page.url()).origin, "Constructed case link must remain same-origin.");
    assert.equal(safeLink.pathname, "/watch", "Source-supplied javascript: deep links must never be used.");
    assert.equal(safeLink.hash, "#outputs", "Constructed case link must target the read-only outputs panel.");
    assert.equal(safeLink.searchParams.get("case_id"), canonicalCase.case_id, "Constructed link must preserve the bound stable case.");
    assert.equal(safeLink.searchParams.get("watch_id"), fixture.watch_id, "Constructed link must preserve the selected scope.");
    assert.ok(fixture.assessment_scenarios?.length, "Regenerate fixture: real delayed-assessment facade scenarios are required.");
    assert.ok(fixture.assessment_scenarios.some(item => item.views.read_case.data.assessment_next),
      "Real facade fixture must include a bounded manual assessment paging scenario; single-page checks are insufficient.");
    for (const scenario of fixture.assessment_scenarios) {
      state.report.phase = `historical-assessments-${scenario.name}`;
      views = scenario.views;
      assessmentPages = scenario.pages || {};
      const current = views.read_case.data.case;
      const caseUrl = `${base}&case_id=${current.case_id}#outputs`;
      if (page.url() === caseUrl) await page.reload();
      else await page.goto(caseUrl);
      await waitCase();
      const history = page.locator("#outputs-assessments");
      const contributions = views.read_case.data.assessment_history;
      assert.ok(contributions.length, `${scenario.name}: positive scenario needs real retained contributions.`);
      if (scenario.expect_delayed !== false) {
        assert.ok(contributions.some(item => item.source.sequence < current.projection.source.sequence),
          `${scenario.name}: delayed fixture must retain an assessment from an older numerical receipt.`);
      }
      assert.equal(await history.locator(".historical-assessment").count(), contributions.length, `${scenario.name}: render only the returned bounded history.`);
      assert.ok((await history.textContent()).includes("Historical as of"), `${scenario.name}: original as-of authority must be explicit.`);
      for (const contribution of contributions) {
        const card = history.locator(`[data-review-id="${contribution.review_id}"]`);
        assert.ok((await card.textContent()).includes(contribution.source.snapshot_id), `${scenario.name}: original M2 snapshot must be retained.`);
        assert.ok((await card.textContent()).includes(contribution.source.revision_id), `${scenario.name}: original M2 revision must be retained.`);
        assert.ok((await card.textContent()).includes(`Original numerical revision ${contribution.source.sequence}`), `${scenario.name}: show the original numerical ordinal, not the current head's ordinal.`);
      }
      await history.locator("details").evaluateAll(nodes => nodes.forEach(node => { node.open = true; }));
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 375, `${scenario.name}: expanded historical evidence must remain mobile-safe.`);
      if (scenario.expected_literal) {
        assert.equal(await history.locator(".historical-assessment").first().locator("li").last().textContent(),
          scenario.expected_literal, "Historical model interpretation must remain exact literal text.");
        assert.equal(await history.locator("img").count(), 0, "Historical interpretation must not create executable markup.");
      }
      const next = views.read_case.data.assessment_next;
      if (next) {
        const currentStateText = await detail.locator("dl").first().textContent();
        const reads = requests.filter(url => url.includes("/read_case?")).length;
        await history.getByRole("button", {name: "Read older historical assessments", exact: true}).click();
        await page.locator("#outputs-assessments-status").filter({hasText: "Historical assessment page loaded"}).waitFor();
        assert.equal(requests.filter(url => url.includes("/read_case?")).length, reads + 1, "Manual paging must make exactly one bounded read.");
        const returned = assessmentPages[next].data.assessment_history;
        assert.equal(await history.locator(".historical-assessment").count(), returned.length, "Assessment pages replace rather than grow an unbounded list.");
        for (const item of returned) assert.equal(await history.locator(`[data-review-id="${item.review_id}"]`).count(), 1, "Paged contributions retain exact review identities.");
        assert.ok((await detail.textContent()).includes(current.projection.source.snapshot_id), "History paging must preserve the displayed current numerical receipt.");
        assert.ok((await detail.textContent()).includes(current.latest_revision.projection.source.snapshot_id), "History paging must preserve the displayed material source.");
        assert.equal(await detail.locator("dl").first().textContent(), currentStateText, "History paging must not relabel current AI/freshness states.");
      }
    }
    assert.deepEqual(dialogs, [], "Untrusted text must not execute alert or other browser dialogs.");
    assert.deepEqual(errors, [], "Browser page errors must fail acceptance.");
    assert.deepEqual(routeErrors, [], "Unexpected requests or fixture routing errors must fail acceptance.");
    const report = {
      passed: true, fixture_source: fixture.fixture_source, watch_id: fixture.watch_id,
      numerical_and_ai_and_delivery_and_human_separate: true, stable_case_retained_on_refresh: true,
      latest_noop_receipt_separate_from_material_history: Boolean(fixture.no_op_views),
      deep_link: true, preview_only: true, mobile_width: 375, escaped_untrusted_text: true,
      historical_assessment_scenarios: fixture.assessment_scenarios.map(item => item.name),
      source: "local route fixtures; not live authorization, model or delivery acceptance",
      output_get_requests: requests.filter(url => url.startsWith("/api/watch/outputs")).length,
    };
    Object.assign(state.report, report, {phase: "complete"});
  });
}
module.exports = {withReport, errorDetails};
if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1; });
