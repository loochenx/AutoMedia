import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("维护配置来回只查看原事项，按钮不被底栏或收缩视口截获", async ({ page }) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  page.on("request", request => {
    if (request.url().includes("/api/v1/") && !["GET", "HEAD"].includes(request.method())) writes.push(request.url());
  });
  const operation = { id: "telegram.index.recent", group: "resources", danger: false,
    available: false, requires: "telegram", unavailableReason: "Telegram 未登录", schedulable: false };
  await page.route("**/api/v1/operations", route => route.fulfill({ json: { items: [
    operation, { ...operation, id: "metadata.rebuild", group: "maintenance", available: true, requires: null },
  ] } }));
  await page.goto("/maintenance");
  await page.getByRole("link", { name: "去登录" }).click();
  await expect(page.getByRole("heading", { name: "Telegram 资源账号" })).toBeVisible();
  // A smaller visual viewport is a layout proxy, not a real iOS keyboard test.
  await page.setViewportSize({ width: 320, height: 460 });
  await page.getByRole("combobox", { name: "配置项" }).selectOption("network");
  await expect(page.getByRole("heading", { name: "TMDB 元数据" })).toBeVisible();
  const help = page.locator(".network-help summary");
  await help.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText(/TMDB 连接失败时/)).toBeVisible();
  expect(await help.evaluate(node => node.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
  await page.getByRole("link", { name: "返回维护事项" }).click();
  await expect(page).toHaveURL(/\/maintenance\?operation=telegram\.index\.recent$/);
  await expect(page.getByText("索引最近消息", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "立即运行" })).toBeDisabled();
  await expect(page.getByText("重建元数据", { exact: true })).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("button", { name: "立即运行" })).toHaveCount(1);
  await page.getByRole("link", { name: "查看全部计划" }).click();
  await expect(page.getByText("重建元数据", { exact: true })).toBeVisible();
  expect(writes).toEqual([]);
});

test("小屏触控取消危险定时，焦点回到同一事项且不排期", async ({ page }) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  await page.route("**/api/v1/operations**", route => {
    if (route.request().method() !== "GET") {
      writes.push(route.request().url());
      return route.fulfill({ status: 405, json: {} });
    }
    return route.fulfill({ json: {items:[{
      id:"temp.organize",group:"maintenance",danger:true,available:true,schedulable:true,enabled:false,cron:"40 4 * * *",
    }]} });
  });
  await page.setViewportSize({width:320,height:460});
  await page.goto("/maintenance?operation=temp.organize");
  const trigger = page.getByRole("button", {name:"启用定时",exact:true});
  await trigger.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", {name:"定时运行：整理 115 临时目录"});
  await expect(dialog).toContainText("移入 115 回收站");
  await expect(dialog).toContainText("每天 04:40");
  await dialog.getByRole("button", {name:"取消"}).click();
  await expect(dialog).toHaveCount(0);
  await expect(trigger).toBeFocused();
  expect(writes).toEqual([]);
});
