import { createServer } from "node:http";
import { readFile, realpath, stat } from "node:fs/promises";
import { extname, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

export const nativeTabTitle = "原生标签样本";
const library = [
  { id: "media-1", title: nativeTabTitle, kind: "tv", productionYear: 2026, status: "current_complete", posterURL: null,
    presentEpisodeCount: 1, expectedEpisodeCount: 1, expectedEpisodeCountKnown: true, missingEpisodeCount: 0, subscriptionTracked: false },
  { id: "media-2", title: "原页对照样本", kind: "tv", productionYear: 2025, status: "current_complete", posterURL: null,
    presentEpisodeCount: 1, expectedEpisodeCount: 1, expectedEpisodeCountKnown: true, missingEpisodeCount: 0, subscriptionTracked: false },
];
const replies: Readonly<Record<string, unknown>> = {
  "/api/v1/auth/session": { authenticated: true, csrfToken: "native-tab-fixture-only" },
  "/api/v1/system/connections": { pan115: [] },
  "/api/v1/notifications": { items: [], conditions: [], unread: 0 },
  "/api/v1/jobs/track": { items: [], missingIds: [] },
  "/api/v1/library/options": [],
  "/api/v1/library": { items: library, nextCursor: null, total: library.length },
  "/api/v1/library/media-1": { ...library[0], episodes: [{ season: 1, episode: 1, title: "样本第一集", status: "completed", airState: "due", airDate: "2026-01-01" }], gapScopes: [] },
};
const mime: Record<string, string> = {
  ".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".woff": "font/woff", ".woff2": "font/woff2", ".ico": "image/x-icon", ".json": "application/json",
};

export type NativeTabFixture = {
  origin: string;
  documentReads: string[];
  rejectedApi: string[];
  close: () => Promise<void>;
};

// Native tabs must be able to commit their first document without Playwright's
// browser-wide request interception. Serve the existing CI-built dist directly
// over a unique loopback listener. This is also a deny-only HTTP proxy for
// non-loopback destinations: no network forwarding, DNS lookup or media.
export async function startNativeTabFixture(): Promise<NativeTabFixture> {
  const root = await realpath(fileURLToPath(new URL("../dist/", import.meta.url)));
  const index = await readFile(resolve(root, "index.html"));
  const documentReads: string[] = [], rejectedApi: string[] = [];
  const server = createServer(async (req, res) => {
    const target = req.url ?? "";
    // A direct fixture request uses origin-form; proxy absolute-form is denied.
    if (!target.startsWith("/") || target.startsWith("//")) { res.writeHead(403).end(); return; }
    let url: URL;
    try { url = new URL(target, "http://127.0.0.1"); } catch { res.writeHead(400).end(); return; }
    if (url.origin !== "http://127.0.0.1") { res.writeHead(403).end(); return; }
    const path = url.pathname;
    if (req.method !== "GET" && req.method !== "HEAD") {
      rejectedApi.push(req.method + " " + path); res.writeHead(405).end(); return;
    }
    const end = (body: Buffer | string) => res.end(req.method === "HEAD" ? undefined : body);
    if (path === "/api/v7/events") { res.writeHead(204).end(); return; }
    if (path.startsWith("/api/")) {
      if (!Object.hasOwn(replies, path)) { rejectedApi.push("GET " + path); res.writeHead(404).end(); return; }
      res.writeHead(200, { "Content-Type": "application/json" }); end(JSON.stringify(replies[path])); return;
    }
    if (path === "/library" || path === "/library/media-1") {
      documentReads.push(path + url.search);
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }); end(index); return;
    }
    try {
      const rel = decodeURIComponent(path);
      const name = resolve(root, "." + rel);
      if (!name.startsWith(root + sep) || !await stat(name).then(x => x.isFile())) { res.writeHead(404).end(); return; }
      const canonical = await realpath(name);
      if (!canonical.startsWith(root + sep)) { res.writeHead(403).end(); return; }
      const body = await readFile(canonical);
      res.writeHead(200, { "Content-Type": mime[extname(canonical)] ?? "application/octet-stream" }); end(body);
    } catch {
      if (!res.headersSent) res.writeHead(404);
      res.end();
    }
  });
  // CONNECT is explicitly refused; HTTP absolute-form above is refused too.
  server.on("connect", (_request, socket) => socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"));
  await new Promise<void>((ok, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", ok); });
  const addr = server.address();
  if (!addr || typeof addr === "string") throw Error("Missing loopback fixture address");
  return {
    origin: "http://127.0.0.1:" + addr.port,
    documentReads, rejectedApi,
    close: () => new Promise<void>((ok, reject) => {
      server.close(err => err ? reject(err) : ok()); server.closeAllConnections();
    }),
  };
}
