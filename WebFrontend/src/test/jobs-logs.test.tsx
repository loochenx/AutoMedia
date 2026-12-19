import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ModuleSections } from "../app/shell/ModuleSections";
import { JobsPage } from "../features/jobs/pages/JobsPage";
import { ManagePage, SystemLogsPage, SystemStatusPage } from "../features/system/pages/ManagePage";

function mount(entry = "/jobs") {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    const payload = path === "/api/v1/telegram/index/status"
      ? {jobId:"fixture", bodyLinkCount:263, rawLink:"https://sensitive.invalid/private"} : path.startsWith("/api/v1/logs")
      ? { items: [{ timestamp: "2026-08-31T21:03:00+08:00", level: "ERROR", category: "job_center", message: "转存失败" }] }
      : path.startsWith("/api/v1/jobs?")
        ? { items: [], nextCursor: null }
        : {
          clearableCount: 0, clearableFailedCount: 0,
          modules: {}, functions: {}, queue: {},
        };
    return new Response(JSON.stringify(payload), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/jobs" element={<JobsPage />} />
          <Route path="/manage" element={<ManagePage />} />
          <Route element={<ModuleSections module="system" />}>
            <Route path="/system/status" element={<SystemStatusPage />} />
            <Route path="/system/logs" element={<SystemLogsPage />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

const called = (fetchMock: ReturnType<typeof mount>, prefix: string) =>
  fetchMock.mock.calls.some(([input]) => String(input).startsWith(prefix));

beforeEach(() => {
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("系统的运行日志", () => {
  it("任务队列不重复展示或加载系统日志", async () => {
    const fetchMock = mount();
    await screen.findByText("待我处理");
    expect(called(fetchMock, "/api/v1/logs")).toBe(false);
    expect(screen.queryByRole("link", { name: "运行日志" })).not.toBeInTheDocument();
  });

  it("系统状态只在进入日志后加载日志，并可返回系统状态", async () => {
    const fetchMock = mount("/manage");
    await screen.findByRole("heading", { name: "系统状态" });
    expect(called(fetchMock, "/api/v1/logs")).toBe(false);
    fireEvent.click(screen.getByRole("link", { name: "查看运行日志" }));
    expect(await screen.findByText("转存失败")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "状态" }));
    expect(await screen.findByRole("heading", { name: "系统状态" })).toBeInTheDocument();
  });

  it("旧任务日志地址仍可用且不轮询作业队列", async () => {
    const fetchMock = mount("/jobs?view=logs");
    await screen.findByText("转存失败");

    expect(called(fetchMock, "/api/v1/jobs?")).toBe(false);
    expect(called(fetchMock, "/api/v1/jobs/summary")).toBe(false);
    // 清空已完成只对队列说得通，日志页签上没有它的位置。
    expect(screen.queryByRole("button", { name: /清空已完成/ })).toBeNull();
  });

  it("默认只看异常，选择全部级别后保留原有完整日志入口", async () => {
    const fetchMock = mount("/jobs?view=logs");
    await screen.findByText("转存失败");
    expect(called(fetchMock, "/api/v1/logs?level=problems&")).toBe(true);
    fireEvent.click(screen.getByRole("button", {name: "全部级别"}));
    await waitFor(() => expect(called(fetchMock, "/api/v1/logs?level=&")).toBe(true));
  });

  it("显式进入索引诊断只读最新本地快照，不输出原始链接或伪装为单项作业日志", async () => {
    const request = mount("/jobs?view=logs&diagnostic=telegram-index");
    expect(await screen.findByText("263")).toBeVisible();
    expect(screen.getByText("最近一次频道索引")).toBeVisible();
    expect(screen.getByText(/下方为全站日志/)).toBeVisible();
    expect(screen.queryByText(/sensitive.invalid/)).toBeNull();
    expect(called(request, "/api/v1/telegram/index/status")).toBe(true);
  });

  it("带时间窗进来时说明只看这一段，并且能退回全部", async () => {
    const fetchMock = mount(
      "/jobs?view=logs&since=2026-08-31T13:00:00%2B00:00&until=2026-08-31T13:07:00%2B00:00",
    );

    await waitFor(() => expect(called(
      fetchMock,
      "/api/v1/logs?level=&category=&limit=200&since=2026-08-31T13%3A00%3A00%2B00%3A00",
    )).toBe(true));
    expect(screen.getByRole("status").textContent).toContain("只看");

    fireEvent.click(screen.getByRole("button", { name: /看全部/ }));

    // 前缀匹配在这里会自己骗自己——带时间窗的那条 URL 也以它开头。
    await waitFor(() => expect(fetchMock.mock.calls.some(
      ([input]) => String(input) === "/api/v1/logs?level=&category=&limit=200",
    )).toBe(true));
    expect(screen.queryByText(/只看/)).toBeNull();
  });
});
