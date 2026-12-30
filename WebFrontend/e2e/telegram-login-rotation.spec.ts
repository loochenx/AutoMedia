import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

// Only the app's same-origin fixture routes are used; no Telegram client/account.
test("账号凭据可修正，二维码轮换后自动换图，2FA 不改写密码", {tag:"@pr-smoke"}, async ({ page }) => {
  await installMobileFixtures(page);
  let status = "logged_out";
  let epoch = 0;
  let gotPassword = false;
  let saves = 0;
  let starts = 0;
  let logoutRequests = 0;
  const gen = () => ({ configured: true, status, qrExpiresAt: status === "pending" ? new Date(1900000000000 + epoch * 30000).toISOString() : null });
  await page.route("**/api/v1/telegram/account", r => r.fulfill({ json: gen() }));
  await page.route("**/api/v1/telegram/auth/qr", r => {
    ++starts; status = "pending"; return r.fulfill({ json: gen() });
  });
  await page.route("**/api/v1/telegram/auth/qr/image?*", r => r.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"/>' }));
  await page.route("**/api/v1/telegram/auth/2fa", r => {
    gotPassword = r.request().postDataJSON().password === " fixture ";
    status = gotPassword ? "authorized" : "password_required";
    return r.fulfill({ json: gen() });
  });
  await page.route("**/api/v1/telegram/auth/logout", r => {
    logoutRequests++;
    status = logoutRequests === 1 ? "logout_failed" : "logged_out";
    return r.fulfill(logoutRequests === 1 ? { status:503, json:{ detail:"本地会话未能清理，请重试注销" } } : { json:{status:"ok"} });
  });
  await page.goto("/system/config/telegram");
  await page.getByRole("button", { name: "修改 API 凭据" }).click();
  await expect(page.getByLabel("Telegram API Hash")).toHaveValue("");
  await page.route("**/api/v1/settings", async r => {
    if (r.request().method() !== "PATCH") return r.fallback();
    ++saves;
    return r.fulfill({json:{}});
  });
  await page.getByLabel("Telegram API ID").fill("123456");
  await page.getByLabel("Telegram API Hash").fill("synthetic-only");
  await page.getByRole("button", {name:"保存设置"}).click();
  await page.getByRole("button", { name: "生成二维码" }).click();
  const img = page.getByAltText("Telegram 登录二维码");
  await expect(img).toBeVisible();
  const old = await img.getAttribute("src");
  epoch++;
  await expect.poll(() => img.getAttribute("src"), {timeout: 10000}).not.toBe(old);
  status = "password_required";
  await page.getByLabel("Telegram 两步验证密码").fill(" fixture ");
  await page.getByRole("button", {name:"提交 2FA"}).click();
  await expect(page.getByRole("button", {name:"注销"})).toBeVisible();
  await page.getByRole("button", { name:"注销" }).click();
  await page.getByRole("button", { name:"确认注销" }).click();
  await expect(page.getByText("注销未完成")).toBeVisible();
  await expect(page.getByRole("button", { name:"生成二维码" })).toHaveCount(0);
  await page.getByRole("button",{name:"重试注销"}).click();
  await page.getByRole("button",{name:"确认注销"}).click();
  await expect(page.getByRole("button", { name:"生成二维码" })).toBeEnabled();
  expect({ saves, starts, gotPassword, logoutRequests }).toEqual({ saves:1, starts:1, gotPassword:true, logoutRequests:2 });
});
