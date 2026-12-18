import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("默认继承，单剧偏好可保存并恢复全局", async ({ page }) => {
  await installMobileFixtures(page);
  const updates: Array<Record<string, unknown>> = [];
  const sub = { id: "sub-1", title: "将夜", kind: "tv", tmdbId: 42, season: 1,
    startEpisode: 1, enabled: true, episodes: [], tasks: [], activeTaskCount: 0,
    resolution: null, quality: null, preferredSource: null,
  };
  await page.route("**/api/v1/subscriptions/sub-1", route => {
    if (route.request().method() === "PUT") {
      updates.push(route.request().postDataJSON());
      Object.assign(sub, updates.at(-1));
      return route.fulfill({ json: { status: "ok" } });
    }
    return route.fulfill({ json: sub });
  });
  await page.goto("/subscriptions/sub-1");
  await page.getByText("订阅设置与资源状态", { exact: true }).click();
  await expect(page.getByLabel("分辨率", { exact: true })).toBeHidden();
  await page.getByText("高级选源偏好", { exact: true }).click();
  const source = page.getByRole("combobox", { name: "来源", exact: true });
  await expect(source).toHaveValue("");
  await source.selectOption("rss");
  await page.getByRole("combobox", { name: "分辨率", exact: true }).selectOption("1080p");
  await page.getByRole("checkbox", { name: "HDR", exact: true }).check();
  await page.getByRole("button", { name: "保存偏好" }).click();
  await expect(page.getByText("已保存选源偏好，下次匹配时生效")).toBeVisible();
  expect(updates).toEqual([{ preferredSource: "rss", resolution: "1080p", quality: "HDR" }]);
  await source.selectOption("");
  await page.getByRole("combobox", { name: "分辨率", exact: true }).selectOption("");
  await page.getByRole("checkbox", { name: "HDR", exact: true }).uncheck();
  await page.getByRole("button", { name: "保存偏好" }).click();
  await expect.poll(() => updates.at(-1)).toEqual({ preferredSource: null, resolution: null, quality: null });
});

test("重复异常折叠，同一集只显示一个决策，自动等待没有决策按钮", async ({ page }) => {
  await installMobileFixtures(page);
  const gap = (episode: number, waiting = false) => ({
    subscriptionId: "sub-1", title: "将夜", season: 1, episode, taskId: `task-${episode}`,
    group: waiting ? "processing" : "review", requiresDecision: !waiting,
    decisionLabel: waiting ? null : "核对原转存文件",
    reason: waiting ? "等待自动核对资源链接" : "原转存文件缺少证据",
    canSearch: false, nextSearchAt: null, searches: [],
  });
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 3, searchable: 0, inventoryBlocked: 0, items: [gap(1), gap(2), gap(3, true)],
    counts: { all: 3, review: 2, processing: 1, unavailable: 0, waiting: 0 },
  } }));
  await page.goto("/subscriptions/gaps");
  await expect(page.getByText("将夜 · 2 集 · 待核对", { exact: true })).toBeVisible();
  await expect(page.getByText("等待自动核对资源链接", { exact: true })).toBeVisible();
  await expect(page.getByRole("article", { name: "将夜 S01E03" }).getByRole("link", { name: "核对原转存文件" })).toHaveCount(0);
  await page.getByText("将夜 · 2 集 · 待核对", { exact: true }).click();
  await expect(page.getByText("原转存文件缺少证据", { exact: true })).toHaveCount(1);
  const first = page.getByRole("article", { name: "将夜 S01E01" });
  await expect(first.getByRole("link", { name: "核对原转存文件" })).toHaveCount(1);
  const target = new URL((await first.getByRole("link", { name: "核对原转存文件" }).getAttribute("href"))!, page.url());
  expect(decodeURIComponent(target.pathname)).toBe("/jobs/media:task-1");
  expect(target.searchParams.get("gapOrigin")).toBe(""); // the unfiltered list is an intentional return scope
});
