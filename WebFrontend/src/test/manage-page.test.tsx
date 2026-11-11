import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ManagePage } from "../pages/ManagePage";

function response(payload: unknown) { return new Response(JSON.stringify(payload), { headers: { "Content-Type": "application/json" } }); }
describe("管理页", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
  it("按目的分组提供维护入口和服务状态", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/system/status") return response({ components: { database: { ready: true }, telegram: { ready: false, lastError: "无法连接" } } });
      if (String(input) === "/api/v1/jobs/summary") return response({ modules: { system: { queued: 1, running: 0 } } });
      return response({ connections: { pansou: { configured: true } } });
    }));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><ManagePage /></MemoryRouter></QueryClientProvider>);
    expect(await screen.findByRole("link", { name: /资源检索/ })).toHaveAttribute("href", "/resources");
    expect(screen.getByRole("link", { name: /运行日志/ })).toHaveAttribute("href", "/jobs?view=logs");
    expect(await screen.findByText("Telegram")).toBeInTheDocument();
    expect(screen.getByText("无法连接")).toBeInTheDocument();
  });

  it("服务状态查询失败时仍保留全部管理入口，并标记其他查询结果为未知", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/system/status") return new Response("失败", { status: 500 });
      if (String(input) === "/api/v1/jobs/summary") return response({});
      return response({});
    }));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><ManagePage /></MemoryRouter></QueryClientProvider>);
    expect(await screen.findByRole("link", { name: /配置中心/ })).toHaveAttribute("href", "/config");
    expect(await screen.findByText("PanSou 状态未知")).toBeInTheDocument();
    expect(screen.getByText("任务状态未知")).toBeInTheDocument();
  });
});
