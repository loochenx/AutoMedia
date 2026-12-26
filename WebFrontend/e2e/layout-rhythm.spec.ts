import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [390, 1440]) {
  test(`${width}px 的同类页面标题与顶部工具栏使用同一外边距`, async ({ page }) => {
    await installMobileFixtures(page);
    await page.setViewportSize({ width, height: 844 });
    // Level-one pages share a title line. Details can intentionally start with a back link.
    for (const route of ["/library", "/library/assets", "/subscriptions", "/jobs?state=running", "/manage", "/maintenance"]) {
      await page.goto(route);
      await expect(page.locator("main .page-header h1")).toBeVisible();
      const { headerLeft, headerRight, shellLeft, shellRight, toolbarRight, innerRight } = await page.evaluate(() => {
        const main = document.querySelector("main")!;
        const header = main.querySelector(".page-header")!.getBoundingClientRect();
        const rail = main.getBoundingClientRect();
        const toolbar = document.querySelector(".app-topbar .notify-bell")!.getBoundingClientRect();
        const styles = getComputedStyle(main);
        return {
          headerLeft: header.left - rail.left, headerRight: rail.right - header.right,
          shellLeft: parseFloat(styles.paddingLeft), shellRight: parseFloat(styles.paddingRight),
          toolbarRight: toolbar.right, innerRight: header.right,
        };
      });
      expect(headerLeft, route + " 标题左边").toBeCloseTo(shellLeft, 0);
      expect(headerRight, route + " 标题右边").toBeCloseTo(shellRight, 0);
      expect(toolbarRight, route + " 顶部工具与内容右边共线").toBeCloseTo(innerRight, 0);
    }
  });
}

test("窄屏筛选和常规操作按内容宽度，保留 44px 触控与键盘焦点", async ({ page }) => {
  await installMobileFixtures(page);
  await page.setViewportSize({ width: 390, height: 844 });
  const gapFilters: string[] = [];
  const unsafe: string[] = [];
  page.on("request", req => {
    if (req.url().includes("/api/v1/") && (req.method() !== "GET" || req.url().includes("/transfer-files")))
      unsafe.push(req.url());
  });
  await page.route("**/api/v1/subscriptions/gaps?*", route => {
    const filter = new URL(route.request().url()).searchParams.get("filter") || "all";
    gapFilters.push(filter);
    const protectedRow = filter === "protected";
    return route.fulfill({json:{
      items: protectedRow ? [{subscriptionId:"sub-1",title:"受保护剧集",season:1,episode:36,taskId:"protected-one",
        group:"protected",watchReason:"record",reason:"原请求未核实，不重复转存",canSearch:false,requiresDecision:false,
        alternatives:[],firstSeenAt:null,nextSearchAt:null,searches:[]}] : [],
      counts:{all:177,waiting:103,unavailable:49,review:17,protected:1,processing:7},
      total:protectedRow ? 1 : 177,inventoryBlocked:0,outcomes:[]
    }});
  });
  await page.goto("/subscriptions/gaps");
  const group = page.getByRole("group", { name: "按处理进度筛选" });
  const filters = group.getByRole("button");
  const size = await group.boundingBox();
  await expect(filters).toHaveCount(6);
  for (const label of ["全部 177","待补搜 103","暂无资源 49","待核对 17","转存记录 1","处理中 7"])
    await expect(group.getByRole("button",{name:label,exact:true})).toBeVisible();
  const bounds = await filters.evaluateAll(nodes => nodes.map(node => {
    const { width, height } = node.getBoundingClientRect();
    return { width, height };
  }));
  for (const box of bounds) {
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect(box.width).toBeLessThan(size!.width / 2);
  }

  await group.getByRole("button",{name:"转存记录 1",exact:true}).click();
  await expect(page).toHaveURL(/filter=protected/);
  await expect(group.getByRole("button",{name:"转存记录 1",pressed:true})).toBeVisible();
  await expect(page.getByRole("link",{name:/受保护剧集/})).toBeVisible();
  await expect(page.getByText("原请求未核实，不重复转存",{exact:true})).toBeVisible();
  await expect(page.getByRole("link",{name:"查看任务记录"})).toHaveAttribute("href",/^\/jobs\/media%3Aprotected-one/);
  await expect(page.getByRole("link",{name:"处理缺集"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"补搜本页"})).toHaveCount(0);
  expect(gapFilters).toContain("protected");
  expect(unsafe).toEqual([]);

  await page.goto("/config?tab=player");
  const copy = page.getByRole("button", { name: /复制.*地址/ });
  await expect(copy).toBeVisible();
  const copyBounds = await copy.boundingBox();
  expect(copyBounds!.width).toBeGreaterThanOrEqual(44);
  expect(copyBounds!.height).toBe(44);
  expect(copyBounds!.width).toBeLessThan(195);
  await copy.focus();
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Tab");
  await expect(copy).toBeFocused();
  expect(await copy.evaluate(el => getComputedStyle(el).outlineStyle)).toBe("solid");

  await page.goto("/config?tab=paths");
  const save = page.getByRole("button", { name: "保存设置", exact: true });
  await expect(save).toBeVisible();
  const saveBounds = await save.boundingBox();
  expect(saveBounds!.width).toBeGreaterThanOrEqual(44);
  expect(saveBounds!.height).toBe(48);
  expect(saveBounds!.width).toBeLessThan(195);
});

