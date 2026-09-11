import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TmdbDetailPage } from "../pages/TmdbDetailPage";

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

function renderPage(detail: Record<string, unknown>) {
  const posts: Array<[string, unknown]> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push([url, JSON.parse(String(init.body))]);
      return response({ id: "sub-9", jobId: "job-1" });
    }
    if (url.startsWith("/api/v1/discovery/")) return response(detail);
    return response({});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/subscriptions/tmdb/tv/271016?q=%E4%B9%9D%E9%97%A8&discover=1"]}>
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
  firstAirDate: "2026-01-01", posterPath: "/abc.jpg", inLibrary: false,
};

describe("未订阅条目的详情", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("和订阅详情长一个样：返回链接、页头动作、字段表", async () => {
    renderPage({ ...base, subscribed: false });
    expect(await screen.findByRole("heading", { name: "九门" })).toBeInTheDocument();
    // 从搜索结果进来的，退回去要回到那一屏结果——关键词和「在发现模式里」这两件
    // 事都得留着，少一个就落回我的订阅列表了。
    expect(screen.getByRole("link", { name: "返回搜索结果" }))
      .toHaveAttribute("href", "/subscriptions?q=%E4%B9%9D%E9%97%A8&discover=1");
    expect(screen.getByText("简介在这里")).toBeInTheDocument();
    expect(screen.getByText("未订阅")).toBeInTheDocument();
  });

  it("订完直接落到那条订阅，不用退回结果墙再找一遍", async () => {
    const posts = renderPage({ ...base, subscribed: false });
    fireEvent.click(await screen.findByRole("button", { name: "创建订阅" }));

    await screen.findByText("订阅详情");
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe("/api/v1/subscriptions");
    expect(posts[0][1]).toMatchObject({ title: "九门", tmdbId: 271016, kind: "tv" });
    expect(screen.getByRole("status").textContent).toBe("/subscriptions/sub-9");
  });

  it("已经订过的这里不再给第二个订阅入口，只给出口", async () => {
    renderPage({ ...base, subscribed: true, subscriptionId: "sub-1" });
    expect(await screen.findByRole("button", { name: "查看订阅" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "创建订阅" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "查看订阅" }));
    expect(screen.getByRole("status").textContent).toBe("/subscriptions/sub-1");
  });
});
