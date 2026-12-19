import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("从筛选后第二页返回获取记录，保留搜索、状态、页码与原批次焦点", async ({ page }) => {
  await installMobileFixtures(page);
  const compact = (page.viewportSize()?.width ?? 1440) < 768;
  if (compact) await page.setViewportSize({ width: 320, height: 640 });
  const requests: Array<{ query: string; state: string; offset: string }> = [];
  const mutations: string[] = [];
  page.on("request", request => { if (request.method() !== "GET" && request.url().includes("/api/v1/")) mutations.push(request.url()); });
  await page.route("**/api/v1/storage/resources?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const scope = {
      query: params.get("query") || "",
      state: params.get("state") || "",
      offset: params.get("offset") || "",
    };
    requests.push(scope);
    return route.fulfill({ json: { total: 78, items: [{
      id: scope.offset === "50" ? "batch-scope" : "other",
      path: scope.offset === "50" ? "/fixture/特别合集第二页" : "/fixture/第一页",
      state: "completed", files: 1, delivered: 1,
    }] } });
  });
  await page.route("**/api/v1/transfers/batch-scope", route => route.fulfill({ json: {
    state: "completed", summary: { files: 1, subscriptionDelivered: 1 }, items: [],
  } }));
  await page.goto("/resources/transfers");
  const search = page.getByRole("searchbox", { name: "文件或目录" });
  await search.fill("特别合集");
  await expect.poll(() => requests.some(r => r.query === "特别合集" && r.offset === "0")).toBe(true);
  await expect(page.getByRole("button", { name: /更多筛选/ })).toHaveCount(0);
  await page.getByRole("combobox", { name: "状态" }).selectOption("completed");
  const pager = page.getByRole("navigation", { name: "获取记录分页" });
  await pager.getByRole("button", { name: "下一页", exact: true }).click();
  await expect(pager).toContainText("第 2 / 2 页");
  const item = page.getByRole("listitem").filter({ hasText: "特别合集第二页" });
  const open = item.getByRole("link", { name: "查看批次详情" });
  await expect(open).toHaveAccessibleDescription(/特别合集第二页/);
  const original = new URL(page.url());
  if (compact) {
    const title = await item.locator("strong").boundingBox();
    if (!title) throw new Error("批次标题不可见");
    await page.mouse.click(title.x + 8, title.y + 8);
  } else {
    await open.click();
  }
  await expect(page.getByRole("heading", { name: "获取批次详情" })).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(original.href);
  await expect(search).toHaveValue("特别合集");
  // Browser Back already worked before the fix; exercise the on-page link after a hard reload instead.
  await open.click();
  await page.reload();
  const back = page.getByRole("link", { name: "返回获取记录" });
  const box = await back.boundingBox();
  expect(box?.height).toBeGreaterThanOrEqual(44);
  expect(box?.width).toBeLessThan(160);
  await back.click();
  await expect(page).toHaveURL(original.href);
  await expect(search).toHaveValue("特别合集");
  await expect(pager).toContainText("第 2 / 2 页");
  await expect(open).toBeFocused();
  expect(requests).toContainEqual({ query: "特别合集", state: "completed", offset: "50" });
  expect(mutations).toEqual([]);
  await page.goto("/resources/transfers/batch-scope?returnTo=//example.test/&entry=unrelated&offset=999999&state=invalid");
  await expect(back).toHaveAttribute("href", "/resources/transfers");
  await back.click();
  await expect(search).toHaveValue("");
  await expect(pager).toContainText("第 1 / 2 页");
});

