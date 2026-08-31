import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ConfigurationPage, legacyConfigPath } from "../pages/ConfigurationPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function mount(entry: string) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/v1/settings") return response({});
    if (path === "/api/v1/drives") return response([]);
    if (path === "/api/v1/drives/115/risk-status") return response([]);
    return response({});
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <ConfigurationPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("配置中心信息架构", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("九个分区平铺成一层目录，不再套第二层分段", async () => {
    mount("/config?tab=paths");

    expect(screen.getByRole("heading", { name: "配置中心" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "基础路径" })).toHaveClass("active");
    // 「服务连接 / 运行设置」从可点的一级分段降成目录里的小标题：它们是分组名，
    // 不是能停留的页面——原先两层分段长得几乎一样，层级根本读不出来。
    expect(screen.queryByRole("button", { name: "运行设置" })).toBeNull();
    expect(screen.queryByRole("button", { name: "服务连接" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "115 网盘" }));
    expect(await screen.findByText("暂无网盘")).toBeInTheDocument();
  });

  it("Telegram 拆成账号与频道两页，安全状态不再是一页", async () => {
    mount("/config?tab=telegram");

    expect(screen.getByRole("button", { name: "Telegram 账号" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "资源频道" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "安全状态" })).toBeNull();
  });

  it("旧的分区书签落到那个分区的第一项", async () => {
    mount("/config?section=runtime");

    expect(await screen.findByRole("button", { name: "基础路径" })).toHaveClass("active");
  });

  it("已经删掉的页签不会把书签甩进 115", () => {
    expect(legacyConfigPath("security", "paths")).toBe("/config?tab=paths");
    expect(legacyConfigPath(null, "115")).toBe("/config?tab=115");
    expect(legacyConfigPath("pansou", "115")).toBe("/config?tab=pansou");
  });
});
