import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { nativeTabTitle, startNativeTabFixture, type NativeTabFixture } from "./nativeTabFixture";
import { expectLoadedNativeTarget } from "./nativeTabTarget";
import { installMobileFixtures } from "./mobileFixtures";

const cases = [
  { list: "/library?kind=tv", id: "media-1", path: "/library/media-1", back: "返回媒体库", filter: "kind", value: "tv" },
  { list: "/subscriptions?q=将夜", id: "sub-1", path: "/subscriptions/sub-1", back: "返回我的订阅", filter: "q", value: "将夜" },
  { list: "/subscriptions/archived?q=归档", id: "archive", path: "/subscriptions/archive", back: "返回已归档", filter: "q", value: "归档" },
  { list: "/subscriptions/add?q=九门&kind=tv", id: "tv-271016", path: "/subscriptions/tmdb/tv/271016", back: "返回搜索结果", filter: "q", value: "九门" },
  { list: "/subscriptions/add?q=已订阅&kind=movie", id: "movie-30", path: "/subscriptions/sub-movie", back: "返回搜索结果", filter: "kind", value: "movie" },
];

async function installPosterFixtures(page: Page, context: BrowserContext, baseURL: string) {
  // Block external networks for all tabs, including new-tab navigation. Never use production.
  const origin = new URL(baseURL).origin;
  await context.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    // Pop-up tabs don't inherit page.route; a local read-only session is sufficient there.
    if (url.pathname === "/api/v1/auth/session") return route.fulfill({ json: { authenticated: true } });
    if (url.pathname.startsWith("/api/")) return route.fulfill({ json: {} });
    return route.continue();
  });
  const state = await installMobileFixtures(page);
  state.showcase = true;
  await page.route("**/api/v1/discovery/search?*", route => {
    const movie = new URL(route.request().url()).searchParams.get("mediaType") === "movie";
    return route.fulfill({ json: [movie ? { id: 30, mediaType: "movie", title: "已订阅电影", subscriptionId: "sub-movie", subscribed: true }
      : { id: 271016, mediaType: "tv", title: "九门", subscriptionId: "sub-existing", subscribed: true }] });
  });
  const archived = { id: "archive", title: "归档样本", kind: "tv", season: 1, archivedAt: "2026-01-01" };
  await page.route("**/api/v1/subscriptions?archivedOnly=true", route => route.fulfill({ json: [archived] }));
  for (const [id, value] of [["archive", archived], ["sub-movie", { id: "sub-movie", kind: "movie", title: "已订阅电影" }]] as const) {
    await page.route("**/api/v1/subscriptions/" + id, route => route.fulfill({ json: { ...value, episodes: [], tasks: [] } }));
  }
}

for (const sample of cases) test("海报原生链接及返回定位 " + sample.id, async ({ page, context, baseURL, hasTouch }) => {
  await installPosterFixtures(page, context, baseURL!);
  const writes: string[] = [];
  page.on("request", req => {
    if (!["GET", "HEAD"].includes(req.method()) && req.url().includes("/api/")) writes.push(req.method() + " " + new URL(req.url()).pathname);
  });
  // Unknown caller parameters should never appear in a copyable or shared href.
  await page.goto(sample.list + "&unknownFilter=sample&token=not-a-real-token");
  const link = page.locator('a[data-poster-id="' + sample.id + '"]');
  await expect(link).toBeVisible();
  const all = page.locator(".poster-grid .poster-card");
  const ids = () => all.evaluateAll(nodes => nodes.map(n => n.getAttribute("data-poster-id")));
  const order = await ids();
  const href = new URL(await link.getAttribute("href") ?? "", page.url());
  expect(href.pathname).toBe(sample.path);
  expect(href.searchParams.get(sample.filter)).toBe(sample.value);
  expect(href.searchParams.get("token")).toBeNull();
  expect(href.searchParams.get("unknownFilter")).toBeNull();
  if (sample.id === "archive") expect(href.searchParams.get("fromArchived")).toBe("1");
  for (const tile of await all.all()) {
    await expect(tile).toHaveRole("link");
    await expect(tile.locator('a, button, input, select, textarea, [tabindex]')).toHaveCount(0);
  }
  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(href.href);
  await page.goBack();
  await expect(link).toBeFocused();
  expect(await ids()).toEqual(order);
  if (hasTouch) await link.tap(); else await link.click();
  await expect(page).toHaveURL(href.href);
  await page.getByRole("link", { name: sample.back, exact: true }).click();
  await expect(link).toBeFocused();
  expect(await ids()).toEqual(order);
  expect(writes).toEqual([]);
});

