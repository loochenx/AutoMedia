import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SubscriptionGapsPage } from "../features/subscriptions/pages/SubscriptionGapsPage";

const first = {
  subscriptionId: "sub", title: "测试剧", season: 2, episode: 1, taskId: "task",
  group: "unavailable", reason: "全部来源均未找到这一集", canSearch: true,
  firstSeenAt: "2026-12-01T12:00:00Z", nextSearchAt: "2026-12-10T12:00:00Z",
  searches: [{ source: "torznab", scope: "关键词", query: "测试剧 总第54集", status: "无匹配",
    hits: 0, checkedAt: "2026-12-01T12:01:00Z" }],
};
const review = { ...first, episode: 2, group: "review", taskId: "held", reason: "原转存待核对", canSearch: false, requiresDecision: true };
const unknown = { ...review, episode: 3, taskId: null, requiresDecision: false, reason: "缺少原任务" };

function mount(items: ((typeof first | typeof review | typeof unknown) & { decisionLabel?: string; alternatives?: unknown[] })[] = [first, review, unknown], entry = "/subscriptions/gaps", canonical = false, audit?: object) {
  const calls: URL[] = [];
  const posts: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit) => {
    const url = new URL(String(input), "https://localhost");
    if (url.pathname.endsWith("/numbering-audit") && audit) return Response.json(audit);
    if (url.pathname === "/api/v1/subscriptions/gaps/refresh" && init.method === "POST") {
      posts.push(JSON.parse(String(init.body)));
      return Response.json({ jobId: "search-job", acceptedCount: 1 });
    }
    calls.push(url);
    const filter = url.searchParams.get("filter");
    const visible = items.filter(item => filter === "all" || item.group === filter);
    const count = (group: string) => items.filter(item => item.group === group).length;
    return Response.json({
      total: visible.length, items: visible, inventoryBlocked: 2, searchable: items.filter(item => item.canSearch).length,
      scope: url.searchParams.has("subscriptionId") ? {
        subscriptionId: url.searchParams.get("subscriptionId"),
        season: url.searchParams.has("season") ? Number(url.searchParams.get("season")) : null,
        episode: url.searchParams.has("episode") ? Number(url.searchParams.get("episode")) : null,
      } : null,
      counts: { all: items.length, waiting: count("waiting"), processing: count("processing"), unavailable: count("unavailable"), review: count("review") },
    });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (canonical) client.setQueryData(["notifications"], { decisionDeepLinks: true });
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[entry]}><Routes>
      <Route path="/subscriptions/gaps" element={<SubscriptionGapsPage />} />
    </Routes></MemoryRouter>
  </QueryClientProvider>);
  return { posts, calls };
}

