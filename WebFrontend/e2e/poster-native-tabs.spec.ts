import { expect, test } from "@playwright/test";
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
  "/api/v1/library/media-1": { ...media, episodes: [], overview: "原生新标签测试", subscriptionTracked: true },
};
const types: Record<string, string> = { js: "text/javascript", css: "text/css", html: "text/html", svg: "image/svg+xml" };

// A background tab can fetch its first document before Playwright attaches. Serve the
// *real build* with local HTTP fixtures; never intercept browser requests or forward an API.
const nativeTabTest = test.extend<{ origin: string }>({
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

for (const gesture of ["中键", "快捷键"] as const) nativeTabTest(gesture + "打开新标签不改变原海报墙", async ({ page, context, browserName, hasTouch, origin }) => {
  test.skip(hasTouch || (browserName === "webkit" && gesture === "中键"), "仅测桌面浏览器外壳支持的新标签手势");
  const wall = origin + "/library?kind=tv", target = origin + "/library/media-1?kind=tv";
  await page.goto(wall);
  const link = page.locator('a[data-poster-id="media-1"]');
  await expect(link).toHaveAttribute("href", "/library/media-1?kind=tv");
  await page.bringToFront();
  const [child] = await Promise.all([
    context.waitForEvent("page", { predicate: tab => tab !== page }),
    link.click(gesture === "中键" ? { button: "middle" } : { modifiers: ["ControlOrMeta"] }),
  ]);
  await child.bringToFront();
  await expect(child).toHaveURL(target);
  await expect(child.getByRole("heading", { name: "繁花", exact: true })).toBeVisible();
  await expect(page).toHaveURL(wall);
  await expect(link).toBeVisible();
  await child.close();
});
