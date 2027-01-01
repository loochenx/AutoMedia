import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../features/jobs/pages/JobsPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    headers: { "Content-Type": "application/json" },
  });
}

function mount({ count = 1, state = "done", result = { hiddenJobs: 1, deletedJobs: 0, hiddenMediaTasks: 0 } } = {}) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/v1/jobs/summary") return response({ clearableCount: count });
    if (path.startsWith("/api/v1/jobs?")) return response({ items: [], nextCursor: null });
    if (path === "/api/v1/jobs/clear-completed" && init?.method === "POST") {
      count = 0;
      return response({ ...result, clearedAt: "now" });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={queryClient}>
    <MemoryRouter initialEntries={[`/jobs?state=${state}`]}><JobsPage /></MemoryRouter>
  </QueryClientProvider>);
  return () => fetchMock.mock.calls.filter(([input, init]) =>
    input === "/api/v1/jobs/clear-completed" && init?.method === "POST");
}

async function openClearMenu() {
  fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
  return screen.findByRole("menuitem", { name: "清理已完成记录" });
}

describe("任务中心清理已完成记录", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("只从处理记录清理，零条禁用且不提交", async () => {
    const writes = mount({ count: 0 });
    const clear = await openClearMenu();
    expect(clear).toBeDisabled();
    fireEvent.click(clear);
    expect(writes()).toHaveLength(0);
  });

  it("进行中没有清理操作", async () => {
    const writes = mount({ state: "running" });
    await screen.findByText("暂无任务");
    expect(screen.queryByRole("button", { name: "更多操作" })).not.toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it("明确隐藏范围，取消不提交，确认后回报实际变化", async () => {
    const writes = mount({ count: 2 });
    const firstClear = await openClearMenu();
    await waitFor(() => expect(firstClear).toBeEnabled());
    fireEvent.click(firstClear);
    const dialog = await screen.findByRole("dialog", { name: "清理已完成记录" });
    expect(dialog).toHaveTextContent("不限当前筛选");
    expect(dialog).toHaveTextContent("操作详情和入库记录保留");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(writes()).toHaveLength(0);
    fireEvent.click(await openClearMenu());
    fireEvent.click(await screen.findByRole("button", { name: "确认清理" }));
    expect(await screen.findByText("已从列表隐藏 1 条记录")).toBeInTheDocument();
    expect(writes()).toHaveLength(1);
    expect(await openClearMenu()).toBeDisabled();
  });

  it("另一页先清理后不虚报成功条数", async () => {
    const writes = mount({ result: { hiddenJobs: 0, deletedJobs: 0, hiddenMediaTasks: 0 } });
    const clear = await openClearMenu();
    await waitFor(() => expect(clear).toBeEnabled());
    fireEvent.click(clear);
    fireEvent.click(await screen.findByRole("button", { name: "确认清理" }));
    expect(await screen.findByText("暂无已完成任务")).toBeInTheDocument();
    expect(writes()).toHaveLength(1);
  });
});
