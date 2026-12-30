import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("获取记录按实际批次状态筛选，取消记录详情返回保留条件，旧链接仍按原义", async ({ page }) => {
  await installMobileFixtures(page);
  const states = [
    ["pending", "等待处理"], ["submitting", "提交中"], ["transferring", "转存中"],
    ["completed", "已完成"], ["failed", "失败"], ["cancelled", "已取消"],
  ] as const;
  const rows = states.map(([state]) => ({ id: "sample-" + state, path: "/演示/" + state, state, files: 0, delivered: 0 }));
  const writes: string[] = [];
  page.on("request", r => { if (r.url().includes("/api/v1/") && r.method() !== "GET") writes.push(r.method()); });
  await page.route("**/api/v1/storage/resources?*", async route => {
    const state = new URL(route.request().url()).searchParams.get("state");
    const items = rows.filter(row => !state || row.state === state);
    await route.fulfill({ json: { items, total: items.length } });
  });
  await page.route("**/api/v1/transfers/sample-cancelled", route => route.fulfill({ json: {
    // Compatibility response with no linked/upgrade arrays. Must still render and return.
    state: "cancelled", summary: { files: 0, subscriptionDelivered: 0 }, items: [],
  } }));
  await page.goto("/resources/transfers");
  const select = page.getByRole("combobox", { name: "状态" });
  const list = page.getByRole("region", { name: "获取记录列表" });
  await expect(select.getByRole("option")).toHaveText(["全部状态", ...states.map(([, label]) => label)]);
  for (const [state, label] of states) {
    await select.selectOption({ label });
    await expect(list.getByRole("listitem")).toHaveCount(1);
    await expect(list.getByText("本地记录："+label, { exact: true })).toBeVisible();
    await expect(list.getByRole("link")).toHaveAttribute("href", "/resources/transfers/sample-" + state + "?state=" + state);
  }
  await list.getByRole("link", { name: "查看批次详情" }).click();
  await expect(page.getByText("本地获取记录：已取消")).toBeVisible();
  await page.reload();
  await page.getByRole("link", { name: "返回获取记录" }).click();
  await expect(select).toHaveValue("cancelled");
  await expect(list.getByRole("link")).toBeFocused();
  for (const [state, label] of [["unconfirmed", "待核对结果"], ["submitted", "已提交"]]) {
    await page.goto("/resources/transfers?state=" + state);
    await expect(select).toHaveValue(state);
    await expect(select.getByRole("option", { name: label })).toBeAttached();
    await expect(page.getByText("暂无符合条件的记录")).toBeVisible();
    await page.getByRole("button", { name: "清除筛选" }).click();
    await expect(select.getByRole("option", { name: label })).toHaveCount(0);
    await expect(list.getByRole("listitem")).toHaveCount(states.length);
  }
  expect(writes).toEqual([]);
});
