import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../pages/JobsPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function job(overrides: Record<string, unknown>) {
  return {
    id: "job:x", module: "system", title: "全部订阅缺集核对", state: "queued",
    functionLabel: "系统作业", stage: "reconcile", source: "scheduled",
    canRetry: false, canCancel: false, ...overrides,
  };
}

function mount(items: unknown[], summary: Record<string, unknown> = {}) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/v1/jobs/summary") {
      return response({
        clearableCount: 0, clearableFailedCount: 0,
        modules: { media: {}, resources: {}, sync: {}, system: {} },
        ...summary,
      });
    }
    if (path.startsWith("/api/v1/jobs?")) return response({ items, nextCursor: null });
    if (path === "/api/v1/jobs/clear-failed" && init?.method === "POST") {
      return response({ deletedJobs: 4 });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs"]}>
        <JobsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

beforeEach(() => {
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
});

// 先卸载组件再还原全局：否则上一条用例残留的查询会在还原之后重新渲染，
// 组件读 localStorage 时它已经不是我们塞的那个了。
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("任务中心进度条", () => {

  it("只有正在跑的作业画进度条", async () => {
    mount([job({
      id: "job:running", state: "running",
      progress: { current: 1, total: 3, unit: "订阅", percent: 33 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).not.toBeNull();
    expect(screen.getByText("1/3 订阅")).toBeInTheDocument();
  });

  it("失败作业改说停在哪里，不再画一条不会动的进度条", async () => {
    mount([job({
      id: "job:failed", state: "failed",
      error: { code: "readtimeout", message: "readtimeout" },
      progress: { current: 1, total: 3, unit: "订阅", percent: 33 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).toBeNull();
    expect(screen.getByText(/中断于 1\/3 订阅/)).toBeInTheDocument();
  });

  it("一步都没跑的终态作业不留任何进度痕迹", async () => {
    mount([job({
      id: "job:none", state: "failed",
      progress: { current: 0, total: 2, unit: "订阅", percent: 0 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).toBeNull();
    expect(screen.queryByText(/0\/2/)).toBeNull();
  });
});
