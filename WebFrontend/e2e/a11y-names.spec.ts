import { expect, test } from "@playwright/test";

const sub = {
  id: "sub-1", title: "将夜", kind: "tv", season: 1, status: "missing", activeTaskCount: 1,
  enabled: true, startEpisode: 1, resourceRefresh: {},
  episodes: [{ season: 1, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true }],
};
const media = {
  id: "media-1", title: "花开锦绣", kind: "tv", libraryName: "电视剧", productionYear: 2026,
  status: "partial", presentEpisodeCount: 8, overview: "简介", subscriptionTracked: false,
  episodes: [{ season: 1, episode: 1, title: "第一集", status: "in_library" }],
};
const resource = {
  id: "res-1", title: "原始标题", displayTitle: "花开锦绣（2026）",
  displayName: "花开锦绣（2026）· S01E01-E10", compactDisplayName: "花开锦绣（2026）· S01E01-E10",
  coverageLabel: "S01E01-E10", structuredKind: "tv", shareURL: "https://115cdn.com/s/test",
  providers: ["telegram"], sourceCount: 1, linkState: "unchecked",
  latestPublishedAt: "2026-08-10T12:00:00Z", canCheck: true, canRecheckPermanent: false,
  mediaBindings: [], validationEvents: [], origins: [],
};
const job = {
  id: "job-1", kind: "resource_search", title: "检索资源", state: "succeeded", lane: "resources",
  createdAt: "2026-08-10T12:00:00Z", startedAt: "2026-08-10T12:00:00Z",
  finishedAt: "2026-08-10T12:01:00Z", progress: {}, detail: "", error: null, attempt: 1,
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") return { authenticated: true, csrfToken: "test" };
      if (pathname === "/api/v1/system/status") return { components: { database: { ready: true } } };
      if (pathname === "/api/v1/jobs/track") return { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions") return [sub];
      if (pathname === "/api/v1/subscriptions/sub-1") return sub;
      if (pathname === "/api/v1/library") return { items: [media], nextCursor: null };
      if (pathname === "/api/v1/library/media-1") return media;
      if (pathname === "/api/v1/resources") return { items: [resource], nextCursor: null };
      if (pathname === "/api/v1/resources/res-1") return resource;
      if (pathname === "/api/v1/resources/stats") {
        return { resourceCount: 1, availableCount: 0, uncheckedCount: 1, suspectedCount: 0, permanentInvalidCount: 0 };
      }
      if (pathname === "/api/v1/jobs") return { items: [job], nextCursor: null };
      if (pathname === "/api/v1/jobs/job-1") return job;
      if (pathname === "/api/v1/telegram/stats") return { channelCount: 2, channelHealth: "ok" };
      // 配置中心那三处是「一行一个」的溢出菜单，一行不够，得有好几行才试得出来。
      if (pathname === "/api/v1/drives/115/risk-status") return [];
      if (pathname === "/api/v1/drives") {
        return [
          { id: "d1", name: "我的115网盘", loginApp: "web", credentialConfigured: true, capabilities: null },
          { id: "d2", name: "备用115", loginApp: "web", credentialConfigured: false, capabilities: null },
        ];
      }
      if (pathname === "/api/v1/servers") {
        return [
          { id: "s1", name: "FnEmby", url: "http://a.local", apiKeyConfigured: true },
          { id: "s2", name: "客厅 Emby", url: "http://b.local", apiKeyConfigured: false },
        ];
      }
      if (pathname === "/api/v1/telegram/account") return { status: "authorized" };
      // 「清除」只在已经选过目录时才渲染，空设置试不出来。
      if (pathname === "/api/v1/settings") {
        return { tempDir: "/MediaTemp", targetDir: "/Media", localMediaRoot: "/media", redirectBaseURL: "" };
      }
      if (pathname === "/api/v1/telegram/channels") {
        return [
          { id: "c1", title: "资源频道", trustScore: 50, enabled: true, accessState: "available" },
          { id: "c2", title: "备用频道", trustScore: 40, enabled: false, accessState: "available" },
        ];
      }
      if (pathname.endsWith("/options") || pathname.endsWith("/media-options")) return [];
      return {};
    })();
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
});

const routes = [
  "/dashboard", "/subscriptions", "/subscriptions/sub-1", "/library", "/library/media-1",
  "/resources", "/resources/res-1", "/jobs", "/jobs/job-1", "/maintenance",
  "/config?section=services", "/config?section=runtime",
];

