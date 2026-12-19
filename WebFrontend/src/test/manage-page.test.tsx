import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ModuleSections, registerSectionPrefetch } from "../app/shell/ModuleSections";
import { fetchUpdateStatus, updateQueryKey, updateStatusFreshMs } from "../features/system/updates/model";
import { SystemStatusPage } from "../features/system/pages/ManagePage";

function response(payload: unknown) { return new Response(JSON.stringify(payload), { headers: { "Content-Type": "application/json" } }); }

registerSectionPrefetch("/system/updates", (client) => {
  void client.prefetchQuery({
    queryKey: updateQueryKey,
    queryFn: ({ signal }) => fetchUpdateStatus(signal),
    staleTime: updateStatusFreshMs,
  });
});

function mount() {
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/system/status"]}>
      <Routes><Route element={<ModuleSections module="system" />}><Route path="/system/status" element={<SystemStatusPage />} /></Route></Routes>
    </MemoryRouter>
  </QueryClientProvider>);
}

describe("系统状态", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("展示服务状态、任务待处理入口与真实的最近入库记录", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/system/status") return response({ components: { database: { ready: true }, telegram: { ready: false, lastError: "technical error" } } });
      if (String(input) === "/api/v1/jobs/summary") return response({ attentionCount: 3, modules: { system: { queued: 1, running: 0 } } });
      return response({ connections: { pansou: { configured: true } }, recentImported: [
        { id: "done", title: "已完成电影", state: "completed", completedAt: "2026-10-24T08:00:00Z" },
        { id: "unknown", title: "未知状态", state: "pending_search" },
      ] });
    });
    vi.stubGlobal("fetch", fetchMock);
    mount();
    expect(await screen.findByText("Telegram")).toBeInTheDocument();
    expect(screen.getByText("暂不可用")).toBeInTheDocument();
    expect(screen.queryByText("technical error")).toBeNull();
    expect(screen.getByText("1 项服务可用")).toBeVisible();
    expect(screen.getByRole("link", { name: "查看异常日志" })).toHaveAttribute("href", "/system/logs");
    expect(await screen.findByRole("link", { name: "3 个任务需要处理" })).toHaveAttribute("href", "/jobs/inbox");
    expect(screen.getByRole("link", { name: "1 个任务运行或排队" })).toHaveAttribute("href", "/jobs/queue?state=running");
    expect(await screen.findByText("已完成电影")).toBeInTheDocument();
    expect(screen.queryByText("未知状态")).toBeNull();
    expect(fetchMock.mock.calls.some(([input]) => String(input) === "/api/v1/subscriptions")).toBe(false);
  });

  it("服务可连接时仍显示来源同步延误，不把服务故障与过期索引混为一谈", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/system/status")) return response({ components: { database: { ready: true }, telegram: { ready: true } } });
      if (String(input).endsWith("/dashboard")) return response({ connections: { telegram: {
        channelCount: 2, channelHealth: "ok", lastSyncedAt: "2020-01-01T00:00:00Z",
      } } });
      return response({});
    });
    vi.stubGlobal("fetch", fetchMock);
    mount();
    expect(await screen.findByText("2 项服务可用")).toBeVisible();
    expect(await screen.findByText("Telegram 频道未及时更新")).toBeVisible();
    expect(screen.getByRole("link", { name: "查看频道" })).toHaveAttribute("href", "/system/config/channels");
    expect(fetchMock.mock.calls.map(([url]) => String(url))).not.toContain("/api/v1/telegram/stats");
  });

  it("服务查询失败时仍可打开配置和计划，也可预取更新状态", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/system/status") return new Response("失败", { status: 500 });
      return response({});
    });
    vi.stubGlobal("fetch", fetchMock);
    mount();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    const nav = within(screen.getByRole("navigation", { name: "系统分区" }));
    expect(nav.getByRole("link", { name: "状态", current: "page" })).toHaveAttribute("href", "/system/status");
    expect(nav.getByRole("link", { name: "配置" })).toHaveAttribute("href", "/system/config");
    expect(nav.getByRole("link", { name: "计划与维护" })).toHaveAttribute("href", "/system/maintenance");
    const updates = nav.getByRole("link", { name: "更新" });
    expect(updates).toHaveAttribute("href", "/system/updates");
    fireEvent.focus(updates);
    await vi.waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input) === "/api/v1/system/updates")).toBe(true));
  });
});
