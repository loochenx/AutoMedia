import { expect, test, type CDPSession, type Page } from "@playwright/test";
import { createServer } from "node:http";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import type { AddressInfo } from "node:net";

const media = { id: "media-1", kind: "tv", title: "繁花", status: "current_complete",
  presentEpisodeCount: 1, expectedEpisodeCount: 1, expectedEpisodeCountKnown: true, posterURL: null };
const fixtures: Record<string, unknown> = {
  "/api/v1/auth/session": { authenticated: true, csrfToken: "poster-fixture", fileReviewScope: "a".repeat(64) },
  "/api/v1/library": { items: [media], total: 1, nextCursor: null },
  "/api/v1/library/options": [],
  "/api/v1/notifications": { unread: 0, items: [] },
  "/api/v1/system/connections": { pan115: [] },
  "/api/v1/library/media-1": { ...media, episodes: [], overview: "原生新标签测试", subscriptionTracked: true },
};
const types: Record<string, string> = { js: "text/javascript", css: "text/css", html: "text/html", svg: "image/svg+xml" };

// A background tab can fetch its first document before Playwright attaches. Serve the
// *real build* with local HTTP fixtures; never intercept browser requests or forward an API.
const nativeTabTest = test.extend<{ origin: string }>({
  // The bundled full Chromium implements browser tabs. The headless shell is a
  // content renderer, not a representative host for background native tab gestures.
  channel: [async ({ browserName, launchOptions }, use) => {
    await use(browserName === "chromium" ? "chromium" : launchOptions.channel);
  }, { scope: "worker", option: true }],
  origin: async ({ context }, use) => {
    const server = createServer(async (req, res) => {
      const pathname = new URL(req.url ?? "/", "http://127.0.0.1").pathname;
      res.setHeader("Content-Security-Policy", "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; form-action 'none'; base-uri 'none'");
      if (req.method !== "GET" && req.method !== "HEAD") { res.writeHead(405).end(); return; }
      if (Object.hasOwn(fixtures, pathname)) {
        res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(fixtures[pathname])); return;
      }
      const file = pathname === "/library" || pathname === "/library/media-1" ? "index.html"
        : /^\/assets\/[\w-]+\.(js|css)$/.test(pathname) || pathname === "/automedia.svg" ? pathname.slice(1) : null;
      if (!file) { res.writeHead(404).end(); return; }
      try {
        const data = await readFile(resolve("dist", file));
        res.writeHead(200, { "Content-Type": types[file.split(".").pop()!] }).end(data);
      } catch { res.writeHead(404).end(); }
    });
    try {
      server.listen(0, "127.0.0.1"); await once(server, "listening");
      const origin = "http://127.0.0.1:" + (server.address() as AddressInfo).port;
      const unexpected: string[] = [];
      context.on("request", request => {
        if (!["GET", "HEAD"].includes(request.method()) || new URL(request.url()).origin !== origin)
          unexpected.push(request.method() + " " + request.url());
      });
      await use(origin);
      expect(unexpected).toEqual([]);
    } finally {
      server.closeAllConnections(); await new Promise<void>(done => server.close(() => done()));
    }
  },
});

// The full-suite traces contain a second, live browser target which rendered the
// destination even though Playwright never emitted its transient context "page"
// event. Observe browser-owned targets, not an HTTP request or a JS-created tab.
async function nativeChromiumTab(page: Page, click: () => Promise<void>, target: string) {
  const browser = page.context().browser()!;
  const [root, source] = await Promise.all([browser.newBrowserCDPSession(), page.context().newCDPSession(page)]);
  try {
    const parent = (await source.send("Target.getTargetInfo")).targetInfo;
    expect(parent.browserContextId).toBeTruthy();
    const existing = new Set((await root.send("Target.getTargets")).targetInfos.map(t => t.targetId));
    await click();
    let childId = "";
    await expect.poll(async () => {
      const found = (await root.send("Target.getTargets")).targetInfos.filter(t => t.type === "page" &&
        t.browserContextId === parent.browserContextId && !existing.has(t.targetId) &&
        (!t.openerId || t.openerId === parent.targetId));
      childId = found[0]?.targetId ?? "";
      return found.length;
    }, { message: "真实手势必须只创建一个新的浏览器标签" }).toBe(1);
    await root.send("Target.activateTarget", { targetId: childId });
    const { sessionId } = await root.send("Target.attachToTarget", { targetId: childId });
    try {
      await expect.poll(() => renderedDetail(root, sessionId), { message: "新标签必须实际显示所选作品" })
        .toEqual({ url: target, heading: "繁花" });
    } finally {
      await root.send("Target.detachFromTarget", { sessionId });
    }
  } finally {
    await Promise.all([source.detach(), root.detach()]);
  }
}

async function renderedDetail(root: CDPSession, sessionId: string): Promise<unknown> {
  // The protocol response belongs to this exact child target. This only reads
  // the real DOM; it cannot navigate, open a tab, or manufacture a heading.
  const expression = `(() => {
    const h = [...document.querySelectorAll('h1,h2,[role="heading"]')].find(el =>
      el.innerText.trim() === "繁花" && el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
      el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0);
    return {url: location.href, heading: h?.innerText.trim() ?? null};
  })()`;
  let listener!: (d: {sessionId: string; message: string}) => void;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const received = new Promise<unknown>((resolve, reject) => {
    timer = setTimeout(() => reject(new Error("No DOM response from the new browser target")), 2000);
    listener = d => {
      if (d.sessionId !== sessionId) return;
      const r = JSON.parse(d.message);
      if (r.id !== 1) return;
      if (r.error) reject(new Error(r.error.message));
      else resolve(r.result?.result?.value);
    };
    root.on("Target.receivedMessageFromTarget", listener);
  });
  try {
    await root.send("Target.sendMessageToTarget", { sessionId, message: JSON.stringify({
      id: 1, method: "Runtime.evaluate", params: { expression, returnByValue: true },
    }) });
    return await received;
  } finally { clearTimeout(timer); root.off("Target.receivedMessageFromTarget", listener); }
}

for (const gesture of ["中键", "快捷键"] as const) nativeTabTest(gesture + "打开新标签不改变原海报墙", async ({ page, context, browserName, hasTouch, origin }) => {
  test.skip(hasTouch || (browserName === "webkit" && gesture === "中键"), "仅测桌面浏览器外壳支持的新标签手势");
  const wall = origin + "/library?kind=tv", target = origin + "/library/media-1?kind=tv";
  await page.goto(wall);
  const link = page.locator('a[data-poster-id="media-1"]');
  await expect(link).toHaveAttribute("href", "/library/media-1?kind=tv");
  await page.bringToFront();
  const click = () => link.click(gesture === "中键" ? { button: "middle" } : { modifiers: ["ControlOrMeta"] });
  if (browserName === "chromium") {
    await nativeChromiumTab(page, click, target);
  } else {
    const [child] = await Promise.all([context.waitForEvent("page", { predicate: tab => tab !== page }), click()]);
    await child.bringToFront();
    await expect(child).toHaveURL(target);
    await expect(child.getByRole("heading", { name: "繁花", exact: true })).toBeVisible();
    await child.close();
  }
  await expect(page).toHaveURL(wall);
  await expect(link).toBeVisible();
});
