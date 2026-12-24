import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ModuleSections } from "../app/shell/ModuleSections";
import { MediaSearch } from "../features/subscriptions/components/MediaSearch";
import { SubscriptionsPage } from "../features/subscriptions/pages/SubscriptionsPage";
import type { SubscriptionListItem } from "../types";

type SubscriptionFixture = Omit<Partial<SubscriptionListItem>, "status"> & { id: string; title: string; status: string };

const subscriptions: SubscriptionFixture[] = [
  { id: "sub-1", title: "剑来", kind: "tv", season: 1, status: "missing", activeTaskCount: 2 },
  { id: "sub-2", title: "九重紫", originalTitle: "Blossoms in Adversity", kind: "tv", season: 1, status: "current_complete" },
  { id: "sub-3", title: "繁花", kind: "tv", season: 1, status: "ended" },
  { id: "sub-4", title: "旧的那部", kind: "tv", season: 1, status: "partial", archivedAt: "2026-01-01T00:00:00" },
  { id: "sub-5", title: "没有已播集的那部", kind: "tv", season: 3, status: "queued", missingCount: 0 },
  { id: "sub-6", title: "暂停的那部", kind: "tv", season: 1, status: "partial", enabled: false },
];

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function CurrentPath() {
  const location = useLocation();
  return <output>{location.pathname}{location.search}</output>;
}

function renderPage(initialEntry = "/subscriptions", items = subscriptions) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    if (url.startsWith("/api/v1/subscriptions")) {
      return response(url.includes("archivedOnly=true")
        ? items.filter((item) => item.archivedAt)
        : items.filter((item) => !item.archivedAt));
    }
    return response({});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route element={<ModuleSections module="subscriptions" />}>
            <Route path="/subscriptions" element={<SubscriptionsPage />} />
            <Route path="/subscriptions/archived" element={<SubscriptionsPage archived />} />
          </Route>
          <Route path="/subscriptions/add" element={<p>添加页</p>} />
          <Route path="/subscriptions/:subscriptionId" element={<p>订阅详情</p>} />
        </Routes>
        <CurrentPath />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

const type = (keyword: string) =>
  fireEvent.change(screen.getByPlaceholderText("筛选我的订阅"), { target: { value: keyword } });
const segment = (label: string) => fireEvent.click(screen.getByRole("button", { name: label }));
const openArchive = () => fireEvent.click(screen.getByRole("link", { name: "已归档" }));
const titles = () => Array.from(document.querySelectorAll(".poster-card strong"), (node) => node.textContent);
const card = (title: string) => screen.getByText(title).closest(".poster-card")!;
const path = () => screen.getByRole("status").textContent;

