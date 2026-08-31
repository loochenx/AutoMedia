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

describe("首页读模型契约", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("使用后端的 queueDepth、circuitState 和统一任务摘要", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/dashboard") return response({
        stats: { subscriptions: 3, activeTasks: 4 },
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
