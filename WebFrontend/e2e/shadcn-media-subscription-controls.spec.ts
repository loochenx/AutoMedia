import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("媒体详情主操作仍是可用键盘打开的链接，订阅范围继续使用原生表单", async ({ page }) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  page.on("request", request => {
    if (request.method() !== "GET" && request.url().includes("/subscriptions/create-only")) writes.push(request.method());
  });
  await page.route("**/api/v1/library/projection-test", route => route.fulfill({ json: {
    id: "projection-test", title: "组件联调样例", tmdbId: 81019, kind: "tv", subscriptionTracked: false, episodes: [],
  } }));
  await page.route("**/api/v1/discovery/tv/81019", route => route.fulfill({ json: {
    id: 81019, title: "组件联调样例", mediaType: "tv", seasons: [{ season: 2, name: "第二季", episodeCount: 3 }],
  } }));
  await page.route("**/api/v1/discovery/tv/81019/seasons/2/subscription-preview?*", route => route.fulfill({ json: {
    airedCount: 3, presentCount: 2, missingCount: 1, inventoryState: "current", scheduleState: "known",
  } }));
  await page.goto("/library/projection-test?kind=tv");
  const track = page.getByRole("link", { name: "追更订阅" });
  await expect(track).toHaveAttribute("data-slot", "button");
  expect(await track.evaluate(link => link.closest("button") === null && link.tagName === "A")).toBe(true);
  await track.focus();
  await page.keyboard.press("Enter");

  const season = page.getByRole("combobox", { name: "订阅季" });
  await expect(season).toHaveValue("2");
  await expect(season).toHaveAttribute("data-slot", "native-select");
  await page.getByLabel("追更范围").selectOption("custom");
  const start = page.getByRole("spinbutton", { name: /起始集数/ });
  await start.fill("0");
  await expect(start).toHaveAttribute("aria-invalid", "true");
  const save = page.getByRole("button", { name: "订阅本季" });
  await expect(save).toBeDisabled();
  await start.fill("2");
  await expect(save).toBeEnabled();
  await expect(page.getByRole("link", { name: "返回媒体详情" })).toHaveAttribute("href", "/library/projection-test?kind=tv");
  expect(writes).toEqual([]);
});
