import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DashboardPage } from "../pages/DashboardPage";

function response(payload: unknown) { return new Response(JSON.stringify(payload), { headers: { "Content-Type": "application/json" } }); }
function mount() {
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><DashboardPage /></MemoryRouter></QueryClientProvider>);
}

describe("首页", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("将失败和等待人工按处理优先级列出，并跳到任务中心", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/dashboard") return response({ recentImported: [] });
      if (String(input) === "/api/v1/jobs/summary") return response({ modules: { media: { failed: 2, waitingUser: 1 } } });
      return response([]);
    }));
    mount();
    const first = await screen.findByRole("button", { name: /2 个任务失败/ });
    expect(first).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /1 个任务等待人工/ })).toBeInTheDocument();
    fireEvent.click(first);
    expect(screen.getByText("订阅进度")).toBeInTheDocument();
  });

  it("主操作进入添加订阅，并只展示已完成的真实入库记录", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/dashboard") return response({ recentImported: [
        { id: "done", title: "已完成电影", state: "completed", completedAt: "2026-10-24T08:00:00Z" },
        { id: "unknown", title: "未知状态", state: "pending_search" },
      ] });
      if (String(input) === "/api/v1/jobs/summary") return response({ modules: {} });
      return response([]);
    }));
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "添加订阅" }));
    expect(screen.getByText("已完成电影")).toBeInTheDocument();
    expect(screen.queryByText("未知状态")).toBeNull();
    expect(screen.queryByText(/后端返回/)).toBeNull();
  });

  it("订阅状态按完成、暂停和可确认缺集显示，不补造缺集数", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/dashboard") return response({ recentImported: [] });
      if (String(input) === "/api/v1/jobs/summary") return response({ modules: {} });
      return response([
        { id: "done", title: "已完成", kind: "tv", enabled: true, activeTaskCount: 0, taskCount: 0, status: "complete" },
        { id: "paused", title: "已暂停", kind: "tv", enabled: false, activeTaskCount: 0, taskCount: 0, status: "partial" },
        { id: "missing", title: "待核对", kind: "tv", enabled: true, activeTaskCount: 0, taskCount: 0, status: "partial", missingCount: null },
        { id: "counted", title: "缺集", kind: "tv", enabled: true, activeTaskCount: 0, taskCount: 0, status: "partial", missingCount: 3 },
      ]);
    }));
    mount();
    expect(await screen.findByText("已完成", { selector: ".status" })).toBeInTheDocument();
    expect(screen.getByText("已暂停", { selector: ".status" })).toBeInTheDocument();
    expect(screen.getByText("缺集", { selector: ".status" })).toBeInTheDocument();
    expect(screen.getByText("缺 3 集")).toBeInTheDocument();
    expect(screen.queryByText("缺 0 集")).toBeNull();
  });
});
