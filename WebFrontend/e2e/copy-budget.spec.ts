import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

// Frozen, repeatable subset; not a claim about all 31 journey states. The
// read-mostly shell and security / consequence wording must not win the KPI.
const samples = [
  { url: "/subscriptions/add", ready: "input[type=search]", root: ".add-subscription-page", baseline: 18 },
  { url: "/config?tab=network", ready: "input[type=password]", root: ".config-panel", baseline: 38 },
  { url: "/config?tab=telegram", ready: 'button:text-is("注销")', root: ".config-panel", baseline: 9 },
  { url: "/config?tab=channels", ready: ".empty", root: ".config-panel", baseline: 14 },
  { url: "/config?tab=paths", ready: ".cloud-path-field strong", root: ".config-panel", baseline: 27 },
  { url: "/config?tab=resources", ready: ".settings-form section", root: ".config-panel", baseline: 32 },
];
test("同一配置和订阅样本的常驻说明预算（不计安全文案）", async ({ page }, testInfo) => {
  await installMobileFixtures(page);
  const rows = [];
  for (const sample of samples) {
    await page.goto(sample.url);
    await expect(page.locator(sample.ready).first()).toBeVisible();
    const root = page.locator(sample.root);
    await expect(root).toBeVisible();
    // Wait for the success state, rather than accidentally measuring a loading
    // spinner, an unauthenticated empty state, or a failed request as zero.
    if (sample.url.endsWith("channels")) {
      await expect(page.getByRole("button", {name:"添加频道"})).toBeEnabled();
      await expect(root.getByText(/还没有频道|暂无资源频道/, {exact:false}).last()).toBeVisible();
    }
    if (sample.url.endsWith("paths")) await expect(root.getByText("/MediaTemp", {exact:true})).toBeVisible();
    if (sample.url.endsWith("network")) await expect(root.getByPlaceholder("留空保留现有 Key")).toBeVisible();
    if (sample.url.endsWith("resources")) await expect(root.getByText(/已有版本保持不变/)).toBeVisible();
    const lines = await root.locator("p:visible, .empty-hint:visible, .form-section-hint:visible, .form-hint:visible").evaluateAll(nodes => {
      // Controls and links are next steps, not prose. Exclude location-independent
      // warnings in both versions; never treat moving safety text as a reduction.
      return nodes.filter(el => !nodes.some(other => other !== el && other.contains(el))).map(el => {
        const clone = el.cloneNode(true) as HTMLElement;
        clone.querySelectorAll("button,a,[aria-hidden=true]").forEach(node => node.remove());
        return (clone.textContent || "").replace(/已配置，不回显。|仅读频道链接，不发送消息；|只读频道链接，不发消息。|已有版本保持不变。/gu, "").trim();
      }).filter(Boolean);
    });
    const count = lines.join("").match(/[\p{Letter}\p{Number}]/gu)?.length ?? 0;
    rows.push({ url: sample.url, baseline: sample.baseline, count, lines });
  }
  await testInfo.attach("copy-budget.json", {body:JSON.stringify(rows,null,2),contentType:"application/json"});
  expect(rows.reduce((sum,row)=>sum+row.count,0)).toBeLessThanOrEqual(
    Math.floor(rows.reduce((sum,row)=>sum+row.baseline,0)*0.6),
  );
});
