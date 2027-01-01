import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigurationPage } from "../features/system/pages/ConfigurationPage";
import { legacyConfigTab } from "../features/system/config/configPaths";

function response(payload: unknown) { return new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } }); }
function mount(entry: string) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => response(String(input) === "/api/v1/drives" ? [] : String(input) === "/api/v1/settings" ? {tempDir:""} : {})));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/system/config/:tab?" element={<ConfigurationPage />} />
        <Route path="/config" element={<ConfigurationPage />} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>);
}

describe("配置中心信息架构", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("经维护进入，切换配置后仍能返回原事项；外部地址不生成返回链接", async () => {
    mount("/system/config/telegram?return=maintenance&operation=telegram.index.recent");
    const picker = screen.getByRole("combobox", { name: "配置项" });
    fireEvent.change(picker, { target: { value: "network" } });
    expect(await screen.findByRole("link", { name: "返回维护事项" })).toHaveAttribute("href", "/system/maintenance?operation=telegram.index.recent");
    expect(screen.getByRole("link", { name: "Telegram 账号" })).toHaveAttribute("href", "/system/config/telegram?return=maintenance&operation=telegram.index.recent");
    cleanup();
    mount("/system/config/telegram?return=maintenance&operation=https://outside.invalid");
    expect(screen.queryByRole("link", { name: "返回维护事项" })).toBeNull();
  });

  it("默认打开 115 网盘，服务连接和运行参数可直接切换", async () => {
    mount("/system/config");
    expect(screen.getByRole("heading", { name: "配置中心" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "115 网盘" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "115 网盘", current: "page" })).toHaveAttribute("href", "/system/config/115");
    const picker = screen.getByRole("combobox", { name: "配置项" });
    expect(picker).toHaveValue("115");
    fireEvent.change(picker, { target: { value: "paths" } });
    expect(await screen.findByText("115 网盘目录")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "基础路径", current: "page" })).toHaveAttribute("href", "/system/config/paths");
  });

  it("保留旧分区与页签的配置链接", async () => {
    mount("/config?section=runtime");
    expect(screen.getByRole("combobox", { name: "配置项" })).toHaveValue("paths");
    expect(await screen.findByText("115 网盘目录")).toBeInTheDocument();
    expect(legacyConfigTab("security", "paths")).toBe("paths");
    expect(legacyConfigTab(null, "115")).toBe("115");
    expect(legacyConfigTab("pansou", "115")).toBe("pansou");
  });
});
