import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionsPage } from "../pages/SubscriptionsPage";

const subscriptions = [
  { id: "sub-1", title: "剑来", kind: "tv", season: 1, status: "missing", activeTaskCount: 2 },
  { id: "sub-2", title: "九重紫", originalTitle: "Blossoms in Adversity", kind: "tv", season: 1, status: "current_complete" },
  { id: "sub-3", title: "繁花", kind: "tv", season: 1, status: "ended" },
  { id: "sub-4", title: "旧的那部", kind: "tv", season: 1, status: "ended", archivedAt: "2026-01-01T00:00:00" },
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
    if (url.startsWith("/api/v1/subscriptions")) {
      return response(url.includes("includeArchived=true")
        ? subscriptions
        : subscriptions.filter((item) => !item.archivedAt));
    }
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

const type = (keyword: string) =>
  fireEvent.change(screen.getByPlaceholderText("筛选我的订阅"), { target: { value: keyword } });
const segment = (label: string) => fireEvent.click(screen.getByRole("button", { name: label }));
const titles = () => Array.from(document.querySelectorAll(".poster-card strong"), (node) => node.textContent);
const card = (title: string) => screen.getByText(title).closest(".poster-card")!;
const path = () => screen.getByRole("status").textContent;

describe("订阅页的两个状态", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 上一版一敲字整页就换成 TMDB 结果，自己订的那些当场消失——搜索框在一个列表
  // 页上应该先搜这个列表。
  it("打字只过滤我的订阅，不会把整页换成 TMDB 结果", async () => {
    const calls = renderPage();
    expect(await screen.findByText("剑来")).toBeInTheDocument();

    type("九重");
    expect(titles()).toEqual(["九重紫"]);
    expect(calls.filter((url) => url.includes("/discovery/search"))).toHaveLength(0);
  });

  it("原名也算数：记得英文名的时候不该搜不到", async () => {
    renderPage();
    await screen.findByText("剑来");

    type("blossoms");
    expect(titles()).toEqual(["九重紫"]);
  });

  it("过滤不到时给一条去 TMDB 的出口，点了才切到发现模式", async () => {
    renderPage();
    await screen.findByText("剑来");

    type("九门");
    expect(titles()).toEqual([]);
    expect(screen.getByText("没有匹配的订阅")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "去 TMDB 搜索「九门」" }));
    expect(await screen.findByText("九门")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "返回我的订阅" })).toBeInTheDocument();
    // 发现模式下筛选自己的订阅没有意义，让位给媒体类型。
    expect(screen.queryByRole("group", { name: "订阅状态" })).toBeNull();
  });

  it("回到我的订阅时关键词还在，只是重新用来过滤", async () => {
    renderPage();
    await screen.findByText("剑来");
    type("九门");
    fireEvent.click(screen.getByRole("button", { name: "去 TMDB 搜索「九门」" }));
    await screen.findByText("九门");

    fireEvent.click(screen.getByRole("button", { name: "返回我的订阅" }));
    expect(await screen.findByPlaceholderText("筛选我的订阅")).toHaveValue("九门");
    expect(screen.getByRole("group", { name: "订阅状态" })).toBeInTheDocument();
  });

  // 一条订阅只落在一档里，否则筛完还是原来那一屏。
  it("四个档位各归各的，归档单独一档并且只在这一档才拉归档数据", async () => {
    const calls = renderPage();
    await screen.findByText("剑来");
    expect(titles()).toEqual(["剑来", "九重紫", "繁花"]);

    segment("缺集");
    expect(titles()).toEqual(["剑来"]);

    segment("追更中");
    expect(titles()).toEqual(["九重紫"]);

    segment("已完成");
    expect(titles()).toEqual(["繁花"]);
    expect(calls.filter((url) => url.includes("includeArchived"))).toHaveLength(0);

    segment("已归档");
    expect(await screen.findByText("旧的那部")).toBeInTheDocument();
    expect(titles()).toEqual(["旧的那部"]);
  });

  it("两个状态都是海报墙，不再一边卡片一边列表行", async () => {
    renderPage();
    expect(await screen.findByText("剑来")).toBeInTheDocument();
    expect(document.querySelector(".poster-grid")).toBeInTheDocument();
    expect(document.querySelectorAll(".media-row")).toHaveLength(0);
    expect(screen.getByRole("img", { name: "剑来海报" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "去 TMDB 搜索" }));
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
    expect(badges("九重紫")).toEqual([]);
    // 完结收齐跟追更中是两种未来：一个到此为止，一个还会自己动。
    expect(badges("繁花")).toEqual(["订阅完成"]);

    segment("已归档");
    await screen.findByText("旧的那部");
    expect(badges("旧的那部")).toEqual(["已归档"]);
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
    fireEvent.click(screen.getByRole("button", { name: "去 TMDB 搜索" }));
    await screen.findByText("九门");

    // 已订阅的结果以前只能弹一层「已订阅」然后到此为止。
    fireEvent.click(card("剑来"));
    expect(path()).toBe("/subscriptions/sub-1");

    fireEvent.click(card("九门"));
    expect(path()).toBe("/subscriptions/tmdb/tv/271016");
  });

  it("换媒体类型会带着当前关键词重搜", async () => {
    const calls = renderPage();
    await screen.findByText("剑来");
    type("九门");
    fireEvent.click(screen.getByRole("button", { name: "去 TMDB 搜索「九门」" }));
    await screen.findByText("九门");

    fireEvent.change(screen.getByLabelText("媒体类型"), { target: { value: "movie" } });
    expect(await vi.waitFor(() =>
      calls.filter((url) => url.includes("mediaType=movie") && url.includes("query=%E4%B9%9D%E9%97%A8")),
    )).toHaveLength(1);
  });
});
