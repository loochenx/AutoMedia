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

describe("清除失败记录", () => {
  it("没有失败记录时按钮不可点", async () => {
    mount([]);
    const button = await screen.findByRole("button", { name: "清除失败记录" });
    expect(button).toBeDisabled();
  });

  it("确认之后删除失败记录并回报条数", async () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    const fetchMock = mount([], { clearableFailedCount: 4 });
    const button = await screen.findByRole("button", { name: "清除失败记录" });
    // 计数是异步来的，按钮先渲染成禁用；等它亮起来再点。
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(await screen.findByText("已删除 4 条失败记录")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs/clear-failed",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("取消确认就什么都不发", async () => {
    vi.stubGlobal("confirm", vi.fn(() => false));
    const fetchMock = mount([], { clearableFailedCount: 4 });
    const button = await screen.findByRole("button", { name: "清除失败记录" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(fetchMock).not.toHaveBeenCalledWith(
      "/api/v1/jobs/clear-failed",
      expect.anything(),
    );
  });
});
