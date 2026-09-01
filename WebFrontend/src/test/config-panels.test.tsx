import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Emby, TelegramChannels } from "../pages/configServices";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(panel: ReactNode, routes: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    return response(path in routes ? routes[path] : {});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config"]}>{panel}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const server = { id: "s1", name: "家庭 Emby", url: "http://192.168.0.4:8096", apiKeyConfigured: true };

describe("Emby 面板", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("添加表单收在弹窗里，不再常驻半幅页面", async () => {
    renderPanel(<Emby />, { "/api/v1/servers": [server], "/api/v1/library-mappings": [] });
    expect(await screen.findByText("http://192.168.0.4:8096")).toBeInTheDocument();

    expect(screen.queryByRole("dialog", { name: "添加 Emby" })).not.toBeInTheDocument();
    // 只有一个面板，添加不再占掉一整栏。
    expect(document.querySelectorAll(".two-column")).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "添加 Emby" }));
    expect(screen.getByRole("dialog", { name: "添加 Emby" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "验证并添加" })).toBeInTheDocument();
  });

  it("删除收进更多菜单，同步不在配置里触发", async () => {
    renderPanel(<Emby />, { "/api/v1/servers": [], "/api/v1/library-mappings": [] });
    expect(await screen.findByText("尚未配置 Emby")).toBeInTheDocument();

    // 同步是运行动作，配置中心只留个指路的链接，真正触发在「计划与维护」。
    expect(screen.queryByRole("button", { name: "同步媒体库" })).toBeNull();
    expect(screen.getByRole("link", { name: "同步媒体库" }).getAttribute("href")).toBe("/maintenance");
    expect(screen.getByRole("button", { name: "添加 Emby" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "删除" })).not.toBeInTheDocument();
  });

  it("没读取媒体库之前也看得见已保存的分类映射", async () => {
    renderPanel(<Emby />, {
      "/api/v1/servers": [server],
      "/api/v1/library-mappings": [
        { serverId: "s1", category: "电影", libraryId: "l1", libraryName: "电影库" },
      ],
    });
    expect(await screen.findByText("电影库")).toBeInTheDocument();
    // 未映射的分类也要露出来，而不是整栏空白。
    expect(screen.getAllByText("未映射")).toHaveLength(3);
    expect(screen.getByRole("button", { name: "读取 Emby 媒体库" })).toBeInTheDocument();
  });
});

describe("Telegram 频道面板", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  const authorized = {
    "/api/v1/telegram/account": { configured: true, status: "authorized" },
    "/api/v1/telegram/channels": [
      { id: "c1", title: "资源频道", trustScore: 50, enabled: true, accessState: "available" },
    ],
    "/api/v1/telegram/index/status": {},
    "/api/v1/telegram/access-codes/status": {},
    "/api/v1/telegram/access-codes/reconcile/status": {},
  };

  it("添加频道收在弹窗里，账号与频道不再五五分栏", async () => {
    renderPanel(<TelegramChannels />, authorized);
    expect(await screen.findByText("资源频道")).toBeInTheDocument();

    expect(document.querySelectorAll(".two-column")).toHaveLength(0);
    expect(screen.queryByRole("dialog", { name: "添加频道" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "添加频道" }));
    const dialog = screen.getByRole("dialog", { name: "添加频道" });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析频道" })).toBeDisabled();
  });

  it("移除收进更多菜单，索引与访问码只留统计不留触发", async () => {
    renderPanel(<TelegramChannels />, authorized);
    expect(await screen.findByText("资源频道")).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: "移除" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作：资源频道" }));
    expect(screen.getByRole("menuitem", { name: "移除" })).toBeInTheDocument();

    // 触发搬去了「计划与维护」，统计留在这儿——状态贴着被观察的对象才有用。
    // 名字也从 operationLabels 取，同一件事不该在两个页面上叫两个名。
    const tiles = document.querySelectorAll(".action-tiles > div");
    expect(tiles).toHaveLength(3);
    tiles.forEach((tile) => {
      expect(tile.querySelector("button")).toBeNull();
      expect(tile.querySelector("strong")).toBeTruthy();
      expect(tile.querySelector("span.muted")).toBeTruthy();
    });
    expect(screen.getByText("索引最近消息")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "计划与维护" }).getAttribute("href")).toBe("/maintenance");
  });
});
