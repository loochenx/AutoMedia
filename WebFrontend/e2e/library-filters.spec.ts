import { expect, test } from "@playwright/test";

test("全部类型展示电影和剧集，切换筛选不留下空类型或隐藏状态", async ({ page }) => {
  const items = [
    { id: "movie-1", title: "测试电影", kind: "movie", productionYear: 2026, status: "complete" },
    { id: "tv-1", title: "测试剧集", kind: "tv", productionYear: 2026, status: "partial", presentEpisodeCount: 2 },
  ];
  const requests: URL[] = [];
  await page.route("**/api/v1/**", async route => {
    const url = new URL(route.request().url());
    let body: unknown = {};
    if (url.pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (url.pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (url.pathname === "/api/v1/library/options") body = [];
    else if (url.pathname === "/api/v1/library") {
      requests.push(url);
      const selected = items.filter(item =>
        (!url.searchParams.has("kind") || item.kind === url.searchParams.get("kind")) &&
        (!url.searchParams.has("status") || item.status === url.searchParams.get("status")));
      body = { items: selected, total: selected.length, nextCursor: null };
    }
    await route.fulfill({ json: body });
  });
  await page.goto("/library?status=partial");
  await expect(page.getByText("测试电影", { exact: true })).toBeVisible();
  await expect(page.getByText("测试剧集", { exact: true })).toBeVisible();
  expect(requests[0].searchParams.has("status")).toBe(false);
  await page.getByRole("button", { name: "剧集", exact: true }).click();
  await expect(page.getByText("测试电影", { exact: true })).toHaveCount(0);
  await expect(page.getByText("测试剧集", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "全部类型", exact: true }).click();
  await expect(page.getByText("测试电影", { exact: true })).toBeVisible();
  await expect(page.getByText("测试剧集", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "电影", exact: true }).click();
  await expect(page.getByText("测试剧集", { exact: true })).toHaveCount(0);
  await expect(page.getByText("测试电影", { exact: true })).toBeVisible();
  expect(requests.every(url => url.searchParams.get("kind") !== "")).toBe(true);
});
