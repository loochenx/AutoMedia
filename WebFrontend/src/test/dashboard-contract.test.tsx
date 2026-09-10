import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DashboardPage } from "../pages/DashboardPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    headers: { "Content-Type": "application/json" },
  });
}

function stub(payload: { dashboard: unknown; summary: unknown; status: unknown }) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/v1/dashboard") return response(payload.dashboard);
    if (path === "/api/v1/jobs/summary") return response(payload.summary);
    if (path === "/api/v1/system/status") return response(payload.status);
    return response({});
  }));
}

function renderPage() {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter><DashboardPage /></MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("首页读模型契约", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("使用后端的 queueDepth、circuitState 和统一任务摘要", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/dashboard") return response({
        stats: { subscriptions: 3, activeTasks: 4, importedRecently: 14, importedPreviously: 9 },
        nextRun: { id: "emby.sync", at: new Date(Date.now() + 90 * 60_000).toISOString() },
        resources: { resourceCount: 120, availableCount: 80, uncheckedCount: 12, notCheckableCount: 20 },
        connections: {
          pan115: [{ id: "drive-1", name: "家庭 115", credentialConfigured: true, credentialValid: true, circuitState: "closed", queueDepth: 3 }],
          pansou: { configured: true, resourceRefresh: {} },
        },
      });
      if (path === "/api/v1/jobs/summary") return response({
        modules: {
          media: { waitingUser: 2, failed: 1 },
          resources: { waitingUser: 0, failed: 0 },
          sync: { waitingUser: 0, failed: 0 },
          system: { waitingUser: 0, failed: 0 },
        },
      });
      if (path === "/api/v1/system/status") return response({
        components: { database: { ready: true } },
      });
      return response({});
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><DashboardPage /></MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("队列 3")).toBeInTheDocument();
    expect(screen.getByText((_, node) =>
      node?.tagName === "P" && /2\s*个任务等待人工\s*·\s*1\s*个任务失败/.test(node.textContent || ""),
    )).toBeInTheDocument();
    expect(screen.getAllByText("正常", { selector: ".status" }).length).toBeGreaterThan(0);
  });

  // 一排统计块要么在动，要么不该占位置。「等待人工」「失败」为零时是两个
  // 大大的 0，不为零时上面那条需处理已经说过一遍了。
  it("统计块只留会动的四个数字，且各带一个参照系", async () => {
    stub({
      dashboard: {
        stats: { subscriptions: 3, activeTasks: 4, importedRecently: 14, importedPreviously: 9 },
        nextRun: { id: "emby.sync", at: new Date(Date.now() + 90 * 60_000).toISOString() },
        resources: { resourceCount: 120, availableCount: 80, uncheckedCount: 12, notCheckableCount: 20 },
        connections: { pansou: { configured: true, resourceRefresh: {} } },
      },
      summary: { modules: { media: { waitingUser: 2, failed: 1 } } },
      status: { components: { database: { ready: true } } },
    });
    renderPage();

    const stats = Array.from(await screen.findAllByText(/./, { selector: ".stat-label" }));
    expect(stats.map((node) => node.textContent))
      .toEqual(["订阅", "入库任务", "近 7 天入库", "下次计划"]);
    expect(screen.getByText("上一个 7 天 9，多 5")).toBeInTheDocument();
    expect(screen.getByText("2 小时后")).toBeInTheDocument();
    expect(screen.getByText("同步 Emby 媒体库", { selector: ".stat small" })).toBeInTheDocument();
    // 可用率的分母去掉不可检测的那 20 条，否则它只会被稀释成一个不会动的数。
    expect(screen.getByText("80 / 100 条 · 12 条待检测")).toBeInTheDocument();
  });

  it("没有启用中的计划时「下次计划」照样有话说", async () => {
    stub({
      dashboard: { stats: {}, connections: { pansou: {} } },
      summary: { modules: {} },
      status: { components: { database: { ready: true } } },
    });
    renderPage();

    expect(await screen.findByText("没有启用中的定时计划")).toBeInTheDocument();
    expect(screen.getByText("—", { selector: ".stat strong" })).toBeInTheDocument();
  });

  // 五行「运行正常」不是信息，是噪声：全好的时候一行说完就够了。
  it("服务状态全好时收成一行，坏了才把坏的摊开", async () => {
    stub({
      dashboard: { stats: {}, connections: { pansou: {} } },
      summary: { modules: {} },
      status: {
        components: {
          database: { ready: true }, pipeline: { ready: true }, jobWorker: { ready: true },
          scheduler: { ready: true }, redirect: { ready: true },
        },
      },
    });
    renderPage();

    expect(await screen.findByText("内部服务")).toBeInTheDocument();
    expect(screen.getByText("5 个组件全部就绪")).toBeInTheDocument();
    expect(screen.queryByText("数据库")).toBeNull();

    cleanup();
    stub({
      dashboard: { stats: {}, connections: { pansou: {} } },
      summary: { modules: {} },
      status: {
        components: {
          database: { ready: false, lastError: "锁等待超时" }, pipeline: { ready: true },
          jobWorker: { ready: true }, scheduler: { ready: true }, redirect: { ready: true },
        },
      },
    });
    renderPage();

    expect(await screen.findByText("数据库")).toBeInTheDocument();
    expect(screen.getByText("锁等待超时")).toBeInTheDocument();
    expect(screen.getByText("其余 4 个组件正常")).toBeInTheDocument();
    expect(screen.queryByText("媒体流程")).toBeNull();
  });

  // 侧边栏第一项就是订阅，页头再放一个「发现媒体」只是把同一条路走两遍。
  it("页头只留同步 Emby", async () => {
    stub({
      dashboard: { stats: {}, connections: { pansou: {} } },
      summary: { modules: {} },
      status: { components: {} },
    });
    renderPage();

    const header = (await screen.findByRole("heading", { level: 1, name: "首页" }))
      .closest(".page-header");
    expect(Array.from(header?.querySelectorAll("button") || [], (node) => node.textContent))
      .toEqual(["同步 Emby"]);
  });

  // 115 失效由全站告警条播报，它挂在每一页顶上。首页原先又数了一遍同样的三件
  // 事，还另给一个「更新 Cookie」按钮：同一屏、同一件事、两条口径。
  it("需处理只说任务和内部组件，115 交给全站告警条", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/dashboard") return response({
        stats: {},
        connections: {
          pan115: [{ id: "drive-1", name: "家庭 115", credentialConfigured: true, credentialValid: false, circuitState: "open" }],
          pansou: { configured: true, resourceRefresh: {} },
        },
      });
      if (path === "/api/v1/jobs/summary") return response({
        modules: { media: { waitingUser: 0, failed: 2 } },
      });
      if (path === "/api/v1/system/status") return response({
        components: { database: { ready: false, lastError: "锁等待超时" } },
      });
      return response({});
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><DashboardPage /></MemoryRouter>
      </QueryClientProvider>,
    );

    const strip = (await screen.findByText("需处理")).closest("section");
    expect(strip?.textContent).toContain("2 个任务失败");
    expect(strip?.textContent).toContain("1 个内部组件异常");
    expect(strip?.textContent).not.toContain("Cookie");
    expect(strip?.textContent).not.toContain("115");
    expect(screen.getByRole("button", { name: "前往任务中心" })).toBeInTheDocument();
  });

  // 生产上这一行写的是「内部组件 / 无法连接 Telegram，请检查系统设置中的代理
  // 地址」——错误句子说的是 Telegram，标题说的是「内部组件」，因为 componentLabels
  // 里没有这个键，走了兜底。
  it("Telegram 那一行写的是 Telegram，不是「内部组件」", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/dashboard") return response({ stats: {}, connections: { pansou: {} } });
      if (path === "/api/v1/jobs/summary") return response({ modules: {} });
      if (path === "/api/v1/system/status") return response({
        components: {
          telegram: {
            ready: false,
            optional: true,
            lastError: "无法连接 Telegram，请检查系统设置中的代理地址",
          },
        },
      });
      return response({});
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><DashboardPage /></MemoryRouter>
      </QueryClientProvider>,
    );

    const row = (await screen.findByText("无法连接 Telegram，请检查系统设置中的代理地址"))
      .closest("article");
    expect(row?.textContent).toContain("Telegram");
    expect(row?.textContent).not.toContain("内部组件");
  });

  it("只有内部组件异常时不给按钮——明细就在本页下面", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/dashboard") return response({ stats: {}, connections: { pansou: {} } });
      if (path === "/api/v1/jobs/summary") return response({ modules: {} });
      if (path === "/api/v1/system/status") return response({
        components: { database: { ready: false, lastError: "锁等待超时" } },
      });
      return response({});
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><DashboardPage /></MemoryRouter>
      </QueryClientProvider>,
    );

    const strip = (await screen.findByText("需处理")).closest("section");
    expect(strip?.textContent).toContain("1 个内部组件异常");
    expect(strip?.querySelector("button")).toBeNull();
  });
});
