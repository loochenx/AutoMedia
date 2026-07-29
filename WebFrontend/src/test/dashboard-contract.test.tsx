import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DashboardPage } from "../pages/DashboardPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    headers: { "Content-Type": "application/json" },
  });
}

describe("首页读模型契约", () => {
  afterEach(() => vi.unstubAllGlobals());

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

    expect(await screen.findByText("3 个请求排队")).toBeInTheDocument();
    expect(screen.getByText((_, node) =>
      node?.tagName === "P" && /2\s*个任务等待人工\s*·\s*1\s*个任务失败/.test(node.textContent || ""),
    )).toBeInTheDocument();
    expect(screen.getAllByText("正常", { selector: ".status" }).length).toBeGreaterThan(0);
  });
});
