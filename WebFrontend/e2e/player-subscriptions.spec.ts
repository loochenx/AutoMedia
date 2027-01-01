import { expect, test } from "@playwright/test";

test("播放器订阅关闭旧偏好不会自动授权", async ({ page }, testInfo) => {
  let stored = true;
  let changes = 0;
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    if (pathname === "/api/v1/player-subscriptions/devices") body=[];
    if (pathname === "/api/v1/player-subscriptions") {
      if (route.request().method() === "PUT") {
        expect(route.request().postDataJSON()).toEqual({enabled:false, allowRemove:false,autoFollow:false});
        stored=false; changes++;
      }
      body = { name:"fixture",username:"fixture",tokenLifetimeDays:30,enabled:false,allowRemove:false,runtimeStatus:"disabled",secureTransport:true,autoFollow:false,storedEnabled:stored,storedAllowRemove:stored };
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/config?tab=player");
  await expect(page.getByText(/播放器新增订阅默认暂停/)).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await expect(page.getByRole("button", {name:/复制地址|断开所有播放器登录/})).toHaveCount(0);
  await page.getByRole("button",{name:"关闭旧版开关"}).click();
  await expect(page.getByText("播放器设置已保存")).toBeVisible();
  await page.reload();
  await expect(page.getByText(/播放器新增订阅默认暂停/)).toBeVisible();
  await expect(page.getByRole("button",{name:"关闭旧版开关"})).toHaveCount(0);
  expect(changes).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("player-subscriptions.png"), fullPage: true });
});
