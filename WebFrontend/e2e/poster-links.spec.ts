import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const cases = [
  { list: "/library?kind=tv", id: "media-1", path: "/library/media-1", back: "返回媒体库", filter: "kind", value: "tv" },
  { list: "/subscriptions?q=将夜", id: "sub-1", path: "/subscriptions/sub-1", back: "返回我的订阅", filter: "q", value: "将夜" },
  { list: "/subscriptions/archived?q=归档", id: "archive", path: "/subscriptions/archive", back: "返回已归档", filter: "q", value: "归档" },
  { list: "/subscriptions/add?q=九门&kind=tv", id: "tv-271016", path: "/subscriptions/tmdb/tv/271016", back: "返回搜索结果", filter: "q", value: "九门" },
  { list: "/subscriptions/add?q=已订阅&kind=movie", id: "movie-30", path: "/subscriptions/sub-movie", back: "返回搜索结果", filter: "kind", value: "movie" },
];

test.beforeEach(async ({ page, context, baseURL }) => {
  // Block external networks for all tabs, including new-tab navigation. Never use production.
  const origin = new URL(baseURL!).origin;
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
});

for (const sample of cases) test("海报原生链接及返回定位 " + sample.id, async ({ page, hasTouch }) => {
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

for (const gesture of ["中键", "快捷键"] as const) test(gesture + "打开新标签不改变原海报墙", async ({ page, context, browserName, hasTouch }) => {
  // The desktop WK runner honors modifier-click, but emits no new-page event for a middle click.
  test.skip(hasTouch || (browserName === "webkit" && gesture === "中键"), "仅测桌面浏览器外壳支持的新标签手势");
  await page.goto("/library?kind=tv");
  const link = page.locator('a[data-poster-id="media-1"]');
  const url = page.url();
  await expect(link).toBeVisible();
  const expected = new URL(await link.getAttribute("href") ?? "", url).href;
  await page.bringToFront();
  const [child] = await Promise.all([
    context.waitForEvent("page"),
    link.click(gesture === "中键" ? { button: "middle" } : { modifiers: ["ControlOrMeta"] }),
  ]);
  await expect(child).toHaveURL(expected);
  await expect(page).toHaveURL(url);
  await child.close();
});

test("浏览器原生右键命中可复制的链接，不截获菜单", async ({ page, hasTouch }) => {
  test.skip(hasTouch, "触屏不使用鼠标右键");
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
