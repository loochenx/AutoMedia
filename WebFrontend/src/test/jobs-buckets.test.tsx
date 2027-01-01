import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../features/jobs/pages/JobsPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function mount(summary: Record<string, unknown>, items: unknown[] = [], entry = "/jobs", continuation?: { cursor: string; items: unknown[] }) {
  const fetchMock = vi.fn<typeof fetch>(async (input) => {
    const path = String(input);
    if (path === "/api/v1/jobs/summary") {
      return response({
        clearableCount: 0, clearableFailedCount: 0,
        modules: { media: {}, resources: {}, sync: {}, system: {} },
        functions: {}, queue: {}, ...summary,
      });
    }
    if (path.startsWith("/api/v1/jobs?")) {
      if (path.includes("cursor=")) return response({ items: continuation?.items ?? [], nextCursor: null });
      return response({ items, nextCursor: continuation?.cursor ?? null });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <JobsPage section={entry.split("?")[0] === "/jobs/queue" ? "queue" : undefined} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

function segment(label: string) {
  const button = screen.getByText(label).closest("button");
  if (!button) throw new Error(`没有找到分段 ${label}`);
  return button;
}

beforeEach(() => {
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("任务中心分段", () => {
  it("全部记录是只读范围，保留功能筛选，不会启动或重试作业", async () => {
    const fetchMock = mount({ functions: { system: { failed: 1, succeeded: 1 } } }, [],
      "/jobs/queue?state=done&function=system&history=failed");
    const scope = within(await screen.findByRole("group", { name: "作业记录范围" }));
    expect(scope.getByRole("button", { name: "失败记录", pressed: true })).toBeInTheDocument();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=failed&limit=100&disposition=history&function=system", expect.anything()));
    fetchMock.mockClear();

    fireEvent.click(scope.getByRole("button", { name: "全部记录", pressed: false }));
    const all = await scope.findByRole("button", { name: "全部记录", pressed: true });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=succeeded,cancelled,failed&limit=100&disposition=history&function=system", expect.anything()));
    expect(within(screen.getByRole("group", { name: "按功能筛选" }))
      .getByRole("button", { name: /系统作业/, pressed: true })).toBeInTheDocument();
    fireEvent.click(all);
    expect(fetchMock.mock.calls.map(([url, init]) => [String(url).split("?")[0], init?.method ?? "GET"]))
      .toEqual([["/api/v1/jobs", "GET"]]);
  });

  it("可从游标继续加载，不在队列直接提交转存", async () => {
    const first = { id: "job-1", title: "首批任务", state: "failed", canRetry: true, canResubmit: true };
    const next = { id: "job-2", title: "后一批任务", state: "failed" };
    const fetchMock = mount({}, [first], "/jobs", { cursor: "next page", items: [next] });
    fireEvent.click(await screen.findByRole("button", { name: "加载更多" }));
    expect(await screen.findByText("后一批任务")).toBeInTheDocument();
    expect(screen.getByText("首批任务")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("cursor=next%20page"))).toBe(true);

    expect(screen.queryByRole("button", { name: "重新提交转存" })).toBeNull();
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/retry"))).toBe(false);
  });

  it("卡片只保留状态、原因和详情入口，直接显示阶段和来源", async () => {
    mount({ functions: { search: { waitingUser: 1 } } }, [{
      id: "job-1", title: "将夜 S02E06", kind: "media_pipeline", module: "media",
      state: "waiting_user", source: "manual", stage: "search", functionLabel: "检索",
      canRetry: true, canCancel: false, cancelRequested: false,
      createdAt: "2026-10-24T00:00:00Z", updatedAt: "2026-10-24T00:00:00Z",
      error: { code: "candidate_required", message: "需要选择可用资源" },
    }]);

    expect(await screen.findByText("将夜 S02E06")).toBeInTheDocument();
    expect(screen.getByText("需要选择可用资源")).toBeInTheDocument();
    expect(screen.queryByText("下一步")).toBeNull();
    expect(screen.queryByRole("button", { name: "重试" })).toBeNull();
    expect(screen.getByText(/检索.*手动/)).toBeVisible();
    expect(screen.queryByText("任务信息")).toBeNull();
  });

  it("已交付任务只显示一次交付状态", async () => {
    mount({ functions: { delivery: { succeeded: 1 } } }, [{
      id: "delivered-1", title: "已交付测试", kind: "media_pipeline", module: "media",
      state: "succeeded", pipelineState: "completed", source: "subscription", stage: "completed",
      completionPolicy: "asset_delivery_v1", assetDeliveryStatus: "delivered",
      canRetry: false, canCancel: false,
    }], "/jobs?state=done");

    expect(await screen.findAllByText("已交付")).toHaveLength(1);
    expect(screen.queryByText(/播放端/)).toBeNull();
  });

  it("浏览器拒绝本地存储时仍可打开页面和切换分段", async () => {
    vi.stubGlobal("localStorage", {
      getItem: () => { throw new DOMException("Blocked", "SecurityError"); },
      setItem: () => { throw new DOMException("Full", "QuotaExceededError"); },
    });
    const fetchMock = mount({ functions: { delivery: { succeeded: 1 } } });
    fireEvent.click(await screen.findByText("处理记录"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=succeeded,cancelled,failed&limit=100&disposition=history", expect.anything(),
    ));
  });

  it("一级分类按状态分四段，终态也要算进计数", async () => {
    mount({
      functions: {
        search: { waitingUser: 1, waitingResource: 11 },
        delivery: { succeeded: 21 },
        system: { failed: 2 },
      },
    });
    await waitFor(() => expect(segment("处理记录").textContent).toBe("处理记录23"));
    expect(segment("待我处理").textContent).toBe("待我处理3");
    expect(segment("进行中").textContent).toBe("进行中0");
    expect(segment("等待中").textContent).toBe("等待中11");
    // 七个功能标签里有五个常年是空的，它们不再占据一级位置。
    expect(screen.queryByText("整理")).toBeNull();
    expect(screen.queryByText("STRM")).toBeNull();
  });

  it("切换分段时按这一段的状态集合取列表", async () => {
    const fetchMock = mount({ functions: { delivery: { succeeded: 21 } } });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=waiting_user,failed&limit=100&disposition=human",
      expect.anything(),
    ));
    fireEvent.click(segment("处理记录"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=succeeded,cancelled,failed&limit=100&disposition=history",
      expect.anything(),
    ));
  });

  it("功能筛选只列这一段里真有任务的功能", async () => {
    const fetchMock = mount({
      functions: { search: { waitingUser: 1 }, system: { failed: 2 }, delivery: { succeeded: 21 } },
    });
    const chip = await screen.findByRole("button", { name: "系统作业 2" });
    expect(screen.getByRole("button", { name: "检索 1" })).toBeInTheDocument();
    // 这一段里 资产交付一条都没有，不给它留一个点了也没结果的位置。
    expect(screen.queryByRole("button", { name: /^交付/ })).toBeNull();
    fireEvent.click(chip);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=waiting_user,failed&limit=100&disposition=human&function=system",
      expect.anything(),
    ));
  });

  it("队列只在真排不动的时候说话", async () => {
    mount({ queue: { sync: { queued: 3, running: 0, oldestWaitSeconds: 46800 } } });
    expect(await screen.findByText(/同步与索引：3 个作业已等待 13 小时/)).toBeInTheDocument();
    cleanup();
    mount({ queue: { sync: { queued: 1, running: 2, oldestWaitSeconds: 90 } } });
    await screen.findByText("待我处理");
    expect(screen.queryByText(/个作业已等待/)).toBeNull();
  });

  it("积压告警报的是功能名，和下面的筛选条对得上", async () => {
    // 告警曾经按 lane 命名（「系统与人工」「资源检索」），筛选条按功能命名
    // （「系统作业」「检索」）——同一批作业在同一页里有两个名字。
    mount({
      functions: { search: { waitingUser: 2 } },
      queue: { search: { queued: 2, running: 0, oldestWaitSeconds: 3600 } },
    });

    expect(await screen.findByText(/^检索：2 个作业已等待 1 小时$/)).toBeInTheDocument();
    expect(screen.queryByText(/资源检索：/)).toBeNull();
  });

  it("旧的 ?module= 不再折成筛选，直接落到默认视图", async () => {
    // 4 个模块和 7 个功能对不上：module=media 一个就横跨转存、整理、STRM，
    // 原先一律折成 function=search，筛出来的是一份骗人的子集。
    const fetchMock = mount({}, [], "/jobs?module=media");

    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs?states=waiting_user,failed&limit=100&disposition=human",
      expect.anything(),
    ));
  });
});
