import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [320, 390, 1440]) {
  test(`${width}px：重试和安全取消直接显示，打开确认不移动按钮，放弃不写入`, async ({ page }, info) => {
    await installMobileFixtures(page);
    await page.setViewportSize({ width, height: 844 });
    const title = "这是一个非常长的合成维护任务名称 S02E108 Episode 108";
    await page.route(/\/api\/v1\/jobs\/media(?::|%3a)layout-sample$/i, route => route.fulfill({ json: {
      id: "media:layout-sample", domainTaskId: "layout-sample", title, kind: "media_pipeline", state: "failed", canRetry: true, canCancel: true,
      events: [], children: [], relatedTasks: [],
    } }));
    const writes: string[] = [];
    page.on("request", req => { if (req.url().includes("/api/v1/") && req.method() !== "GET") writes.push(req.method()); });
    await page.goto("/jobs/media%3Alayout-sample");
    const actions = page.getByRole("group", { name: "下一步操作" });
    const retry = actions.getByRole("button", { name: "重试", exact: true });
    const cancel = actions.getByRole("button", { name: "安全取消" });
    await expect(actions.getByText("更多操作")).toHaveCount(0);
    await expect(retry).toBeVisible();
    await expect(cancel).toBeVisible();
    const before = await cancel.boundingBox();
    const primary = await retry.boundingBox();
    expect(Math.abs(before!.y - primary!.y)).toBeLessThan(2);
    await cancel.focus(); await page.keyboard.press("Space");
    const dialog = page.getByRole("dialog", { name: "取消这项任务？" });
    await expect(dialog).toContainText(title);
    await expect(dialog.getByRole("button", { name: "确认取消任务" })).toBeVisible();
    if (width < 768) {
      const box = await dialog.boundingBox();
      expect(box!.height).toBeLessThan(844 / 2);
      expect(Math.abs(box!.y + box!.height - 844)).toBeLessThan(2);
    }
    await expect(cancel).toBeInViewport();
    const after = await cancel.boundingBox();
    expect(Math.abs(before!.y - after!.y)).toBeLessThan(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    await page.screenshot({ path: info.outputPath(`cancel-preview-${width}.png`) });
    await dialog.getByRole("button", { name: "取消", exact:true }).click();
    await expect(dialog).toHaveCount(0); await expect(cancel).toBeFocused();
    expect(writes).toEqual([]);
  });

  test(`${width}px：缺集六项筛选同排，计数不换行，末项键盘可达且保留选中态`, async ({ page }) => {
    await installMobileFixtures(page); await page.setViewportSize({width, height:844});
    await page.route("**/api/v1/subscriptions/gaps?*", route=>route.fulfill({json:{
      items:[],total:0,counts:{all:2,waiting:1,unavailable:0,review:1,processing:0},outcomes:[],inventoryBlocked:0,
    }}));
    await page.goto("/subscriptions/gaps");
    const group = page.getByRole("group", {name:"按处理进度筛选"});
    const choices = group.getByRole("button");
    await expect(choices).toHaveCount(6); await expect(choices.first()).toHaveAttribute("aria-pressed", "true");
    const metrics = await group.evaluate(node => ({
      rows: new Set(Array.from(node.querySelectorAll("button"), b => Math.round(b.getBoundingClientRect().y))).size,
      sizes: Array.from(node.querySelectorAll("button"), b => [b.offsetWidth, b.offsetHeight]),
      labels: Array.from(node.querySelectorAll("button"), b=>getComputedStyle(b).whiteSpace),
      groupWidth: node.clientWidth, content:node.scrollWidth, page:document.documentElement.scrollWidth, viewport:innerWidth,
    }));
    expect(metrics.rows).toBe(1); expect(metrics.page).toBeLessThanOrEqual(metrics.viewport);
    expect(metrics.sizes.every(([w,h])=>w>=44 && h>=44)).toBe(true);
    expect(metrics.labels.every(s=>s==="nowrap")).toBe(true);
    if (width === 320) expect(metrics.content).toBeGreaterThan(metrics.groupWidth);
    if (width===1440) expect(metrics.groupWidth).toBeLessThan(700);
    await choices.first().focus();
    for(let i=1;i<6;i++) await page.keyboard.press("Tab");
    await expect(choices.last()).toBeFocused(); await expect(choices.last()).toBeInViewport();
    await page.keyboard.press("Enter");
    await expect(choices.last()).toHaveAttribute("aria-pressed", "true");
    await expect(choices.first()).toHaveAttribute("aria-pressed", "false");
  });
}
