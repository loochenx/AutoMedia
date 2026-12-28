import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [320, 390, 430, 1024, 1440]) {
  test(`导航图标与计数在 ${width}px 下独立可辨`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 844 });
    await installMobileFixtures(page);
    await page.goto("/resources");
    if (width === 1440) await page.getByRole("button", { name: "收起侧栏" }).click();
    const mobile = width < 768;
    const nav = page.getByRole("navigation", { name: mobile ? "底部导航" : "主导航" });
    const links = nav.getByRole("link");
    await expect(links).toHaveCount(5);
    const tasks = nav.getByRole("link", { name: "任务", exact: true });
    const icon = tasks.locator("svg");
    const count = tasks.locator(".task-follow-count");
    await expect(icon).toBeVisible();
    await expect(count).toHaveText("1");
    const iconBox = (await icon.boundingBox())!;
    const badge = (await count.boundingBox())!;
    const tab = (await tasks.boundingBox())!;
    expect(badge.x).toBeGreaterThan(iconBox.x + iconBox.width / 2);
    expect(badge.y + badge.height).toBeLessThanOrEqual(iconBox.y + iconBox.height / 2);
    expect(badge.x + badge.width).toBeLessThanOrEqual(tab.x + tab.width);
    if (mobile) {
      const boxes = await links.evaluateAll(nodes => nodes.map(el => ({ left: el.getBoundingClientRect().left, width: el.getBoundingClientRect().width, right: el.getBoundingClientRect().right })));
      expect(Math.abs(boxes[0].left - (width - boxes[4].right))).toBeLessThan(1);
      expect(Math.max(...boxes.map(b => b.width)) - Math.min(...boxes.map(b => b.width))).toBeLessThan(1);
      expect(badge.y + badge.height).toBeLessThan((await tasks.locator(".nav-label").boundingBox())!.y);
      info.attachments.push({name:"tab-geometry", contentType:"application/json", body: Buffer.from(JSON.stringify(boxes))});
    }
    await nav.screenshot({ path: info.outputPath(`nav-${width}.png`) });
    // Enlarge spacing and switch direction; the dot follows the icon, not the button.
    await page.addStyleTag({content: ".notify-bell { direction: rtl; padding-inline: 30px !important; font-size: 22px; }"});
    const bell = page.locator(".bell-icon svg");
    const dot = page.locator(".bell-dot");
    await expect(dot).toBeVisible();
    const bellBox = (await bell.boundingBox())!;
    const dotBox = (await dot.boundingBox())!;
    expect(dotBox.x - bellBox.x).toBeCloseTo(-2, 0);
    expect(dotBox.y - bellBox.y).toBeCloseTo(-2, 0);
  });
}
