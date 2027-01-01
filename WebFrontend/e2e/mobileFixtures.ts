import type { Page, Route } from "@playwright/test";

export const existingSubscription = {
  id: "sub-1",
  title: "将夜",
  originalTitle: "Ever Night",
  tmdbId: 79008,
  kind: "tv",
  season: 1,
  status: "missing",
  activeTaskCount: 1,
  missingCount: 2,
  enabled: true,
  startEpisode: 1,
  posterURL: null,
  episodes: [
    { season: 1, episode: 1, title: "第一集", status: "completed", aired: true },
    { season: 1, episode: 2, title: "第二集", status: "not_in_library", aired: true },
  ],
  tasks: [],
  prewarm: {},
  resourceRefresh: {},
};

export const createdSubscription = {
  ...existingSubscription,
  id: "sub-created",
  title: "九门",
  originalTitle: "Nine Gates",
  tmdbId: 271016,
  season: 2,
  startEpisode: 3,
  status: "queued",
  activeTaskCount: 0,
  missingCount: 0,
  episodes: [],
};

const discoveryResults = [{
  id: 271016,
  mediaType: "tv",
  title: "九门",
  originalTitle: "Nine Gates",
  year: 2026,
  posterPath: "/nine-gates.jpg",
  posterURL: null,
  subscribed: false,
  subscriptionId: null,
  inLibrary: false,
}];

const discoveryDetail = {
  id: 271016,
  mediaType: "tv",
  title: "九门",
  originalTitle: "Nine Gates",
  overview: "九门众人在迷局中追查真相。",
  posterPath: "/nine-gates.jpg",
  posterURL: null,
  releaseDate: "2026-01-01",
  status: "Returning Series",
  rating: 8.1,
  runtime: 45,
  genres: ["剧情", "悬疑"],
  seasons: [
    { season: 1, episodeCount: 12, name: "第一季" },
    { season: 2, episodeCount: 8, name: "第二季" },
  ],
  subscribed: false,
  subscriptionId: null,
  inLibrary: false,
};

const trackedJob = {
  id: "job:mobile-1",
  module: "media",
  kind: "media_pipeline",
  title: "将夜 S01E02 检索资源",
  source: "subscription",
  state: "running",
  stage: "pending_search",
  function: "search",
  functionLabel: "检索",
  progress: { type: "percent", percent: 30, current: 3, total: 10, unit: "项" },
  createdAt: "2026-10-24T08:00:00+08:00",
  startedAt: "2026-10-24T08:01:00+08:00",
  updatedAt: "2026-10-24T08:02:00+08:00",
  canRetry: false,
  canCancel: true,
};

const sampleTitles = ["繁花", "沿海列车", "明日长街", "无声海岸", "白昼来信", "山川行记", "北方来客", "冬日回声", "空港纪事", "夜色之下", "无人岛", "远山邮局"];
const sampleColors = [
  ["#26334a", "#f8c276"], ["#163934", "#94c9b3"], ["#55384e", "#f0a09d"], ["#213550", "#9bbce4"],
  ["#5b402d", "#f1be8b"], ["#23374b", "#bdd0af"], ["#38384d", "#baa3d7"], ["#3b272d", "#e1a5ad"],
];
const sampleLibrary = sampleTitles.map((title, index) => {
  const [bg, fg] = sampleColors[index % sampleColors.length];
  const tv = index % 3 !== 1;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 360"><rect width="240" height="360" fill="${bg}"/><circle cx="${64 + (index * 25) % 110}" cy="125" r="57" fill="${fg}"/><path d="M0 270 75 157 129 218 196 169 240 245V360H0Z" fill="#141721"/><path d="M0 304 84 255 160 288 240 222V360H0Z" fill="${fg}" opacity=".2"/><text x="120" y="320" text-anchor="middle" fill="${fg}" font-size="20" font-family="sans-serif">${title}</text></svg>`;
  return {
    id: `media-${index + 1}`, title, kind: tv ? "tv" : "movie", productionYear: 2026 - (index % 6),
    status: tv ? (index % 2 ? "partial" : "current_complete") : "complete",
    posterURL: index === sampleTitles.length - 1 ? null : `data:image/svg+xml,${encodeURIComponent(svg)}`,
    presentEpisodeCount: tv ? 8 : 0, expectedEpisodeCount: tv ? 12 : 0, expectedEpisodeCountKnown: tv,
    missingEpisodeCount: tv && index % 2 ? 4 : 0, subscriptionTracked: tv && index % 4 === 0,
  };
});

const settings = {
  tempDir: "/MediaTemp",
  targetDir: "/Media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  httpProxy: "",
  tmdbAPIBaseURL: "https://api.tmdb.org/3",
  tmdbAPIBaseURLChoices: ["https://api.tmdb.org/3", "https://api.themoviedb.org/3"],
  tmdbUseProxy: false,
  tmdbAPIKeyConfigured: true,
  resourcePrewarmScope: "subscriptions",
  organizeDedupeRule: "quality",
  jobRetentionDays: 30,
  taskEventRetentionDays: 0,
  logBufferSize: 2000,
};