// Only the native-tab tests use this separate, deterministic HTTP fixture.
// The proxy is the fixture's deny-only loopback listener, not an external proxy.
const nativeTest = test.extend<{ nativeSite: NativeTabFixture }>({
  nativeSite: async ({ baseURL }, use) => {
    expect(new URL(baseURL!).hostname).toBe("127.0.0.1");
    const site = await startNativeTabFixture();
    try { await use(site); } finally { await site.close(); }
  },
  proxy: async ({ nativeSite }, use) => {
    await use({ server: nativeSite.origin, bypass: "127.0.0.1" });
  },
});

for (const gesture of ["中键", "快捷键"] as const) nativeTest(gesture + "打开新标签不改变原海报墙", async ({ page, context, browser, browserName, hasTouch, nativeSite }) => {
  // Preserve the existing device compatibility rules and use one real native gesture.
  nativeTest.skip(hasTouch || (browserName === "webkit" && gesture === "中键"), "仅测桌面浏览器外壳支持的新标签手势");
  await page.goto(nativeSite.origin + "/library?kind=tv");
  const link = page.locator('a[data-poster-id="media-1"]');
  const url = page.url();
  const ids = () => page.locator(".poster-grid .poster-card").evaluateAll(nodes => nodes.map(n => n.getAttribute("data-poster-id")));
  await expect(link).toBeVisible();
  const order = await ids();
  expect([...order].sort()).toEqual(["media-1", "media-2"]);
  const expected = nativeSite.origin + "/library/media-1?kind=tv";
  expect(new URL(await link.getAttribute("href") ?? "", url).href).toBe(expected);

  const originalPages = new Set(context.pages());
  const observed = new Set<Page>();
  const record = (child: Page) => observed.add(child);
  // Keep the browser's page notification as evidence, not the sole source of truth.
  context.on("page", record);
  const children = () => [...new Set([...context.pages(), ...observed])].filter(p => !originalPages.has(p) && !p.isClosed());
  let browserCDP: Awaited<ReturnType<typeof browser.newBrowserCDPSession>> | undefined;
  let newTarget = "";
  let browserContextId = "";
  let initialTargetIds: Set<string> | undefined;
  try {
    if (browserName === "chromium") {
      const source = await context.newCDPSession(page);
      const { targetInfo } = await source.send("Target.getTargetInfo").finally(() => source.detach());
      const originalTarget = targetInfo.targetId;
      expect(targetInfo.browserContextId).toBeTruthy();
      browserContextId = targetInfo.browserContextId!;
      browserCDP = await browser.newBrowserCDPSession();
      const targets = async () => (await browserCDP!.send("Target.getTargets")).targetInfos.filter(t => t.type === "page" && t.browserContextId === targetInfo.browserContextId);
      const initial = new Set((await targets()).map(t => t.targetId));
      initialTargetIds = initial;
      expect(initial.has(originalTarget)).toBeTruthy();
      await page.bringToFront();
      await link.click(gesture === "中键" ? { button: "middle" } : { modifiers: ["ControlOrMeta"] });
      // Native browser target census catches delayed/lost Playwright page events.
      await expect.poll(async () => {
        const next = (await targets()).filter(t => !initial.has(t.targetId));
        if (next.length === 1) newTarget = next[0].targetId;
        return next.length;
      }).toBe(1);
      expect(newTarget).not.toBe(originalTarget);
      // Inspect the actual native background tab without initiating another navigation.
      await browserCDP.send("Target.activateTarget", { targetId: newTarget });
      await expect.poll(async () => (await browserCDP!.send("Target.getTargetInfo", { targetId: newTarget })).targetInfo.url).toBe(expected);
      await expectLoadedNativeTarget(browserCDP, newTarget, expected);
      // The browser census is authoritative even when Playwright has not
      // registered a Page wrapper. A registered wrapper must not represent
      // an additional tab; all actual targets are still checked independently.
      const finalTargets = (await targets()).filter(t => !initial.has(t.targetId));
      expect(finalTargets.map(t => ({ id: t.targetId, url: t.url }))).toEqual([{ id: newTarget, url: expected }]);
      expect(children().length).toBeLessThanOrEqual(1);
      const registered = children()[0];
      if (registered) expect(["", "about:blank", expected]).toContain(registered.url());
      expect((await browserCDP.send("Target.getTargetInfo", { targetId: originalTarget })).targetInfo.url).toBe(url);
    } else {
      await page.bringToFront();
      await link.click(gesture === "中键" ? { button: "middle" } : { modifiers: ["ControlOrMeta"] });
      await expect.poll(() => children().length).toBe(1);
      const child = children()[0];
      await expect(child).toHaveURL(expected);
      await expect(child.getByRole("heading", { name: nativeTabTitle, exact: true })).toBeVisible();
      await expect(child.getByRole("heading", { name: "每集状态", exact: true })).toBeVisible();
      await expect(child.getByText("样本第一集", { exact: true })).toBeVisible();
      await expect(child.getByRole("link", { name: "返回媒体库", exact: true })).toBeVisible();
    }
    expect(nativeSite.documentReads.filter(x => x === "/library/media-1?kind=tv")).toHaveLength(1);
    await expect(page).toHaveURL(url);
    expect(await ids()).toEqual(order);
    expect(nativeSite.rejectedApi).toEqual([]);
  } finally {
    context.off("page", record);
    // Clean our native tab even when it never registered with Playwright.
    try {
      if (browserCDP && browserContextId && initialTargetIds) {
        // Close all newly created targets in this test's own context by ID,
        // including a target that never registered a Page wrapper on failure.
        const openedByGesture = async () => (await browserCDP!.send("Target.getTargets")).targetInfos
          .filter(t => t.type === "page" && t.browserContextId === browserContextId && !initialTargetIds!.has(t.targetId));
        for (const target of await openedByGesture()) {
          expect((await browserCDP.send("Target.closeTarget", { targetId: target.targetId })).success).toBe(true);
        }
        await expect.poll(async () => (await openedByGesture()).length).toBe(0);
      } else {
        for (const child of children()) if (!child.isClosed()) await child.close();
      }
    } finally {
      if (browserCDP) await browserCDP.detach();
    }
  }
});

test("浏览器原生右键命中可复制的链接，不截获菜单", async ({ page, context, baseURL, hasTouch }) => {
  test.skip(hasTouch, "触屏不使用鼠标右键");
  await installPosterFixtures(page, context, baseURL!);
  await page.goto("/library?kind=tv");
  const link = page.locator('a[data-poster-id="media-1"]');
  await expect(link).toBeVisible();
  const expected = new URL(await link.getAttribute("href") ?? "", page.url()).href;
  const observation = page.evaluate(() => new Promise<{href: string, cancelled: boolean}>(resolve => {
    window.addEventListener("contextmenu", e => resolve({
      href: (e.target as Element).closest("a")?.href ?? "", cancelled: e.defaultPrevented,
    }), { once: true });
  }));
  await link.click({button:"right"});
  expect(await observation).toEqual({href:expected,cancelled:false});
});
