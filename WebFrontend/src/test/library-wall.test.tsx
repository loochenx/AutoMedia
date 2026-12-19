import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LibraryPage } from "../features/library/pages/LibraryPage";

// 覆盖角标的各种组合：都不挂 / 两个都挂 / 只挂订阅中 / 只挂缺集 / 订阅完成。
const items = [
  {
    id: "m1", title: "沙丘", kind: "movie", productionYear: 2021,
    status: "complete", posterURL: "https://image.tmdb.org/t/p/w300/dune.jpg",
    // 电影给个非零缺集数：这样「沙丘一个角标都不挂」才真正守住 kind 判断。
    libraryName: "电影", subscriptionTracked: false, missingEpisodeCount: 1,
  },
  {
    id: "t1", title: "凡人修仙传", kind: "tv", productionYear: 2020,
    status: "partial", presentEpisodeCount: 94, expectedEpisodeCount: 120,
    expectedEpisodeCountKnown: true, libraryName: "动漫",
    subscriptionTracked: true, missingEpisodeCount: 26,
  },
  {
    id: "t2", title: "将夜", kind: "tv", productionYear: 2018,
    status: "current_complete", presentEpisodeCount: 60, expectedEpisodeCount: 60,
    expectedEpisodeCountKnown: true, libraryName: "剧集",
    subscriptionTracked: true, missingEpisodeCount: 0,
  },
  {
    id: "t3", title: "遮天", kind: "tv", productionYear: 2023,
    status: "in_library", presentEpisodeCount: 8, expectedEpisodeCount: 12,
    expectedEpisodeCountKnown: true, libraryName: "动漫",
    subscriptionTracked: false, missingEpisodeCount: 4,
  },
  {
    id: "t4", title: "九门", kind: "tv", productionYear: 2026,
    status: "ended", presentEpisodeCount: 30, expectedEpisodeCount: 30,
    expectedEpisodeCountKnown: true, libraryName: "剧集",
    subscriptionTracked: true, missingEpisodeCount: 0,
  },
];

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function CurrentSearch() {
  const [params] = useSearchParams();
  return <output>{params.toString()}</output>;
}

function renderPage(initialEntry = "/library") {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path.startsWith("/api/v1/library/options")) {
      return response([
        { libraryId: "1", libraryName: "剧集", itemCount: 10 },
        { libraryId: "2", libraryName: "动漫", itemCount: 14 },
      ]);
    }
    if (path.startsWith("/api/v1/library")) {
      const params = new URL(path, "http://localhost").searchParams;
      const selected = params.has("kind") ? items.filter(item => item.kind === params.get("kind")) : items;
      return response({ items: selected, nextCursor: null, total: selected.length });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LibraryPage />
        <CurrentSearch />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("媒体库", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("全部类型不发送空筛选，切换回来仍同时显示电影和剧集", async () => {
    const calls = renderPage();
    expect(await screen.findByText("沙丘")).toBeInTheDocument();
    expect(screen.getByText("凡人修仙传")).toBeInTheDocument();
    const request = String(calls.mock.calls.find(([url]) => String(url).startsWith("/api/v1/library?"))![0]);
    expect([...new URL(request, "http://localhost").searchParams.keys()]).toEqual(["limit"]);
    fireEvent.click(screen.getByRole("button", { name: "剧集" }));
    await waitFor(() => expect(screen.queryByText("沙丘")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "全部类型" }));
    expect(await screen.findByText("沙丘")).toBeInTheDocument();
    expect(screen.getByText("凡人修仙传")).toBeInTheDocument();
  });

  it("全部类型忽略旧链接中不可见的追剧状态", async () => {
    const calls = renderPage("/library?status=partial");
    expect(await screen.findByText("沙丘")).toBeInTheDocument();
    expect(screen.getByText("凡人修仙传")).toBeInTheDocument();
    const request = String(calls.mock.calls.find(([url]) => String(url).startsWith("/api/v1/library?"))![0]);
    expect(new URL(request, "http://localhost").searchParams.has("status")).toBe(false);
    expect(screen.queryByRole("group", { name: "追剧状态" })).toBeNull();
  });

  it("以海报墙呈现，不再是文本列表行", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    expect(document.querySelector(".poster-grid")).toBeInTheDocument();
    expect(document.querySelectorAll(".media-row")).toHaveLength(0);
    expect(screen.getByRole("img", { name: "沙丘海报" })).toBeInTheDocument();
  });

  it("订阅中与缺集各挂各的，都不成立就不挂", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    const badges = (title: string) =>
      Array.from(
        screen.getByText(title).closest(".poster-card")!.querySelectorAll(".poster-badges .status"),
        (node) => node.textContent,
      );

    expect(badges("凡人修仙传")).toEqual(["已订阅", "缺集"]);
    expect(badges("将夜")).toEqual(["已订阅"]);
    expect(badges("遮天")).toEqual(["缺集"]);
    expect(badges("沙丘")).toEqual([]);
    // 完结又收齐的订阅不会再有下文，「订阅中」在这张卡上是句空话。
    expect(badges("九门")).toEqual(["订阅完成"]);

    // 两个角标要分得开：缺集走告警色，订阅中走进行色。
    const only = screen.getByText("遮天").closest(".poster-card")!;
    expect(only.querySelector(".poster-badges .status")).toHaveClass("status-missing");
    // 订阅完成也要跟订阅中分色：一个是收工，一个是还在跑。
    const done = screen.getByText("九门").closest(".poster-card")!;
    expect(done.querySelector(".poster-badges .status")).toHaveClass("status-subscribed_done");
  });

  it("卡片下留年份与集数", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    expect(screen.getByText("2020 · 库中 94 集")).toBeInTheDocument();
    expect(screen.getByText("2021")).toBeInTheDocument();
  });

  it("追剧状态只在剧集下出现，选中即写进地址", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    const kinds = screen.getByRole("group", { name: "类型" });
    expect(screen.getByRole("button", { name: "全部类型" })).toHaveAttribute("aria-pressed", "true");
    // 电影没有追不追更这一说，没选剧集时这一栏根本不该在。
    expect(screen.queryByRole("group", { name: "追剧状态" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "剧集" }));
    expect(kinds.querySelector('[aria-pressed="true"]')).toHaveTextContent("剧集");
    expect(screen.getByRole("status")).toHaveTextContent("kind=tv");

    fireEvent.click(screen.getByRole("button", { name: "完结" }));
    expect(screen.getByRole("status")).toHaveTextContent("status=ended");
  });

  it("切走剧集会把追剧状态一起撤掉，不留看不见的筛选条件", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "剧集" }));
    fireEvent.click(screen.getByRole("button", { name: "缺集" }));
    expect(screen.getByRole("status")).toHaveTextContent("status=partial");

    // 筛选器从界面上消失了，地址里的 status 必须跟着走——否则用户对着一面
    // 空货架，找不到是谁在滤。
    fireEvent.click(screen.getByRole("button", { name: "电影" }));
    expect(screen.queryByRole("group", { name: "追剧状态" })).toBeNull();
    expect(screen.getByRole("status")).not.toHaveTextContent("status=partial");
  });

  it("Emby 媒体库选项由数据决定，保留下拉", async () => {
    renderPage();
    expect(await screen.findByText("凡人修仙传")).toBeInTheDocument();

    const select = await screen.findByRole("combobox");
    expect(select).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "动漫（14）" })).toBeInTheDocument();

    fireEvent.change(select, { target: { value: "2" } });
    expect(screen.getByRole("status")).toHaveTextContent("libraryId=2");
  });
});