test("窄屏面板间隔只由父栈计算，不重复加卡片外边距或为子行画一圈边框", async ({ page }) => {
  await installMobileFixtures(page);
  await page.setViewportSize({ width: 320, height: 844 });
  await page.goto("/manage");
  const groups = page.locator(".system-status-grid > section");
  await expect(groups).toHaveCount(2);
  await expect(page.getByText("家庭 115", { exact: true })).toBeVisible();
  const layout = await groups.evaluateAll(([first, second]) => {
    const row = second.querySelector(".system-status-list .list-row")!;
    const outerBorder = getComputedStyle(second), rowBorder = getComputedStyle(row);
    return {
      gap: second.getBoundingClientRect().top - first.getBoundingClientRect().bottom,
      stackGap: parseFloat(getComputedStyle(first.parentElement!).rowGap),
      rootInline: outerBorder.borderInlineStartWidth,
      childInline: rowBorder.borderInlineStartWidth,
      childBottom: rowBorder.borderBottomWidth,
    };
  });
  expect(layout.gap).toBeCloseTo(layout.stackGap, 0);
  // A section may be flat. If it's framed, do not frame its child rows again.
  if (layout.rootInline !== "0px") expect(layout.childInline).toBe("0px");
  expect(parseFloat(layout.childBottom)).toBeLessThanOrEqual(1);
});

test("紧凑页面不压缩会写入文件的确认弹窗", async ({ page }) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  page.on("request", request => {
    if (new URL(request.url()).pathname.startsWith("/api/") && request.method() !== "GET") writes.push(request.method());
  });
  await page.setViewportSize({ width: 320, height: 844 });
  await page.goto("/library/assets");
  await page.getByRole("button", { name: "确认并登记" }).click();
  const dialog = page.getByRole("dialog", { name: "登记媒体目录" });
  await expect(dialog).toContainText("首次登记会写入标识文件");
  for (const name of ["取消", "已确认挂载，登记目录"]) {
    const box = await dialog.getByRole("button", { name, exact: true }).boundingBox();
    expect(box!.width).toBeGreaterThanOrEqual(44);
    expect(box!.height).toBeGreaterThanOrEqual(44);
    expect(box!.x + box!.width).toBeLessThanOrEqual(320);
  }
  await dialog.getByRole("button", { name: "取消", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(writes).toEqual([]);
});
