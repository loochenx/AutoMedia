import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [320, 390, 1440]) {
  test(`${width}px：长标题任务的更多操作不折行或遮挡，展开后可继续操作`, async ({ page }, info) => {
    await installMobileFixtures(page);
    await page.setViewportSize({ width, height: 844 });
    await page.route(/\/api\/v1\/jobs\/media(?::|%3a)shadcn-layout$/i, route => route.fulfill({ json: {
      id: "media:shadcn-layout", domainTaskId: "shadcn-layout",
      subscriptionId: "sub-1", title: "这是一个非常长的合成影视作品任务名称 S02E108 Episode 108",
      season: 2, episode: 108, kind: "media_pipeline", state: "waiting_resource",
      pipelineState: "waiting_resource", canSearchGap: true, canCancel: true,
      events: [], children: [], relatedTasks: [],
    } }));
    const writes: string[] = [];
    page.on("request", request => {
      if (request.url().includes("/api/v1/") && request.method() !== "GET") writes.push(request.method());
    });
    await page.goto("/jobs/media%3Ashadcn-layout");
    await expect(page.getByRole("heading", { name: /非常长的合成影视作品任务名称/ })).toBeVisible();
    const actions = page.getByRole("group", { name: "下一步操作" });
    const summary = actions.locator("summary").filter({ hasText: "更多操作" });
    await expect(actions.getByRole("button", { name: "补搜本集" })).toBeVisible();
    await expect(summary).toBeVisible();

    const assertAligned = async () => {
      const layout = await summary.evaluate(node => {
        const range = document.createRange();
        range.selectNodeContents(node);
        const textRects = [...range.getClientRects()];
        const main = node.closest("main")!.getBoundingClientRect();
        const bounds = node.getBoundingClientRect();
        return {
          lines: new Set(textRects.map(r => Math.round(r.top))).size,
          hitHeight: bounds.height, hitWidth: bounds.width,
          inside: bounds.right <= main.right + 1 && bounds.left >= main.left - 1,
          horizontalOverflow: document.documentElement.scrollWidth - innerWidth,
        };
      });
      expect(layout.lines).toBe(1);
      expect(layout.inside).toBe(true);
      expect(layout.horizontalOverflow).toBeLessThanOrEqual(0);
      expect(layout.hitHeight).toBeGreaterThanOrEqual(44);
      expect(layout.hitWidth).toBeGreaterThanOrEqual(44);
    };

    await assertAligned();
    await summary.focus();
    await page.keyboard.press("Enter");
    await expect(summary.locator("..")).toHaveAttribute("open", "");
    await expect(actions.getByRole("button", { name: "安全取消" })).toBeVisible();
    await expect(actions.getByRole("link", { name: "查看订阅" })).toBeVisible();
    await assertAligned();
    await page.screenshot({ path: info.outputPath(`job-more-actions-${width}.png`), fullPage: true });
    // Toggle by keyboard again without changing or submitting the real task.
    await summary.focus();
    await page.keyboard.press("Space");
    await expect(actions.getByRole("button", { name: "安全取消" })).toBeHidden();
    await expect(summary).toBeFocused();
    expect(writes).toEqual([]);
  });
}
