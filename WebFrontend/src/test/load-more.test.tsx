import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ResourcesPage } from "../pages/ResourcesPage";

function page(from: number, nextCursor: string | null) {
  return {
    items: Array.from({ length: 2 }, (_, i) => ({
      id: `r${from + i}`,
      title: `资源 ${from + i}`,
      displayName: `资源 ${from + i}`,
      compactDisplayName: `资源 ${from + i}`,
      structuredKind: "tv",
      transferType: "share",
      providers: ["pansou"],
      sourceCount: 1,
      linkState: "ok",
      latestPublishedAt: "2026-08-20T10:00:00Z",
    })),
    total: 5,
    nextCursor,
  };
}

function stub() {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    const body = (() => {
      if (url.pathname === "/api/v1/resources/stats") {
        return { resourceCount: 5, availableCount: 5, uncheckedCount: 0, suspectedCount: 0, permanentInvalidCount: 0 };
      }
      if (url.pathname === "/api/v1/resources") {
        calls.push(url.searchParams.get("cursor") || "");
        return url.searchParams.get("cursor") === "c1" ? page(3, null) : page(1, "c1");
      }
      return {};
    })();
    return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
  }));
  return calls;
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><ResourcesPage /></MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("列表底边", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 以前是「下一页」，点一次就把当前这 50 条换掉，想回上一页只能按浏览器后退。
  it("加载更多是累加的，上一页不会被换掉", async () => {
    const calls = stub();
    renderPage();

    expect(await screen.findByText("已加载 2 / 共 5 条")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加载更多" }));

    // 桌面表格和手机卡片是同一份数据的两份 DOM，各出现一次。
    expect(await screen.findAllByText("资源 3")).toHaveLength(2);
    expect(screen.getAllByText("资源 1")).toHaveLength(2);
    expect(calls).toEqual(["", "c1"]);
  });

  // 全部加载完就只剩那行数字：筛完之后「共 5 条」是这一页别处答不上来的问题。
  it("没有下一页时按钮消失，计数留下", async () => {
    stub();
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "加载更多" }));
    expect(await screen.findByText("共 5 条")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "加载更多" })).toBeNull();
  });
});
