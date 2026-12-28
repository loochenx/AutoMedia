import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ResourceDetailPage } from "../features/resources/pages/ResourceDetailPage";
import { ResourcesPage } from "../features/resources/pages/ResourcesPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/resources"]}>
        <Routes>
          <Route path="/resources" element={<ResourcesPage />} />
          <Route path="/resources/:resourceId" element={<ResourceDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("资源检索读模型", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it.each([
    ["/resources?query=abc&cursor=current", "?query=abc&cursor=current", false],
    ["/resources?query=abc&transferType=magnet&provider=pansou", "?query=abc&transferType=magnet&provider=pansou", false],
    [
      "/resources?query=abc&transferType=magnet&provider=pansou&accessCode=missing&sourceState=stale&sort=old&cursor=outdated",
      "?query=abc&transferType=magnet&provider=pansou", true,
    ],
  ])("只在旧检索条件存在时替换地址：%s", async (entry, search, normalized) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
      response(String(input).startsWith("/api/v1/resources?") ? { items: [], total: 0 } : {})));
    const router = createMemoryRouter([{ path: "/resources", element: <ResourcesPage /> }], {
      initialEntries: [{ pathname: "/resources", search: new URL(entry, "http://fixture").search, hash: "#results", state: { from: "fixture" } }],
    });
    const originalKey = router.state.location.key;
    const replacements: string[] = [];
    const unsubscribe = router.subscribe(({ historyAction, location }) => {
      if (historyAction === "REPLACE") replacements.push(location.search);
    });
    try {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
      expect(await screen.findByText("没有匹配的资源")).toBeVisible();
      expect(replacements).toEqual(normalized ? [search] : []);
      expect(router.state.location).toMatchObject({ search, hash: "#results", state: { from: "fixture" } });
      expect(router.state.location.key === originalKey).toBe(!normalized);
    } finally {
      unsubscribe();
      router.dispose();
    }
  });

  it("提示 Telegram 停更，但不在检索页展示统计", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/resources/stats") return response({
        resourceCount: 774,
        availableCount: 500,
        uncheckedCount: 270,
        suspectedCount: 4,
        permanentInvalidCount: 3,
        latestResourceAt: "2026-08-04T18:03:55+00:00",
        latestTelegramSyncAt: "2026-08-05T01:56:55+00:00",
      });
      if (path === "/api/v1/telegram/stats") return response({
        channelCount: 2, channelHealth: "error",
        lastSyncedAt: "2026-08-05T01:56:55+00:00",
      });
      if (path.startsWith("/api/v1/resources?")) return response({
        items: [{
          id: "resource-1", title: "最新资源", shareURL: "https://115cdn.com/s/test",
          displayName: "花开锦绣（2026）· S01E01-E10",
          compactDisplayName: "花开锦绣（2026）· S01E01-E10",
          structuredKind: "tv",
          providers: ["telegram"], sourceCount: 1, linkState: "unchecked",
          latestPublishedAt: "2026-08-04T18:03:55+00:00",
        }],
        total: 1,
      });
      if (path === "/api/v1/resources/media-options") return response([]);
      return response({});
    }));

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("Telegram 来源可能缺少最新资源");
    expect(screen.queryByText("资源统计")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "检查资源频道" })).toBeInTheDocument();
    // 列头只剩一份 DOM，而且对读屏隐藏，所以按文字断言而不是表格角色。
    expect(screen.getByText("传输方式")).toBeInTheDocument();
    expect(screen.getByText("花开锦绣（2026）· S01E01-E10")).toBeInTheDocument();
    expect(screen.queryByText("全部访问码")).not.toBeInTheDocument();
    expect(screen.queryByText("来源过期")).not.toBeInTheDocument();
    expect(screen.queryByText("最近发布")).not.toBeInTheDocument();
  });

  it("频道健康且无频道时不发额外统计请求", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/resources/stats") return response({ detail: "统计不可用" }, 500);
      if (path === "/api/v1/telegram/stats") return response({ channelCount: 0, channelHealth: "ok" });
      if (path.startsWith("/api/v1/resources?")) return response({ items: [], total: 0 });
      if (path === "/api/v1/resources/media-options") return response([]);
      return response({});
    }));

    renderPage();

    expect(await screen.findByText("暂无资源")).toBeVisible();
    expect(vi.mocked(fetch).mock.calls.map(([url])=>String(url))).not.toContain("/api/v1/resources/stats");
    expect(screen.queryByText("统计不可用")).not.toBeInTheDocument();
    expect(screen.queryByText("资源总数")).not.toBeInTheDocument();
    expect(screen.getByRole("searchbox", { name: "标题或分享链接" })).toBeEnabled();
  });

  it("详情按资源信息、来源、媒体归类和验证记录分层", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/resources/stats") return response({
        resourceCount: 1, availableCount: 0, uncheckedCount: 1,
        suspectedCount: 0, permanentInvalidCount: 0,
      });
      if (path === "/api/v1/telegram/stats") return response({ channelCount: 0, channelHealth: "ok" });
      if (path.startsWith("/api/v1/resources?")) return response({ items: [{
        id: "resource-1", title: "Telegram 原始长标题", displayTitle: "花开锦绣（2026）",
        displayName: "花开锦绣（2026）· S01E01-E10",
        compactDisplayName: "花开锦绣（2026）· S01E01-E10",
        coverageLabel: "S01E01-E10", structuredKind: "tv",
        shareURL: "https://115cdn.com/s/test", providers: ["telegram"],
        sourceCount: 1, linkState: "unchecked", latestPublishedAt: "2026-08-10T12:00:00Z",
      }], total: 1 });
      if (path === "/api/v1/resources/resource-1") return response({
        id: "resource-1", title: "Telegram 原始长标题", displayTitle: "花开锦绣（2026）",
        displayName: "花开锦绣（2026）· S01E01-E10", coverageLabel: "S01E01-E10",
        structuredKind: "tv", shareURL: "https://115cdn.com/s/test",
        shareURLWithAccess: "https://115cdn.com/s/test?password=8888", accessCode: "8888",
        providers: ["telegram"], sourceCount: 1, linkState: "unchecked",
        canCheck: true, canRecheckPermanent: false, mediaBindings: [], validationEvents: [],
        origins: [{ id: "origin-1", provider: "telegram", sourceName: "测试频道",
          title: "来源标题", trustScore: 80, enabled: true, stale: false,
          shareURL: "https://115cdn.com/s/test?password=8888", coverageLabel: "S01E01-E10" }],
      });
      if (path === "/api/v1/resources/media-options") return response([]);
      return response({});
    }));

    renderPage();
    // 整行都是入口，读屏念到的是这一行的全部内容，标题只是开头那一段。
    fireEvent.click(await screen.findByRole("button", { name: /^花开锦绣（2026）· S01E01-E10/ }));
    expect(await screen.findByRole("heading", { level: 1, name: "花开锦绣（2026）· S01E01-E10" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回资源检索" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "复制链接" })).toHaveAttribute("data-variant", "ghost");
    expect(screen.getByText("转存地址")).toBeInTheDocument();
    expect(screen.getByText("访问码")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "资源信息", selected: true })).toBeInTheDocument();
    expect(screen.getAllByRole("tab", { name: /资源信息|全部来源|媒体归类|验证记录/ })).toHaveLength(4);
    expect(document.querySelector("details.resource-technical-details")).not.toHaveAttribute("open");
    const info = screen.getByRole("tab", { name: "资源信息" });
    const sources = screen.getByRole("tab", { name: "全部来源 1" });
    info.focus();
    expect(sources.tabIndex).toBe(-1);
    fireEvent.keyDown(info, { key: "ArrowLeft" });
    expect(screen.getByRole("tab", { name: "验证记录" })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Home" });
    expect(info).toHaveFocus();
    fireEvent.keyDown(info, { key: "ArrowRight" });
    expect(sources).toHaveFocus();
    expect(sources.tabIndex).toBe(0);
    const panel = screen.getByRole("tabpanel", { name: "全部来源 1" });
    expect(sources.getAttribute("aria-controls")).toBe(panel.id);
    expect(screen.getByRole("tab", { name: "全部来源 1", selected: true })).toBeInTheDocument();
    expect(await screen.findByText("测试频道")).toBeInTheDocument();
    const copyButtons = screen.getAllByRole("button", { name: "复制链接" });
    expect(copyButtons).toHaveLength(2);
    for (const button of copyButtons) expect(button).toHaveAttribute("data-variant", "ghost");
    expect(screen.queryByText("覆盖范围待识别")).not.toBeInTheDocument();
  });
});
