import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionsPage } from "../pages/SubscriptionsPage";

const subscriptions = [
  { id: "sub-1", title: "剑来", kind: "tv", season: 1, status: "missing", activeTaskCount: 2 },
];
const results = [
  {
    id: 259537, tmdbId: 259537, mediaType: "tv", title: "剑来", year: "2024",
    subscribed: true, subscriptionId: "sub-1",
  },
  { id: 271016, tmdbId: 271016, mediaType: "tv", title: "九门", year: "2026" },
];

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function CurrentPath() {
  const location = useLocation();
  return <output>{location.pathname}</output>;
}

function renderPage() {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    if (url.startsWith("/api/v1/subscriptions")) return response(subscriptions);
    if (url.startsWith("/api/v1/discovery/search")) return response(results);
    return response({});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/subscriptions"]}>
        <SubscriptionsPage />
        <CurrentPath />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

function search(keyword: string) {
  fireEvent.change(screen.getByPlaceholderText("搜索片名，添加新的订阅"), {
    target: { value: keyword },
  });
  fireEvent.click(screen.getByRole("button", { name: "搜索" }));
}

const card = (title: string) => screen.getByText(title).closest(".poster-card")!;
const path = () => screen.getByRole("status").textContent;

describe("订阅页的两个状态", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("没搜索时是我的订阅，搜索后整页换成 TMDB 结果", async () => {
    renderPage();
    expect(await screen.findByText("剑来")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "显示已归档" })).toBeInTheDocument();

    search("九门");
    expect(await screen.findByText("九门")).toBeInTheDocument();
    // 搜索态里「显示已归档」没有意义，让位给回到列表的出口。
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByRole("button", { name: "返回我的订阅" })).toBeInTheDocument();
  });

  it("两个状态都是海报墙，不再一边卡片一边列表行", async () => {
    renderPage();
    expect(await screen.findByText("剑来")).toBeInTheDocument();
    expect(document.querySelector(".poster-grid")).toBeInTheDocument();
    expect(document.querySelectorAll(".media-row")).toHaveLength(0);
    expect(screen.getByRole("img", { name: "剑来海报" })).toBeInTheDocument();

    search("九门");
    await screen.findByText("九门");
    expect(document.querySelector(".poster-grid")).toBeInTheDocument();
    expect(document.querySelectorAll(".media-row")).toHaveLength(0);
  });

  it("还在追的不挂角标，缺集、归档和收工的才挂", async () => {
    renderPage();
    await screen.findByText("剑来");
    const badges = (title: string) => Array.from(
      card(title).querySelectorAll(".poster-badges .status"),
      (node) => node.textContent,
    );
    expect(badges("剑来")).toEqual(["存在缺集"]);

    cleanup();
    vi.unstubAllGlobals();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
      String(input).startsWith("/api/v1/subscriptions")
        ? response([{ ...subscriptions[0], status: "current_complete" }])
        : response({}),
    ));
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/subscriptions"]}><SubscriptionsPage /></MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("剑来");
    expect(badges("剑来")).toEqual([]);

    // 完结收齐跟追更中是两种未来：一个到此为止，一个还会自己动。
    cleanup();
    vi.unstubAllGlobals();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
      String(input).startsWith("/api/v1/subscriptions")
        ? response([{ ...subscriptions[0], status: "ended" }])
        : response({}),
    ));
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/subscriptions"]}><SubscriptionsPage /></MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("剑来");
    expect(badges("剑来")).toEqual(["订阅完成"]);
  });

  it("订阅和未订阅点下去是同一个动作：进详情", async () => {
    renderPage();
    await screen.findByText("剑来");

    fireEvent.click(card("剑来"));
    expect(path()).toBe("/subscriptions/sub-1");
  });

  it("搜索结果里已经订过的直接进那条订阅，没订过的进 TMDB 详情", async () => {
    renderPage();
    await screen.findByText("剑来");
    search("九门");
    await screen.findByText("九门");

    // 已订阅的结果以前只能弹一层「已订阅」然后到此为止。
    fireEvent.click(card("剑来"));
    expect(path()).toBe("/subscriptions/sub-1");

    fireEvent.click(card("九门"));
    expect(path()).toBe("/subscriptions/tmdb/tv/271016");
  });

  it("搜索词留在地址里，回到列表也只是把它删掉", async () => {
    renderPage();
    await screen.findByText("剑来");

    search("九门");
    await screen.findByText("九门");
    fireEvent.click(screen.getByRole("button", { name: "返回我的订阅" }));

    expect(await screen.findByRole("checkbox", { name: "显示已归档" })).toBeInTheDocument();
    expect(screen.getByPlaceholderText("搜索片名，添加新的订阅")).toHaveValue("");
  });

  it("换媒体类型会带着当前关键词重搜", async () => {
    const calls = renderPage();
    await screen.findByText("剑来");
    search("九门");
    await screen.findByText("九门");

    fireEvent.change(screen.getByLabelText("媒体类型"), { target: { value: "movie" } });
    expect(await vi.waitFor(() =>
      calls.filter((url) => url.includes("mediaType=movie") && url.includes("query=%E4%B9%9D%E9%97%A8")),
    )).toHaveLength(1);
  });
});
