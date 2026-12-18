import { expect, test } from "@playwright/test";
import { writeFile } from "node:fs/promises";
import { cases, exampleLink, fixedReply, inspect, measure } from "../bench/core-copy/fixture.mjs";
import { installMobileFixtures } from "./mobileFixtures";

test("七条用户路径的同态常驻说明清单（不提交外部业务操作）", async ({ page, baseURL }, testInfo) => {
  test.setTimeout(60_000);
  if (!baseURL) throw new Error("Core copy tests require a local Playwright baseURL.");
  const appOrigin = new URL(baseURL).origin;
  if (new URL(appOrigin).hostname !== "127.0.0.1") throw new Error("Core copy tests require a loopback Playwright baseURL.");
  const baseline = process.env.CORE_COPY_SIDE === "baseline";
  const failures: string[] = [];
  const inventory = [];
  await page.route("**/*", async route => {
    if (new URL(route.request().url()).origin === appOrigin) return route.continue();
    failures.push("非本地访问 " + new URL(route.request().url()).origin);
    await route.abort();
  });
  await installMobileFixtures(page);
  await page.route("**/api/v1/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const data = fixedReply(url, req.method());
    if (data !== undefined) return route.fulfill({json:data});
    if (req.method() === "GET") return route.fallback();
    failures.push("未批准的测试写入 " + req.method() + " " + url.pathname);
    return route.abort();
  });
  page.on("response", response => {
    if (new URL(response.url()).pathname.startsWith("/api/") && response.status() >= 400) {
      failures.push("夹具未覆盖 " + new URL(response.url()).pathname + " " + response.status());
    }
  });
  for (const sample of cases) {
    if (baseline && sample.newOnly) continue;
    await test.step(sample.label, async () => {
      const url = baseline ? sample.baseUrl || sample.url : sample.url;
      await page.goto(url);
      const root = page.locator(sample.dialog ? "dialog[open][aria-label='批量补集']" : "main");
      for (const text of [...(baseline && sample.baseOpen ? [sample.baseOpen] : []), ...(sample.open || [])]) {
        await root.getByText(text,{exact:true}).click();
      }
      if (sample.preview) {
        await root.getByLabel("消息原文").fill(exampleLink);
        await root.getByLabel(/比对 将夜/).check();
        await root.getByRole("button",{name:"看看能补什么"}).click();
      }
      if (sample.readySelector) {
        await expect(root.locator(sample.readySelector)).toHaveCount(1);
      } else {
        await expect(root.getByText(sample.ready!).first()).toBeVisible();
      }
      if (sample.aux) await expect(root.getByText(sample.aux).first()).toBeVisible();
      await expect(root.getByText("正在加载…",{exact:true})).toHaveCount(0);
      const raw = await root.evaluate(inspect,true);
      inventory.push({key:sample.key,label:sample.label,url,newOnly:sample.newOnly ?? false,...measure(sample.key,raw)});
      expect(failures).toEqual([]);
    });
  }
  const path = testInfo.outputPath("core-copy-"+testInfo.project.name+".json");
  await writeFile(path,JSON.stringify({source:baseline?"baseline":"candidate",commit:process.env.CORE_COPY_SHA??null,
    project:testInfo.project.name,viewport:page.viewportSize(),inventory,failures},null,2));
  await testInfo.attach("core-copy.json",{path,contentType:"application/json"});
});