describe("缺集管理", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("库存待核对时不将未知数量显示为零", async () => {
    mount([]);
    expect(await screen.findByText(/缺集统计尚不完整/)).toBeVisible();
    expect(screen.queryByText("暂无已确认的缺集")).toBeNull();
    expect(screen.getByRole("group", {name:"按处理进度筛选"})).not.toHaveTextContent("0");
  });

  it("展示库存阻塞和缺集证据，不在单行提供提交动作", async () => {
    const { posts } = mount();
    const row = within(await screen.findByRole("article", { name: "测试剧 S02E01" }));
    expect(screen.getByText(/2 个订阅等待库存核对/)).toBeInTheDocument();
    expect(row.getByText(/下次补搜/)).toBeInTheDocument();
    fireEvent.click(row.getByText("检索记录 · 1"));
    expect(row.getByText("Torznab · 无匹配")).toBeVisible();
    expect(row.getByText(/测试剧 总第54集/)).toBeVisible();
    expect(row.getByRole("link", { name: "测试剧 · S02E01" })).toHaveAttribute("href", "/subscriptions/sub?episode=2x1&gapOrigin=");
    expect(row.queryByRole("button")).not.toBeInTheDocument();
    expect(posts).toEqual([]);
  });

  it("历史查询计数不等于本集候选数，排队也不是零命中", async () => {
    const { posts } = mount([{ ...first, searches: [
      { ...first.searches[0], source:"PanSou", status:"缓存有效", scope:"深度搜索", query:"测试剧", hits:17 },
      { ...first.searches[0], source:"Telegram", status:"等待继续检索", scope:"近 90 天", query:"测试剧", hits:0 },
    ] }]);
    const row = within(await screen.findByRole("article", {name:"测试剧 S02E01"}));
    fireEvent.click(row.getByText("检索记录 · 2"));
    expect(row.getByText(/本次查询返回 17 条/)).toBeVisible();
    expect(row.getByText(/Telegram · 等待继续检索/)).toBeVisible();
    expect(row.queryByText(/返回 0 条|17 个候选/)).toBeNull();
    expect(posts).toEqual([]);
  });

  it("没有检索记录或替代来源时，不展示空的诊断卡或说明", async () => {
    mount([{ ...first, searches: [], alternatives: [] }]);
    const row = within(await screen.findByRole("article", { name: "测试剧 S02E01" }));
    expect(row.getByText(first.reason)).toBeVisible();
    expect(row.queryByText(/检索记录|替代的来源/)).not.toBeInTheDocument();
  });

  it("只让已知人工决定进工作台，交付凭据与失败原因保留精确任务链接", async () => {
    const path = "/subscriptions/gaps?subscriptionId=sub&season=2&filter=review";
    mount([
      { ...review, decisionLabel: "查看交付记录" },
      { ...review, episode: 3, taskId: "failed", decisionLabel: "查看失败原因" },
      { ...review, episode: 4, taskId: "select", decisionLabel: "选择资源" },
    ], path, true);
    for (const [label, id] of [["查看交付记录", "held"], ["查看失败原因", "failed"]]) {
      const href = (await screen.findByRole("link", {name: label})).getAttribute("href")!;
      const target = new URL(href, "https://local.invalid");
      expect(target.pathname).toBe("/jobs/media%3A" + id);
      expect(target.searchParams.get("gapOrigin")).toBe("subscriptionId=sub&season=2&filter=review");
    }
    const selectUrl = new URL(screen.getByRole("link", {name: "选择资源"}).getAttribute("href")!, "https://local.invalid");
    expect(selectUrl.pathname).toBe("/jobs/decisions/media%3Aselect");
    expect(selectUrl.searchParams.get("returnTo")).toBe(path);
  });

  it("批量补搜只提交当前页明确的分集", async () => {
    const { posts } = mount([{ ...first, group: "waiting" }], "/subscriptions/gaps?filter=waiting");
    const button = await screen.findByRole("button", { name: "补搜本页" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    fireEvent.click(screen.getByRole("button", { name: "开始补搜" }));
    await waitFor(() => expect(posts).toEqual([{ deep: false, taskIds: ["task"], requestId: expect.any(String) }]));
    await screen.findByText("已为 1 集登记补搜");
    expect((await screen.findByRole("link", { name: "查看本轮补搜" })).getAttribute("href"))
      .toContain("/jobs/job%3Asearch-job?gapOrigin=");
  });

  it("待核对与无任务的缺集不允许补搜，筛选后从第一页开始", async () => {
    const { calls } = mount([review, unknown], "/subscriptions/gaps?offset=30");
    const row = within(await screen.findByRole("article", { name: "测试剧 S02E02" }));
    expect(row.getByRole("link", { name: "处理缺集" })).toHaveAttribute("href", "/jobs/media%3Aheld?gapOrigin=offset%3D30");
    expect(row.queryByRole("button")).toBeNull();
    expect(within(screen.getByRole("article", { name: "测试剧 S02E03" })).queryByRole("link", { name: "处理缺集" })).toBeNull();
    expect(screen.queryByRole("button", { name: "补搜本页" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "待核对 2" }));
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("filter")).toBe("review"));
    expect(calls.at(-1)?.searchParams.get("offset")).toBe("0");
  });
});

it("没有原文件证据时不把未核对写成无异常", async () => {
  mount([], "/subscriptions/gaps", false, {state:"unverified",checked:0,unverified:2,items:[],total:0});
  fireEvent.click(await screen.findByText("已入库编号核查"));
  expect(await screen.findByText(/还没有可核对的原文件证据/)).toHaveTextContent("另有 2 个文件未核实");
  expect(screen.queryByText(/未发现编号冲突/)).not.toBeInTheDocument();
});
