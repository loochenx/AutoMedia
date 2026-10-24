import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigurationPage, legacyConfigPath } from "../pages/ConfigurationPage";

function response(payload: unknown) { return new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } }); }
function mount(entry: string) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => response(String(input) === "/api/v1/drives" ? [] : {})));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter initialEntries={[entry]}><ConfigurationPage /></MemoryRouter></QueryClientProvider>);
}

describe("配置中心信息架构", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("根路径先显示服务连接和运行参数目录", () => {
    mount("/config");
    expect(screen.getByRole("heading", { name: "配置中心" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "服务连接" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "运行参数" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "115 网盘" })).toHaveAttribute("href", "/config?tab=115");
    expect(screen.getByRole("link", { name: "基础路径" })).toHaveAttribute("href", "/config?tab=paths");
  });

  it("页签保留原面板和返回配置中心入口", async () => {
    mount("/config?tab=paths");
    expect(screen.getByRole("heading", { name: "基础路径" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "返回配置中心" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "配置分区" })).toBeInTheDocument();
    expect(await screen.findByText("115 网盘目录")).toBeInTheDocument();
  });

  it("旧分区地址仍落到各自首个页签，旧重定向规则不变", () => {
    mount("/config?section=runtime");
    expect(screen.getByRole("heading", { name: "基础路径" })).toBeInTheDocument();
    expect(legacyConfigPath("security", "paths")).toBe("/config?tab=paths");
    expect(legacyConfigPath(null, "115")).toBe("/config?tab=115");
    expect(legacyConfigPath("pansou", "115")).toBe("/config?tab=pansou");
  });
});