describe("订阅列表", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("扫描中的订阅保留目标进度及缺集筛选，同时注明数量来自上次核对", async () => {
    renderPage("/subscriptions?gaps=1", [
      { id: "sample", title: "测试剧", kind: "tv", status: "partial", inventoryState: "previous",
        presentCount: 1, missingCount: 5, expectedCount: 6, inventoryBlock: {reason: "scan_in_progress"} },
    ]);
    expect(await screen.findByText(/目标已入库 1\/6/)).toBeInTheDocument();
    expect(screen.getByText(/数量取自上次核对/)).toBeInTheDocument();
  });

  it("搜索只过滤自己的订阅，原名也能匹配", async () => {
    const calls = renderPage();
    expect(await screen.findByText("剑来")).toBeInTheDocument();
    type("blossoms");
    expect(titles()).toEqual(["九重紫"]);
    expect(calls.filter((url) => url.includes("/discovery/search"))).toHaveLength(0);
  });

  it("添加订阅入口带上当前关键词", async () => {
    renderPage();
    await screen.findByText("剑来");
    type("九门");
    fireEvent.click(screen.getByRole("button", { name: "添加订阅" }));
    expect(path()).toBe("/subscriptions/add?q=%E4%B9%9D%E9%97%A8");
  });

  it("旧发现地址重定向到新增页并只保留关键词和类型", async () => {
    const calls = renderPage("/subscriptions?discover=1&q=%E4%B9%9D%E9%97%A8&kind=movie&status=missing");
    expect(await screen.findByRole("status")).toHaveTextContent(
      "/subscriptions/add?q=%E4%B9%9D%E9%97%A8&kind=movie",
    );
    expect(calls).toHaveLength(0);
  });

  it("四种状态与归档分区可直接切换", async () => {
    const calls = renderPage();
    await screen.findByText("剑来");
    expect(titles()).toEqual(["剑来", "九重紫", "繁花", "没有已播集的那部", "暂停的那部"]);
    const filters = within(screen.getByRole("group", { name: "订阅状态" }));
    expect(filters.getAllByRole("button").map(button => button.textContent)).toEqual(["全部", "追更中", "已暂停", "已完成"]);
    segment("只看缺集");
    expect(titles()).toEqual(["剑来", "暂停的那部"]);
    segment("追更中");
    expect(titles()).toEqual(["剑来"]);
    segment("只看缺集");
    expect(titles()).toEqual(["剑来", "九重紫", "没有已播集的那部"]);
    segment("已完成");
    expect(titles()).toEqual(["繁花"]);
    expect(calls.filter((url) => url.includes("archivedOnly"))).toHaveLength(0);
    openArchive();
    expect(screen.getByRole("heading", { name: "已归档" })).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "订阅状态" })).toBeNull();
    expect(await screen.findByText("旧的那部")).toBeInTheDocument();
    expect(titles()).toEqual(["旧的那部"]);
    fireEvent.click(screen.getByRole("link", { name: "订阅列表" }));
    expect(await screen.findByRole("heading", { name: "订阅" })).toBeInTheDocument();
    expect(titles()).toContain("繁花");
    expect(titles()).not.toContain("旧的那部");
  });

  it("追更正常态不挂角标，缺集、归档和完成态显示明确角标", async () => {
    renderPage();
    await screen.findByText("剑来");
    const badges = (title: string) => Array.from(
      card(title).querySelectorAll(".poster-badges .status"),
      (node) => node.textContent,
    );
    expect(badges("剑来")).toEqual(["缺集"]);
    expect(badges("九重紫")).toEqual([]);
    expect(badges("没有已播集的那部")).toEqual([]);
    expect(badges("繁花")).toEqual(["已完成"]);
    expect(badges("暂停的那部")).toEqual(["已暂停"]);
    openArchive();
    await screen.findByText("旧的那部");
    expect(badges("旧的那部")).toEqual([]);
  });

  it("点击订阅卡片进入现有订阅详情", async () => {
    renderPage();
    await screen.findByText("剑来");
    fireEvent.click(card("剑来"));
    expect(path()).toBe("/subscriptions/sub-1");
  });

  it("从已归档列表进入订阅详情时保留归档来源与搜索词", async () => {
    renderPage("/subscriptions/archived");
    await screen.findByText("旧的那部");
    fireEvent.change(screen.getByPlaceholderText("筛选归档订阅"), { target: { value: "旧的" } });
    fireEvent.click(card("旧的那部"));
    expect(path()).toBe("/subscriptions/sub-4?q=%E6%97%A7%E7%9A%84&fromArchived=1");
  });

  it("电影显示未上映或待入库，未上映时附上映日期", async () => {
    const movies: SubscriptionFixture[] = [
      { id: "m-1", title: "待上映电影", kind: "movie", status: "not_in_library", releaseDate: "2099-12-15", activeTaskCount: 1 },
      { id: "m-2", title: "已上映电影", kind: "movie", status: "not_in_library", releaseDate: "2020-01-01" },
      { id: "m-3", title: "已入库电影", kind: "movie", status: "complete", releaseDate: "2099-12-15" },
    ];
    renderPage("/subscriptions", [...subscriptions, ...movies]);
    await screen.findByText("待上映电影");
    const upcoming = within(card("待上映电影") as HTMLElement);
    expect(upcoming.getByText("电影 · 2099年12月15日")).toBeInTheDocument();
    expect(upcoming.getByText("未上映")).toBeInTheDocument();
    expect(upcoming.queryByText("待入库")).toBeNull();
    expect(upcoming.queryByText("1 个任务")).toBeNull();
    expect(within(card("已上映电影") as HTMLElement).getByText("待入库")).toBeInTheDocument();
    segment("只看缺集");
    expect(titles()).toEqual(["剑来", "暂停的那部"]);
    segment("追更中");
    expect(titles()).toEqual(["剑来"]);
    segment("只看缺集");
    expect(titles()).toEqual(["剑来", "九重紫", "没有已播集的那部"]);
    segment("已完成");
    expect(titles()).toEqual(["繁花", "已入库电影"]);
  });
});

describe("新增订阅", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("上游失败后可重试，成功的空结果才显示暂无结果", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ detail: "TMDB 搜索暂时不可用" }, { status: 502 }))
      .mockResolvedValueOnce(response([]));
    vi.stubGlobal("fetch", fetch);
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter><MediaSearch query="剑来" mediaType="tv" /></MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("TMDB 搜索暂时不可用");
    expect(screen.queryByText("暂无结果")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText("暂无结果")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});


it("订阅墙分段渲染，不漏掉后页搜索，加载更多不重复请求",async()=>{
  const many=Array.from({length:120},(_,i)=>({id:"row-"+i,title:"样本-"+i,kind:"tv" as const,season:1,status:"missing"}));
  const calls=renderPage("/subscriptions", many);
  await screen.findByText("样本-0");
  expect(document.querySelectorAll("[data-poster-id]")).toHaveLength(48);
  fireEvent.click(screen.getByRole("button",{name:"加载更多"}));
  await screen.findByText("样本-95");
  expect(screen.getByText("/subscriptions?cursor=wall-2")).toBeTruthy();
  expect(document.querySelectorAll("[data-poster-id]")).toHaveLength(96);
  expect(screen.queryByText("样本-119")).toBeNull();
  fireEvent.change(screen.getByPlaceholderText("筛选我的订阅"),{target:{value:"样本-119"}});
  await screen.findByText("样本-119");
  expect(document.querySelectorAll("[data-poster-id]")).toHaveLength(1);
  expect(document.querySelector("output")!.textContent).not.toContain("cursor");
  expect(calls.filter(path=>path==="/api/v1/subscriptions")).toHaveLength(1);
});
