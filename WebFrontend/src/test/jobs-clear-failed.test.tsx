import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../features/jobs/pages/JobsPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function mount(items: unknown[], summary: Record<string, unknown> = {}, moreJobs = 0) {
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
      return response({ deletedJobs: 0, hiddenJobs: 4 + moreJobs, hiddenMediaTasks: 0 });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs?state=done"]}>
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
    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    const button = await screen.findByRole("menuitem", { name: "清除失败记录" });
    expect(button).toBeDisabled();
  });

  it("确认对话框画在页面里，不依赖原生 confirm", async () => {
    // 原生 confirm 在部分环境里被直接判为「取消」，点了像没反应；
    // 这里刻意把它换成会抛的实现，确认这条路已经不再经过它。
    vi.stubGlobal("confirm", () => { throw new Error("不应该再用原生 confirm"); });
    const fetchMock = mount([], { clearableFailedCount: 4 });
    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    const button = await screen.findByRole("menuitem", { name: "清除失败记录" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);

    expect(await screen.findByText(/从列表隐藏 4 条失败记录/)).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalledWith(
      "/api/v1/jobs/clear-failed", expect.anything(),
    );

    fireEvent.click(screen.getByRole("button", { name: "确认清除" }));
    expect(await screen.findByText("已从列表隐藏 4 条失败记录")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs/clear-failed",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("媒体失败记录可清除，并明确保留订阅历史和重试能力", async () => {
    const fetchMock = mount([], { clearableFailedCount: 26 }, 22);
    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "清除失败记录" }));
    expect(await screen.findByText(/作业详情、转存记录和原有重试入口保留/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认清除" }));
    expect(await screen.findByText("已从列表隐藏 26 条失败记录")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/jobs/clear-failed", expect.objectContaining({ method: "POST" }));
  });

  it("取消就什么都不发", async () => {
    const fetchMock = mount([], { clearableFailedCount: 4 });
    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    const button = await screen.findByRole("menuitem", { name: "清除失败记录" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    fireEvent.click(await screen.findByRole("button", { name: "取消" }));

    await waitFor(() =>
      expect(screen.queryByText(/从列表隐藏 4 条失败记录/)).not.toBeInTheDocument());
    expect(fetchMock).not.toHaveBeenCalledWith(
      "/api/v1/jobs/clear-failed", expect.anything(),
    );
  });
});