test("长来源列表中复制失败与手动补救留在点击行和视口，跨来源清除旧反馈", async ({ page }) => {
  await installMobileFixtures(page);
  await page.setViewportSize({ width: 390, height: 844 });
  const magnet = "magnet:?xt=urn:btih:" + "0123456789abcdef0123456789abcdef01234567";
  const tracker = "ONLY_FIXTURE_TRACKER";
  const share = "https://example.test/s/fifteen?pwd=DUMMY_15";
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      writeText: async () => { throw new DOMException("blocked", "NotAllowedError"); },
    } });
    document.execCommand = () => false;
  });
  await page.route("**/api/v1/resources/copy-long-list", route => route.fulfill({ json: {
    id: "copy-long-list", title: "合成剧资源", displayName: "合成剧资源",
    structuredKind: "movie", linkState: "unchecked", validationEvents: [], transferType: "share",
    shareURL: "https://example.test/s/top", origins: Array.from({ length: 16 }, (_, i) => ({
      id: "origin-" + (i + 1), sourceName: "合成来源 " + (i + 1), title: "较长来源资料样例用于滚动确认",
      transferType: i === 15 ? "magnet" : "share",
      shareURL: i === 15 ? magnet + "&tr=" + encodeURIComponent("https://example.test/" + tracker)
        : i === 14 ? share : "https://example.test/s/mock" + i,
    })),
  } }));
  await page.goto("/resources/copy-long-list");
  await page.getByRole("tab", { name: "全部来源 16" }).click();
  const row = (id: number) => page.getByRole("article").filter({ has: page.getByText("合成来源 " + id, { exact: true }) });
  const last = row(16);
  const lastCopy = last.getByRole("button", { name: "复制链接", exact: true });
  await lastCopy.scrollIntoViewIfNeeded();
  await lastCopy.click();
  const status = last.getByRole("status").filter({ hasText: "剪贴板不可用" });
  const fallback = last.getByRole("button", { name: "手动复制链接", exact: true });
  await expect(status).toBeInViewport();
  await expect(fallback).toBeInViewport();
  await expect(status).toHaveAttribute("aria-live", "polite");
  await expect(page.getByRole("button", { name: "手动复制链接", exact: true })).toHaveCount(1);
  await expect(page.getByRole("textbox", { name: "链接" })).toHaveCount(0);
  await expect(page.getByRole("main")).not.toContainText(tracker);
  await fallback.focus();
  await fallback.press("Enter");
  const dialog = page.getByRole("dialog", { name: "手动复制链接" });
  await expect(dialog.getByRole("textbox", { name: "链接" })).toHaveValue(magnet);
  await expect(dialog).toContainText(/不含追踪器/);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(fallback).toBeFocused();
  const other = row(15);
  await other.getByRole("button", { name: "复制链接", exact: true }).click();
  await expect(fallback).toHaveCount(0);
  await other.getByRole("button", { name: "手动复制链接", exact: true }).click();
  await expect(dialog.getByRole("textbox", { name: "链接" })).toHaveValue(share);
  await dialog.getByRole("button", { name: "关闭" }).click();
  await expect(other.getByRole("button", { name: "手动复制链接", exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("真实剪贴板分别复制页首与来源完整地址，并只在各自位置给出成功回馈", async ({ page, context, baseURL, browserName }) => {
  test.skip(browserName !== "chromium", "原生剪贴板授权由 Chromium 验证；其他浏览器仍跑双授权拒绝与手动复制路径");
  await installMobileFixtures(page);
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: baseURL });
  const mainAddress = "https://example.test/s/top?pwd=FIXTURE_TOP";
  const sourceAddress = "https://example.test/s/origin?pwd=FIXTURE_ORIGIN";
  await page.route("**/api/v1/resources/native-copy", route => route.fulfill({ json: {
    id: "native-copy", title: "原生剪贴板验证", displayName: "原生剪贴板验证",
    structuredKind: "movie", linkState: "unchecked", validationEvents: [], transferType: "share",
    shareURL: mainAddress, origins: [{ id: "one", sourceName: "验证来源", title: "仅测试", shareURL: sourceAddress,
      transferType: "share", accessCode: "FIXTURE_ORIGIN" }],
  } }));
  await page.goto("/resources/native-copy");
  try {
    await page.evaluate(() => navigator.clipboard.writeText("sentinel"));
    const top = page.getByRole("button", { name: "复制链接", exact: true });
    const height = (await top.boundingBox())?.height;
    await top.click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(mainAddress);
    await expect(page.getByRole("status").filter({ hasText: "已复制" })).toBeVisible();
    await page.getByRole("tab", { name: "全部来源 1" }).click();
    const row = page.getByRole("article").filter({ hasText: "验证来源" });
    const copy = row.getByRole("button", { name: "复制链接", exact: true });
    expect((await copy.boundingBox())?.height).toBe(height);
    await copy.click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(sourceAddress);
    await expect(row.getByRole("status").filter({ hasText: "已复制" })).toBeVisible();
    await expect(page.getByRole("status").filter({ hasText: "已复制" })).toHaveCount(1);
    const persisted = await page.evaluate(() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage), document.cookie]));
    expect(persisted).not.toContain("FIXTURE_TOP");
    expect(persisted).not.toContain("FIXTURE_ORIGIN");
  } finally {
    await page.evaluate(() => navigator.clipboard.writeText(""));
  }
});

test("空页回到第一页保留条件，清除筛选只需一次操作", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/storage/resources?*", route => route.fulfill({ json: { items: [], total: 0 } }));
  for (const view of ["files", "transfers", "recycle"]) {
    await page.goto("/resources/" + view + "?query=长街&offset=50");
    await page.getByRole("button", { name: "返回第一页" }).click();
    await expect(page.getByRole("searchbox")).toHaveValue("长街");
    await page.getByRole("button", { name: "清除筛选" }).click();
    await expect(page.getByRole("searchbox")).toHaveValue("");
    await expect(page).toHaveURL(new RegExp("/resources/" + view + "$"));
  }
});

test("清空搜索后保留筛选和输入焦点", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/resources?query=长街&provider=telegram");
  await page.getByRole("button", { name: "清空搜索" }).click();
  await expect(page.getByRole("searchbox")).toBeFocused();
  await expect(page).toHaveURL(/resources\?provider=telegram$/);
  await page.getByRole("button", { name: "移除筛选：Telegram" }).click();
  await expect(page).toHaveURL(/resources$/);
});