/**
 * 同名同目标是允许的：读屏念出两遍，按下去是同一件事。只有名字一样、按下去不
 * 一样才是缺陷——那时用户没有任何办法分辨。放行的每一条都要写清楚为什么。
 */
const allowed = new Map<string, string>([
  ["115 网盘", "目录未配置时的提示里有一条指向 115 面板的链接，和左侧目录项同名同目标"],
]);

/**
 * 一屏上不该有两个名字一样、按下去不一样的控件。
 *
 * 这条最容易在手机上破：底栏比桌面多一整排按钮，页头的溢出菜单和底栏的导航
 * 按钮都写着「更多」，读屏念出来一模一样。桌面上跑不出来，所以只在桌面验收
 * 的改动会一路带着这个问题上线。
 */
test("一屏之内没有名字一样、去处不一样的控件", async ({ page }, testInfo) => {
  const report: string[] = [];
  for (const route of routes) {
    await page.goto(route);
    await page.waitForTimeout(400);
    const dupes = await page.evaluate(() => {
      const focusable = Array.from(document.querySelectorAll<HTMLElement>(
        'a[href], button, input, select, textarea, [tabindex]:not([tabindex="-1"])',
      )).filter((node) => node.getClientRects().length > 0);
      const name = (node: HTMLElement) => {
        const aria = node.getAttribute("aria-label");
        if (aria) return aria.trim();
        const by = node.getAttribute("aria-labelledby");
        if (by) return (document.getElementById(by)?.textContent || "").trim();
        return (node.textContent || node.getAttribute("title") || "").replace(/\s+/g, " ").trim();
      };
      const seen = new Map<string, HTMLElement[]>();
      for (const node of focusable) {
        // 内容面板用选中标签的名字供读屏定位，Tab 可进入面板阅读。
        if (node.getAttribute("role") === "tabpanel") {
          const tab = document.getElementById(node.getAttribute("aria-labelledby") || "");
          if (tab?.matches('[role="tab"][aria-selected="true"]') &&
              focusable.includes(tab) && tab.getAttribute("aria-controls") === node.id) continue;
        }
        const key = name(node);
        if (!key) continue;
        seen.set(key, [...(seen.get(key) || []), node]);
      }
      return [...seen.entries()]
        .filter(([, nodes]) => nodes.length > 1)
        .map(([key, nodes]) => `${key}  ×${nodes.length}  [${nodes.map((n) => n.tagName.toLowerCase() + (n.className ? "." + String(n.className).split(" ")[0] : "")).join(", ")}]`);
    });
    for (const dupe of dupes) {
      const name = dupe.split("  ×")[0];
      if (!allowed.has(name)) report.push(`${route} → ${dupe}`);
    }
    if (route === "/maintenance" || route.startsWith("/config?section=")) {
      const name = route === "/maintenance" ? "maintenance" : new URLSearchParams(route.split("?")[1]).get("section");
      await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true });
    }
  }
  expect(report, report.join("\n")).toEqual([]);
});

test("同名的两个网盘操作有各自明确的目标，展开不发送云盘操作", async ({page}) => {
  const writes:string[]=[];
  page.on("request",req=>{if(!["GET","HEAD"].includes(req.method()))writes.push(req.method());});
  await page.route("**/api/v1/drives", route=>route.fulfill({json:[
    {id:"fixture-1",name:"家庭云盘",loginApp:"web",cookieConfigured:true,capabilities:null},
    {id:"fixture-2",name:"家庭云盘",loginApp:"web",cookieConfigured:false,capabilities:null},
  ]}));
  await page.goto("/system/config/115");
  const rows=page.locator(".drive-row");
  await expect(rows).toHaveCount(2);
  await rows.nth(0).getByText("更换登录",{exact:true}).click();
  for(let i=0;i<2;i++) {
    const row=rows.nth(i), target=`家庭云盘（第 ${i+1} 项）`;
    const inspect=row.getByRole("button",{name:`检查能力：${target}`,exact:true});
    const rescan=row.getByRole("button",{name:`重新扫码：${target}`,exact:true});
    await expect(inspect).toHaveText("检查能力");
    await expect(rescan).toHaveText("重新扫码");
    await expect(row.getByRole("combobox",{name:target+" 登录端",exact:true})).toBeVisible();
  }
  expect(writes).toEqual([]);
});
