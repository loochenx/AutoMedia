import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TmdbDetailPage } from "../features/subscriptions/pages/TmdbDetailPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function CurrentPath() {
  const location = useLocation();
  return <output>{location.pathname}</output>;
}

function renderPage(detail: Record<string, unknown>, kind = "tv", preview: Record<string, unknown> = {}) {
  const posts: Array<[string, unknown]> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push([url, JSON.parse(String(init.body))]);
      return response({ id: "sub-9", jobId: "job-1" });
    }
    if (url.includes("/subscription-preview?")) return response(preview);
    if (url.startsWith("/api/v1/discovery/")) return response(detail);
    return response({});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[`/subscriptions/tmdb/${kind}/271016?q=%E4%B9%9D%E9%97%A8&discover=1`]}>
        <Routes>
          <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
          <Route path="/subscriptions/:subscriptionId" element={<p>订阅详情</p>} />
        </Routes>
        <CurrentPath />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return posts;
}

const base = {
  tmdbId: 271016, title: "九门", mediaType: "tv", overview: "简介在这里",
  firstAirDate: "2026-01-01", posterPath: "/abc.jpg", inLibrary: false, genres: ["剧情"],
  seasons: [
    { season: 1, episodeCount: 12, name: "第 1 季" },
    { season: 2, episodeCount: 8, name: "第 2 季" },
  ],
};

describe("未订阅条目的详情", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it.each([["movie", null], ["tv", 1]] as const)("%s 创建订阅提交正确季范围", async (kind, season) => {
    const posts = renderPage({ ...base, mediaType: kind, subscribed: false }, kind);
    fireEvent.click(await screen.findByRole("button", { name: kind === "tv" ? "订阅本季" : "创建订阅" }));
    await screen.findByText("订阅详情");
    expect(posts[0][1]).toMatchObject({ kind, season });
    if (kind === "movie") {
      expect(screen.queryByLabelText("订阅季")).toBeNull();
      expect(posts[0][1]).not.toHaveProperty("startEpisode");
    } else {
      expect(posts[0][1]).toMatchObject({ startEpisode: 1 });
    }
  });

  it("和订阅详情长一个样：返回链接、页头动作、字段表", async () => {
    renderPage({ ...base, subscribed: false });
    expect(await screen.findByRole("heading", { name: "九门" })).toBeInTheDocument();
    // 从搜索结果进来的，退回去要回到那一屏结果——关键词和「在发现模式里」这两件
    // 事都得留着，少一个就落回我的订阅列表了。
    expect(screen.getByRole("link", { name: "返回搜索结果" }))
      .toHaveAttribute("href", "/subscriptions/add?q=%E4%B9%9D%E9%97%A8");
    expect(screen.getByText("简介在这里")).toBeInTheDocument();
    expect(screen.getByText("未订阅")).toBeInTheDocument();
    expect(screen.getByLabelText("订阅季")).toHaveValue("1");
  });

  it("没有第 1 季时默认选择接口返回的首季", async () => {
    renderPage({
      ...base,
      seasons: [
        { season: 2, episodeCount: 10, name: "第二季" },
        { season: 3, episodeCount: 6, name: "第三季" },
      ],
      subscribed: false,
    });

    expect(await screen.findByLabelText("订阅季")).toHaveValue("2");
  });

  it("订完直接落到那条订阅，不用退回结果墙再找一遍", async () => {
    const posts = renderPage({ ...base, subscribed: false });
    fireEvent.click(await screen.findByRole("button", { name: "订阅本季" }));

    await screen.findByText("订阅详情");
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe("/api/v1/subscriptions/create-only");
    expect(posts[0][1]).toMatchObject({ title: "九门", tmdbId: 271016, kind: "tv" });
    expect(screen.getByRole("status").textContent).toBe("/subscriptions/sub-9");
  });

  it("基于明确排期仅追后续，不提交早于预览的集数", async () => {
    const posts = renderPage(base, "tv", { scheduleState: "known", inventoryState: "current",
      airedCount: 12, presentCount: 9, missingCount: 3, followFromEpisode: 13 });
    await screen.findByText(/NAS 已有 9 集，缺 3 集/);
    fireEvent.change(screen.getByLabelText("追更范围"), { target: { value: "future" } });
    await screen.findByText(/从第 13 集开始/);
    fireEvent.click(screen.getByRole("button", { name: "订阅本季" }));
    await screen.findByText("订阅详情");
    expect(posts[0][1]).toMatchObject({ season: 1, startEpisode: 13 });
  });

  it("库存未核实不显示缺集数，排期不明不能假定后续起始集", async () => {
    const posts = renderPage(base, "tv", { scheduleState: "partial", inventoryState: "unavailable" });
    await screen.findByText(/NAS 库存暂未核实/);
    expect(screen.getByRole("button", { name: "订阅本季" })).toBeEnabled();
    fireEvent.change(screen.getByLabelText("追更范围"), { target: { value: "future" } });
    expect(await screen.findByText(/暂不能确认后续起始集/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "订阅本季" })).toBeDisabled();
    expect(posts).toHaveLength(0);
  });

  it("已经订过的这里不再给第二个订阅入口，只给出口", async () => {
    renderPage({ ...base, subscribed: true, wholeSeriesSubscriptionId: "sub-1" });
    expect(await screen.findByRole("button", { name: "查看订阅" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "订阅本季" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "查看订阅" }));
    expect(screen.getByRole("status").textContent).toBe("/subscriptions/sub-1");
  });
});

describe("归档订阅的范围", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("多季分别选择查看、恢复和新建；打开归档不发送创建", async () => {
    const posts = renderPage({ ...base, subscribed: true, seasons: [
      { ...base.seasons[0], subscriptionId: "active" },
      { ...base.seasons[1], archivedSubscriptionId: "archived-2" },
      { season: 3, name: "第三季", episodeCount: 3 },
    ] });
    const select = await screen.findByLabelText("订阅季");
    fireEvent.change(select, { target: { value: "3" } });
    expect(screen.getByRole("button", {name:"订阅本季"})).toBeEnabled();
    fireEvent.change(select, { target: { value: "1" } });
    expect(screen.getByRole("button", {name:"查看订阅"})).toBeEnabled();
    fireEvent.change(select, { target: { value: "2" } });
    expect(screen.queryByRole("button", {name:"订阅本季"})).not.toBeInTheDocument();
    expect(screen.queryByLabelText("追更范围")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", {name:"查看归档订阅"}));
    await screen.findByText("订阅详情");
    expect(screen.getByRole("status")).toHaveTextContent("/subscriptions/archived-2");
    expect(posts).toHaveLength(0);
  });

  it("电影归档不伪装成新电影；整剧归档不强制恢复来订阅一季", async () => {
    const posts = renderPage({ ...base, archivedSubscriptionId:"whole" });
    await screen.findByRole("link", {name:"查看整剧归档"});
    expect(screen.getByRole("button", {name:"订阅本季"})).toBeInTheDocument();
    expect(posts).toHaveLength(0);
    cleanup();
    const moviePosts = renderPage({ ...base, mediaType:"movie", archivedSubscriptionId:"movie-archive" }, "movie");
    fireEvent.click(await screen.findByRole("button", {name:"查看归档订阅"}));
    expect(await screen.findByText("订阅详情")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("/subscriptions/movie-archive");
    expect(moviePosts).toHaveLength(0);
  });
});
