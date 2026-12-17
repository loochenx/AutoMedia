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

test("个人旧文件的备选版本必须单独确认才会授权洗版", async ({ page }) => {
  await installMobileFixtures(page);
  const permissions: unknown[] = [];
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "asset-a", path: "电影/测试电影/在库.strm", ownership: "user",
    identity: { kind: "movie", tmdb_id: 13, season: null },
  }] }));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/upgrade-runs", route => route.fulfill({ json: { id: "preview-user", version: 1 } }));
  await page.route("**/api/v1/upgrade-runs/preview-user", route => route.fulfill({ json: {
    id: "preview-user", version: 1, writesEnabled: true, state: "preview", rule_id: null,
    items: [{ id: "item-user", path: "在库.strm", candidate: "推荐.mkv", file_id: "recommended",
      version_id: "version-user", reason: "upgrade", state: "review", stale: 0,
      current: { path: "在库.strm", size: 100000000, specs: { resolution: 1080 }, ownership: "user" },
      options: [
        { fileId: "recommended", path: "推荐.mkv", size: 200000000, specs: { resolution: 2160 }, reason: "upgrade", selectable: true },
        { fileId: "alternative", path: "备选.mkv", size: 190000000, specs: { resolution: 2160 }, reason: "upgrade", selectable: true },
      ] }],
  } }));
  await page.route("**/api/v1/upgrade-runs/preview-user/items/item-user/catalog-candidates", route => {
    expect(route.request().method()).toBe("GET");
    return route.fulfill({ json: { items: [{
      title: "目录候选 2160p", source: "模拟来源", specs: { resolution: 2160 }, reason: "upgrade",
    }] } });
  });
  await page.route("**/api/v1/upgrade-runs/preview-user/confirm", route => {
    permissions.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { id: "preview-user", version: 2 } });
  });
  await page.goto("/library/upgrades");
  await page.getByLabel("作品").selectOption("movie-13");
  await page.getByRole("button", { name: "预览洗版" }).click();
  await page.getByText("对比当前版本和 2 个候选").click();
  await expect(page.getByText(/规格来自文件名，尚未核验视频轨道/)).toBeVisible();
  await page.getByText("查看资源库候选").click();
  await expect(page.getByText(/目录候选 2160p · 模拟来源/)).toBeVisible();
  expect(permissions).toEqual([]);
  await page.getByLabel("选择候选版本").selectOption("alternative");
  await expect(page.getByRole("button", { name: "确认洗版", exact: true })).toHaveCount(0);
  await page.getByLabel("允许替换播放入口，保留我提供的旧文件").check();
  expect(permissions).toEqual([]);
  await page.getByRole("button", { name: "确认洗版", exact: true }).click();
  await page.getByRole("dialog", { name: "确认洗版" }).getByRole("button", { name: "确认", exact: true }).click();
  await expect.poll(() => permissions).toEqual([{
    version: 1,
    operationId: expect.stringMatching(requestIdV4),
    items: [{ id: "item-user", fileId: "alternative", versionId: "version-user", confirmOwned: true }],
  }]);
});