const resource = {
  id: "res-1",
  title: "九门 S02",
  displayTitle: "九门（2026）",
  displayName: "九门（2026）· S02E01-E08",
  compactDisplayName: "九门（2026）· S02E01-E08",
  coverageLabel: "S02E01-E08",
  structuredKind: "tv",
  transferType: "share",
  transferLabel: "115 分享",
  shareURL: "https://115.com/s/mobile-e2e",
  providers: ["telegram"],
  sourceCount: 1,
  linkState: "unchecked",
  latestPublishedAt: "2026-10-24T08:00:00+08:00",
};

export type MobileFixtureState = {
  discoveryRequests: string[];
  subscriptionBodies: Array<Record<string, unknown>>;
  settingsBodies: Array<Record<string, unknown>>;
  failNextSubscription: boolean;
  failSystemStatus: boolean;
  longTitles: boolean;
  manySubscriptions: boolean;
  showcase: boolean;
};

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

export async function installMobileFixtures(page: Page): Promise<MobileFixtureState> {
  const state: MobileFixtureState = {
    discoveryRequests: [],
    subscriptionBodies: [],
    settingsBodies: [],
    failNextSubscription: false,
    failSystemStatus: false,
    longTitles: false,
    manySubscriptions: false,
    showcase: false,
  };

  await page.addInitScript(({ job }) => {
    localStorage.setItem("automedia.activeJobs.v1", JSON.stringify([{ id: job.id, addedAt: Date.now() }]));
  }, { job: trackedJob });

  // 这些用例不消费实时事件。204 让 EventSource 停止重连，避免请求落到本机后端。
  await page.route("**/api/v7/events", (route) => route.fulfill({ status: 204 }));
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = decodeURIComponent(url.pathname);
    const method = request.method();

    if (path === "/api/v1/auth/session") return json(route, { authenticated: true, csrfToken: "mobile-e2e", fileReviewScope: "a".repeat(64) });
    if (path === "/api/v1/auth/logout") return json(route, { authenticated: false });
    if (path === "/api/v1/system/connections") return json(route, { pan115: [] });
    if (path === "/api/v1/dashboard") return json(route, {
      stats: { subscriptions: 1, activeTasks: 1, importedRecently: 1, importedPreviously: 0 },
      connections: {
        pan115: [{ id: "drive-1", name: "家庭 115", kind: "pan115", credentialConfigured: true, credentialValid: true, circuitState: "closed", queueDepth: 0 }],
        pansou: { configured: true, resourceRefresh: {} },
      },
      recentImported: [{ id: "task-imported", title: "繁花", season: 1, episode: 8, state: "completed", completedAt: "2026-10-24T07:00:00+08:00" }],
    });
    if (path === "/api/v1/jobs/summary") return json(route, {
      modules: { media: { running: 1, queued: 0, waitingUser: 0, failed: 0 } },
      functions: { search: { running: 1, queued: 0, waitingUser: 0, failed: 0 } },
      queues: [],
    });
    if (path === "/api/v1/jobs/track") return json(route, { items: [trackedJob], missingIds: [] });
    if (path === "/api/v1/notifications" && method === "GET") return json(route, {
      unread: 1,
      items: [{
        id: "job:failed-mobile",
        title: "资源检索失败",
        functionLabel: "检索",
        updatedAt: "2026-10-24T08:00:00+08:00",
        unread: true,
        error: { code: "readtimeout", message: "PanSou 读取超时" },
      }],
      conditions: [],
    });
    if (path === "/api/v1/notifications/read") return json(route, { unread: 0, readBefore: "2026-10-24T08:00:00+08:00" });

    if (path === "/api/v1/subscriptions" && method === "GET") return json(route, state.manySubscriptions ? Array.from({ length: 120 }, (_, index) => ({ ...existingSubscription, id: `sub-${index + 1}`, title: `将夜 ${index + 1}` })) : [existingSubscription]);
    if (path === "/api/v1/subscriptions/create-only" && method === "POST") {
      state.subscriptionBodies.push(request.postDataJSON() as Record<string, unknown>);
      if (state.failNextSubscription) {
        state.failNextSubscription = false;
        return json(route, { detail: "订阅创建失败，请重试" }, 503);
      }
      return json(route, { ...createdSubscription, restored: false, jobId: "job-create-subscription" }, 201);
    }
    if (path === "/api/v1/subscriptions/sub-1") return json(route, { ...existingSubscription, title: state.longTitles ? "这是一部标题很长的剧集：从第一季开始追到最后一集，再查看所有分集进度与入库结果" : existingSubscription.title });
    if (path === "/api/v1/subscriptions/sub-created") return json(route, createdSubscription);
    if (/^\/api\/v1\/subscriptions\/sub-\d+$/.test(path)) return json(route, { ...existingSubscription, id: path.split("/").at(-1) });
    if (path.endsWith("/season-aliases")) return json(route, { aliases: [], siblings: [], self: null, pendingSeasons: [], probe: {} });

    if (path === "/api/v1/discovery/search") {
      state.discoveryRequests.push(url.search);
      return json(route, discoveryResults);
    }
    if (path === "/api/v1/discovery/tv/271016") return json(route, discoveryDetail);

    if (path === "/api/v1/system/status") {
      if (state.failSystemStatus) return json(route, { detail: "服务状态暂时不可用" }, 503);
      return json(route, { components: { database: { ready: true, disabled: false }, scheduler: { ready: true, disabled: false } } });
    }
    if (path === "/api/v1/settings" && method === "GET") return json(route, Object.assign({}, settings, ...state.settingsBodies));
    if (path === "/api/v1/settings" && method === "PATCH") {
      const body = request.postDataJSON() as Record<string, unknown>;
      state.settingsBodies.push(body);
      return json(route, { ...settings, ...body, status: "ok" });
    }
    if (path === "/api/v1/drives") return json(route, [{
      id: "drive-1", name: "家庭 115", kind: "pan115", isDefault: true,
      cookieConfigured: true, credentialConfigured: true, credentialValid: true,
    }]);

    if (path === "/api/v1/resources/stats") return json(route, {
      resourceCount: 1, availableCount: 0, uncheckedCount: 1,
      suspectedCount: 0, permanentInvalidCount: 0,
      latestResourceAt: "2026-10-24T08:00:00+08:00",
      latestTelegramSyncAt: "2026-10-24T08:00:00+08:00",
    });
    if (path === "/api/v1/resources") return json(route, { items: [resource], nextCursor: null, total: 1 });
    if (path === "/api/v1/resources/res-1") return json(route, { ...resource, mediaBindings: [], validationEvents: [], origins: [] });
    if (path === "/api/v1/resources/media-options") return json(route, []);
    if (path === "/api/v1/telegram/stats") return json(route, { channelCount: 1, channelHealth: "ok", lastSyncedAt: "2026-10-24T08:00:00+08:00" });

    if (path === "/api/v1/operations") return json(route, { items: [] });
    if (path === "/api/v1/assets/overview") return json(route, { roots: [], activeJobs: [], recentJobs: [], configuredPath: "/media" });
    if (path === "/api/v1/temp-import/runs/latest") return json(route, { runId: null });
    if (path === "/api/v1/temp-import/previews/history-1") return json(route, { state: "completed", total: 0, items: [] });
    if (path === "/api/v1/drives/115/risk-status") return json(route, []);
    if (path === "/api/v1/player-subscriptions/devices") return json(route, []);
    if (path === "/api/v1/player-subscriptions") return json(route, { name: "AutoMedia", username: "luochen", runtimeStatus: "disabled", secureTransport:true, autoFollow:false, storedEnabled: false, storedAllowRemove: false, enabled: false, allowRemove: false, tokenLifetimeDays: 30 });
    if (path === "/api/v1/telegram/index/status") return json(route, { state: "idle", channels: [] });
    if (path.startsWith("/api/v1/telegram/access-codes/") && path.endsWith("/status")) return json(route, { state: "idle", missingOrigins: 0 });
    if (path === "/api/v1/jobs/job:mobile-1") return json(route, { ...trackedJob, events: [], children: [], relatedTasks: [] });
    if (path === "/api/v1/library/media-1") return json(route, {
      ...sampleLibrary[0], expectedEpisodeCount: 8, subscriptionTracked: true,
      overview: "在城市灯火与四季更迭之间，一群老朋友重新相遇，寻找各自的归途。",
      episodes: [{ season: 1, episode: 8, title: "第八集", status: "in_library" }],
    });

    if (path === "/api/v1/library") return json(route, { items: state.showcase ? sampleLibrary : [], nextCursor: null, total: state.showcase ? sampleLibrary.length : 0 });
    if (path === "/api/v1/library/options") return json(route, []);
    if (path === "/api/v1/jobs") return json(route, { items: state.showcase ? [trackedJob] : [], nextCursor: null, total: state.showcase ? 1 : 0 });
    if (path === "/api/v1/logs") return json(route, { items: [], nextCursor: null, total: 0 });
    if (path === "/api/v1/servers") return json(route, []);
    if (path === "/api/v1/telegram/account") return json(route, { status: "authorized" });
    if (path === "/api/v1/telegram/channels") return json(route, []);
    // This fixture represents a clean install, without restored historical
    // records. A failed read is not an empty list; keep all other URLs 404.
    if (method === "GET" && [
      "/api/v1/config/disabled-recovery/telegram_channels",
      "/api/v1/config/disabled-recovery/external_sources",
      "/api/v1/config/disabled-recovery/operation_schedule",
      "/api/v1/config/disabled-recovery/inventory_schedule",
    ].includes(path)) return json(route, []);

    return json(route, { detail: `E2E fixture 未覆盖 ${method} ${path}` }, 404);
  });

  return state;
}
