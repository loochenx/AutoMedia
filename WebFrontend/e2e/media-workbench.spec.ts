import { expect, test } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

test("登录保持详情深链接，根路径默认打开媒体库", async ({ page }) => {
  const state = await installMobileFixtures(page);
  state.showcase = true;
  let signedIn = false;
  await page.route("**/api/v1/auth/session", route => route.fulfill({ json: { authenticated: signedIn, csrfToken: signedIn ? "fixture" : null } }));
  await page.route("**/api/v1/auth/login", async route => {
    expect(route.request().postDataJSON()).toEqual({ username: "automedia", password: "fixture-password" });
    signedIn = true;
    await route.fulfill({ json: { authenticated: true, csrfToken: "fixture" } });
  });

  await page.goto("/subscriptions/sub-1?ep=all");
  await page.getByLabel("用户名", { exact: true }).fill("automedia");
  await page.getByLabel("密码", { exact: true }).fill("fixture-password");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "将夜" })).toBeVisible();
  await expect(page).toHaveURL(/\/subscriptions\/sub-1\?ep=all$/);
  await page.goto("/");
  await expect(page).toHaveURL(/\/library$/);
  await expect(page.getByRole("heading", { level: 1, name: "媒体库" })).toBeVisible();
  await expect(page.getByRole("region", { name: "媒体列表" }).getByText("繁花", { exact: true })).toBeVisible();
});

test("分页失败保留海报；重试后从详情返回恢复筛选、页数和焦点", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await installMobileFixtures(page);
  const libraryItem = (index: number) => ({ id: `media-${index}`, title: `连续剧 ${index}`, kind: "tv", status: "partial", presentEpisodeCount: 1 });
  let fail = true;
  await page.route(/\/api\/v1\/library\?/, route => {
    const next = new URL(route.request().url()).searchParams.has("cursor");
    if (next && fail) return route.fulfill({ status: 503, json: { detail: "测试分页暂不可用" } });
    return route.fulfill({ json: { items: next ? [libraryItem(25)] : Array.from({ length: 24 }, (_, i) => libraryItem(i + 1)), nextCursor: next ? null : "page-2", total: 25 } });
  });
  await page.route("**/api/v1/library/media-25", route => route.fulfill({ json: { ...libraryItem(25), episodes: [], overview: "分页中的作品" } }));
  await page.goto("/library?kind=tv");
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(page.getByRole("alert")).toContainText("下一页加载失败");
  const wall = page.getByRole("region", { name: "媒体列表" });
  await expect(wall.getByRole("button")).toHaveCount(24);
  fail = false;
  await page.getByRole("button", { name: "重试加载" }).click();
  const card = wall.getByRole("button", { name: /连续剧 25/ });
  await card.scrollIntoViewIfNeeded();
  const before = await page.evaluate(() => window.scrollY);
  await card.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { level: 1, name: "连续剧 25" })).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
  await page.goBack();
  await expect(page).toHaveURL(/\/library\?kind=tv$/);
  await expect(wall.getByRole("button")).toHaveCount(25);
  await expect(card).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(before - 16);
});

test("手机媒体筛选一次应用两项；Esc 恢复焦点，中文只提交组词结果", async ({ page }) => {
  test.skip(page.viewportSize()!.width >= 768, "手机筛选面板场景");
  await installMobileFixtures(page);
  await page.route("**/api/v1/library/options", route => route.fulfill({ json: [{ libraryId: "drama", libraryName: "华语剧集", itemCount: 12 }] }));
  await page.goto("/library?kind=tv");
  const trigger = page.getByRole("button", { name: /更多筛选/ });
  const sheet = page.getByRole("dialog", { name: "筛选", exact: true });
  await trigger.click();
  await sheet.getByRole("combobox", { name: "媒体分类" }).selectOption("drama");
  await sheet.getByRole("group", { name: "追剧状态" }).getByRole("button", { name: "缺集", exact: true }).click();
  await sheet.getByRole("button", { name: "查看结果" }).click();
  await expect(page).toHaveURL(/libraryId=drama&status=partial/);
  const applied = page.getByRole("group", { name: "已生效的筛选" });
  await expect(applied.getByRole("button")).toHaveCount(2);
  await trigger.click();
  await page.keyboard.press("Escape");
  await expect(sheet).toHaveCount(0);
  await expect(trigger).toBeFocused();

  const search = page.getByRole("searchbox", { name: "搜索标题" });
  await search.focus();
  await search.dispatchEvent("compositionstart");
  await search.fill("fanhua");
  expect(new URL(page.url()).searchParams.has("query")).toBe(false);
  await search.fill("繁花");
  await search.dispatchEvent("compositionend", { data: "繁花" });
  await expect.poll(() => new URL(page.url()).searchParams.get("query")).toBe("繁花");
  await expect(applied.getByRole("button")).toHaveCount(2);
});

test("订阅在宽屏页头和手机概况后都只有一个操作入口，取消不发送归档请求", async ({ page }) => {
  await installMobileFixtures(page);
  let archives = 0;
  await page.route("**/api/v1/subscriptions/sub-1", route => {
    if (route.request().method() === "DELETE") {
      expect(route.request().headers()["x-csrf-token"]).toBe("mobile-e2e");
      archives++;
      return route.fulfill({ json: { ok: true } });
    }
    return route.fulfill({ json: { ...existingSubscription, archivedAt: archives ? "2026-11-10T12:00:00Z" : null } });
  });
  await page.goto("/subscriptions/sub-1");
  const menu = page.getByRole("main").getByRole("button", { name: "更多操作", exact: true });
  await expect(menu).toHaveCount(1);
  const compact = await page.evaluate(() => matchMedia("(max-width: 767px)").matches);
  const headerMenu = page.locator(".page-header").getByRole("button", { name: "更多操作", exact: true });
  await expect(headerMenu).toHaveCount(compact ? 0 : 1);
  if (compact) {
    const overview = await page.getByRole("region", { name: "订阅概况" }).boundingBox();
    const action = await menu.boundingBox();
    expect(overview).not.toBeNull();
    expect(action).not.toBeNull();
    expect(action!.y).toBeGreaterThanOrEqual(overview!.y + overview!.height);
  }
  const openArchive = async () => {
    await menu.click();
    await page.getByRole("menuitem", { name: "归档" }).click();
  };
  const confirmation = page.getByRole("dialog", { name: "归档订阅" });
  await openArchive();
  await confirmation.getByRole("button", { name: "取消", exact: true }).click();
  await expect(confirmation).toHaveCount(0);
  expect(archives).toBe(0);
  await openArchive();
  await confirmation.getByRole("button", { name: "归档", exact: true }).click();
  await expect(page.getByRole("region", { name: "订阅概况" }).getByText("已归档")).toBeVisible();
  expect(archives).toBe(1);
});

test("配置保存清除草稿，离开时不再提示放弃修改", async ({ page }) => {
  const state = await installMobileFixtures(page);
  await page.goto("/config?tab=network");
  await page.getByLabel("HTTP 代理", { exact: true }).fill("http://127.0.0.1:7890");
  await page.getByRole("button", { name: "保存设置" }).click();
  await expect.poll(() => state.settingsBodies).toEqual([{ httpProxy: "http://127.0.0.1:7890" }]);
  await expect(page.getByText("设置已生效", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "保存设置" })).toBeDisabled();
  await page.getByRole("navigation", { name: "系统分区" }).getByRole("link", { name: "状态", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "系统状态" })).toBeVisible();
  await expect(page.getByRole("dialog", { name: "有尚未保存的修改" })).toHaveCount(0);
});
