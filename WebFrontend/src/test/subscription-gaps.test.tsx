import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SubscriptionGapsPage } from "../pages/SubscriptionGapsPage";

const first = {
  subscriptionId: "sub", title: "测试剧", season: 2, episode: 1, taskId: "task",
  group: "unavailable", reason: "全部来源均未找到这一集", canSearch: true,
  firstSeenAt: "2026-12-01T12:00:00Z", nextSearchAt: "2026-12-10T12:00:00Z",
  searches: [{ source: "torznab", scope: "关键词", query: "测试剧 总第54集", status: "无匹配",
    hits: 0, checkedAt: "2026-12-01T12:01:00Z" }],
};
const review = { ...first, episode: 2, group: "review", taskId: "held", reason: "原转存待核对", canSearch: false, requiresDecision: true };
const unknown = { ...review, episode: 3, taskId: null, requiresDecision: false, reason: "缺少原任务" };

function mount(items = [first, review, unknown], entry = "/subscriptions/gaps") {
  const calls: URL[] = [];
  const posts: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit) => {
    const url = new URL(String(input), "https://localhost");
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
      counts: { all: items.length, waiting: count("waiting"), processing: count("processing"), unavailable: count("unavailable"), review: count("review") },
    });
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[entry]}><SubscriptionGapsPage /></MemoryRouter>
  </QueryClientProvider>);
  return { posts, calls };
}

describe("缺集管理", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("展示库存阻塞和缺集证据，不在单行提供提交动作", async () => {
    const { posts } = mount();
    const row = within(await screen.findByRole("article", { name: "测试剧 S02E01" }));
    expect(screen.getByText(/2 个订阅等待库存核对/)).toBeInTheDocument();
    expect(row.getByText(/下次补搜/)).toBeInTheDocument();
    fireEvent.click(row.getByText("检索记录 · 1"));
    expect(row.getByText("Torznab · 无匹配")).toBeVisible();
    expect(row.getByText(/测试剧 总第54集/)).toBeVisible();
    expect(row.getByRole("link", { name: "测试剧 · S02E01" })).toHaveAttribute("href", "/subscriptions/sub?episode=2x1");
    expect(row.queryByRole("button")).not.toBeInTheDocument();
    expect(posts).toEqual([]);
  });

  it("批量补搜只提交当前页明确的分集", async () => {
    const { posts } = mount([{ ...first, group: "waiting" }], "/subscriptions/gaps?filter=waiting");
    const button = await screen.findByRole("button", { name: "补搜本页" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    fireEvent.click(screen.getByRole("button", { name: "开始补搜" }));
    await waitFor(() => expect(posts).toEqual([{ deep: false, taskIds: ["task"], requestId: expect.any(String) }]));
    await screen.findByText("已为 1 集登记补搜");

  });

  it("待核对与无任务的缺集不允许补搜，筛选后从第一页开始", async () => {
    const { calls } = mount([review, unknown], "/subscriptions/gaps?offset=30");
    const row = within(await screen.findByRole("article", { name: "测试剧 S02E02" }));
    expect(row.getByRole("link", { name: "处理缺集" })).toHaveAttribute("href", "/jobs/media%3Aheld");
    expect(row.queryByRole("button")).toBeNull();
    expect(within(screen.getByRole("article", { name: "测试剧 S02E03" })).queryByRole("link", { name: "处理缺集" })).toBeNull();
    expect(screen.queryByRole("button", { name: "补搜本页" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "待核对 2" }));
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("filter")).toBe("review"));
    expect(calls.at(-1)?.searchParams.get("offset")).toBe("0");
  });
});
