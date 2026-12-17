import { expect, test } from "@playwright/test";
import { requestIdV4, serveLanHttp } from "./lanHttp";
import { installMobileFixtures } from "./mobileFixtures";

test("局域网 HTTP 可预览洗版，未核验前不能替换或下载", async ({ page, baseURL }) => {
  const gotoLan = await serveLanHttp(page, baseURL);
  await installMobileFixtures(page);
  const commands: Array<{ method: string; path: string; body: unknown }> = [];
  await page.route("**/api/v1/upgrade-*/**", async route => {
    if (route.request().method() === "GET") return route.fallback();
    const req = route.request();
    commands.push({ method: req.method(), path: new URL(req.url()).pathname, body: req.postDataJSON() });
    return route.fulfill({ status: 409, json: { detail: "测试中不允许写入" } });
  });
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "asset-a", path: "电影/测试电影/版本.strm", ownership: "system",
    identity: { kind: "movie", tmdb_id: 13, season: null },
  }] }));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs", async route => {
    const req = route.request();
    commands.push({ method: req.method(), path: new URL(req.url()).pathname, body: req.postDataJSON() });
    return route.fulfill({ json: { id: "preview-a", version: 1 } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-a", route => route.fulfill({ json: {
    id: "preview-a", version: 1, writesEnabled: false, state: "preview", rule_id: null,
    items: [{ id: "item-a", path: "版本.strm", candidate: "候选.mkv", file_id: "candidate-a",
      version_id: "version-a", reason: "upgrade", state: "review", stale: 0 }],
  } }));
  await gotoLan("/library/upgrades");
  expect(await page.evaluate(() => typeof crypto.randomUUID)).toBe("undefined");
  await page.getByLabel("作品").selectOption("movie-13");
  await page.getByRole("button", { name: "预览洗版" }).click();
  await expect(page.getByText("当前仅可核对候选，替换已暂停。")).toBeVisible();
  await expect(page.getByText("候选.mkv")).toBeVisible();
  await expect(page.getByRole("button", { name: "确认洗版" })).toHaveCount(0);
  expect(commands).toEqual([{
    method: "POST", path: "/api/v1/upgrade-runs",
    body: expect.objectContaining({ version: 0, operationId: expect.stringMatching(requestIdV4),
      policy: expect.objectContaining({ tmdbId: 13, autoAcquire: false }) }),
  }]);
});
