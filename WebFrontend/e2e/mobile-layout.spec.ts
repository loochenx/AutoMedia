import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [320, 390, 430, 768, 1024, 1440]) {
  test(`${width}px 的核心页面与触控区域`, async ({ page }, testInfo) => {
    const state = await installMobileFixtures(page);
    await page.setViewportSize({ width, height: width >= 768 ? 900 : 844 });
    for (const [name, path] of [
      ["home", "/dashboard"], ["subscriptions", "/subscriptions"], ["add", "/subscriptions/add"],
      ["confirm", "/subscriptions/tmdb/tv/271016?discover=1&q=九门"], ["manage", "/manage"], ["config", "/config?tab=network"],
      ["subscription", "/subscriptions/sub-1"], ["library", "/library"], ["resources", "/resources"],
      ["media-detail", "/library/media-1"], ["resource-detail", "/resources/res-1"], ["jobs", "/jobs"], ["job-detail", "/jobs/job:mobile-1"],
      ["maintenance", "/maintenance"], ["assets", "/maintenance/assets"], ["import", "/maintenance/temp-import"], ["import-history", "/maintenance/temp-import/history/history-1"],
      ["config-directory", "/config"], ...["115", "player", "pansou", "telegram", "channels", "bot", "paths", "resources", "retention"].map(tab => [`config-${tab}`, `/config?tab=${tab}`]),
    ]) {
      await page.goto(path);
      await expect(page.locator(".page-header h1")).toBeVisible();
      const overflow = await page.evaluate(() => ({ width: innerWidth, scroll: document.documentElement.scrollWidth }));
      expect(overflow.scroll, `${name} ${width}px 页面横向溢出`).toBeLessThanOrEqual(overflow.width);
      if (width < 768) {
        await expect(page.getByRole("navigation", { name: "底部导航" })).toBeVisible();
        expect(await page.locator(".mobile-nav a").allTextContents()).toEqual(["首页", "订阅", "媒体库", "任务", "管理"]);
      }
      for (const button of await page.locator("button:visible").all()) {
        const box = await button.boundingBox();
        expect(box?.height || 0, `${name}: ${await button.getAttribute("aria-label") || await button.innerText()} 高度`).toBeGreaterThanOrEqual(44);
        expect(box?.width || 0, `${name}: 控件宽度`).toBeGreaterThanOrEqual(44);
      }
      const undersized = await page.locator('input:not([type="checkbox"]):not([type="radio"]), select, textarea').evaluateAll(fields => fields.filter(field => field.getClientRects().length && parseFloat(getComputedStyle(field).fontSize) < 16).length);
      expect(undersized, `${name} 输入框字号`).toBe(0);
      if (["home", "subscriptions", "add", "confirm", "manage", "config", "subscription", "maintenance", "import"].includes(name)) await page.screenshot({ path: testInfo.outputPath(`${width}-${name}.png`), fullPage: true });
    }
    state.longTitles = true;
    await page.goto("/subscriptions/sub-1");
    await expect(page.getByRole("heading", { level: 1 })).toContainText("这是一部标题很长的剧集");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.screenshot({ path: testInfo.outputPath(`${width}-long-title.png`), fullPage: true });
    await page.route("**/api/v1/auth/session", route => route.fulfill({ contentType: "application/json", body: JSON.stringify({ authenticated: false }) }));
    await page.goto("/dashboard");
    await expect(page.getByRole("heading", { name: "MediaAuto", exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.screenshot({ path: testInfo.outputPath(`${width}-login.png`), fullPage: true });
  });
}
