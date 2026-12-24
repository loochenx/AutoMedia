// Launched by the Python integration test, never pointed at NAS. No mocked API.
import { chromium, expect } from "@playwright/test";
import { writeFileSync } from "node:fs";
import assert from "node:assert/strict";

const [origin, root, marker] = process.argv.slice(2);
assert.equal(new URL(origin).hostname, "127.0.0.1");
const browser = await chromium.launch();
const mediaPath=`/library/asset:${root}:tv:987654`;
const paths = ["/subscriptions", "/subscriptions/alias-series", mediaPath, mediaPath+"/wash?season=1&washPreview=1"];
try {
  const scenes = await Promise.all(paths.map(async (path, i) => {
    const context = await browser.newContext({ viewport: { width: i === 1 ? 390 : 1440, height: 900 } });
    await context.route("**/*", route => new URL(route.request().url()).origin === origin
      ? route.continue() : route.abort());
    const login = await context.request.post(origin + "/api/v1/auth/login", {data: {
      username: process.env.AUTOMEDIA_ADMIN_USERNAME, password: process.env.AUTOMEDIA_ADMIN_PASSWORD
    }});
    assert.equal(login.status(), 200);
    const page = await context.newPage(), times = [];
    const apiPath=i===3?mediaPath:path;
    let navigations = 0, writes = 0, washReads = 0;
    const responses = [];
    page.on("response", async response => {
      const url = decodeURIComponent(new URL(response.url()).pathname);
      if (url === "/api/v1" + apiPath && response.request().method() === "GET") responses.push(await response.json());
    });
    page.on("request", req => {
      const url = decodeURIComponent(new URL(req.url()).pathname);
      if (url === "/api/v1" + apiPath && req.method() === "GET") times.push(Date.now());
      if (req.isNavigationRequest()) navigations++;
      if (url === "/api/v1/wash/workspace" && req.method() === "POST") washReads++;
      else if (url.startsWith("/api/") && req.method() !== "GET") writes++;
    });
    await page.goto(origin+path);
    await expect(page.getByText(/正在核对剧集编号/).first()).toBeVisible({ timeout: 10000 });
    if (i === 0) await expect(page.getByText(/上次已入库 1\/6/)).toBeVisible();
    if (i === 1) await expect(page.locator(".subscription-counts")).toContainText("上次缺少5 集");
    if (i === 2) {
      await expect(page.getByRole("heading", {name: "沧元图", exact: true})).toBeVisible();
      await expect(page.getByText("上次核对：库中 2 集")).toBeVisible();
      assert.equal(await page.getByRole("button", {name: "重新刮削"}).count(), 0);
    }
    if (i===3) {
      await expect(page.getByRole("heading",{name:"沧元图",exact:true})).toBeVisible();
      await expect(page.getByRole("combobox",{name:"目标版本"})).toHaveCount(0);
      assert.equal(washReads,0);
    }
    return {page, path, i, times, responses, result: () => ({navigations,writes,washReads})};
  }));
  writeFileSync(marker, "ready\n", {flag:"wx"});
  await Promise.all(scenes.map(async ({page,path,i,times,responses,result}) => {
    await expect(page.getByText(/正在核对剧集编号/).first()).toHaveCount(0, {timeout: 25000});
    if (i === 0) await expect(page.getByText(/目标已入库 1\/6/)).toBeVisible();
    if (i === 1) {
      await expect(page.locator(".subscription-counts")).toContainText("缺少5 集");
      await expect(page.locator(".subscription-counts")).not.toContainText("上次");
    }
    if (i === 2) {
      await expect(page.getByRole("heading", {name: "沧元图", exact: true})).toBeVisible();
      await expect(page.getByRole("heading", {name:"每集状态"})).toBeVisible();
      assert.equal(responses[0].previousPresentCount, 2);
      assert.equal(responses.at(-1).presentEpisodeCount, 2);
      assert.equal(responses[0].id, responses.at(-1).id);
      assert.equal(responses[0].title, responses.at(-1).title);
    }
    if (i===3) {
      await expect(page.getByRole("combobox",{name:"目标版本"})).toBeVisible();
      await expect(page.getByRole("combobox",{name:"洗版范围"})).toHaveValue("1");
      await expect(page.getByText(/已入库/).first()).toBeVisible();
      assert.equal(responses[0].previousPresentCount,2);
      assert.equal(responses.at(-1).tmdbId,229192);
      assert(result().washReads >= 1,"current canonical detail must resume the read-only workspace");
      await expect(page.getByRole("button",{name:/确认获取|确认换用/})).toHaveCount(0);
    } else assert.equal(result().washReads,0);
    assert(times.length >= 2, "expected data re-fetch");
    assert.equal(result().navigations,1);
    assert.equal(result().writes,0);
    console.log(JSON.stringify({path, readCount:times.length, intervalMs:times[1]-times[0], ...result()}));
  }));
} finally { await browser.close(); }
