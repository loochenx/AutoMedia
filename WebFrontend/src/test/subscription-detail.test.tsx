import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionDetailPage } from "../pages/SubscriptionDetailPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const detail = {
  id: "sub-1",
  title: "将夜 第二季",
  enabled: true,
  episodes: [
    { season: 2, episode: 5, status: "completed", taskId: "task-5" },
    { season: 2, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true },
    { season: 2, episode: 7, status: "not_aired", taskId: "task-7" },
  ],
};

function renderPage(entry: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("订阅详情的分集定位", () => {
  // Vitest runs without `globals`, so React Testing Library never registers its
  // own auto-cleanup: without this the previous test's markup stays in the
  // document and queries match it instead of the fresh render.
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("按任务链接带来的 episode 参数高亮并滚动到该集", async () => {
    // jsdom has no layout, so scrollIntoView is not defined on Element.
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    const focused = container.querySelectorAll(".episode.is-focused");
    expect(focused).toHaveLength(1);
    expect(focused[0].getAttribute("data-episode")).toBe("2x6");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("没有 episode 参数时不高亮也不滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(0);
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("在已定位的分集上点人工选源不再重复滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "人工选源" }));
    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("关闭候选弹窗后保留分集定位", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(1);
  });

  it("候选为空时仍可从网络资源库刷新", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    // 空列表恰恰是最需要刷新的时候，所以这个按钮不跟着「检测分享链接」一起隐藏。
    expect(await screen.findByText("暂无候选资源")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "检测分享链接" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "从网络资源库刷新" }));

    await screen.findByText("候选已刷新");
    const refresh = fetchMock.mock.calls.find(([input]) => String(input).includes("/candidates/refresh"));
    expect(refresh?.[0]).toContain("/api/v1/tasks/task-6/candidates/refresh");
  });

  it("等待资源的分集给的是重新匹配，不是打不开东西的人工选源", async () => {
    const waiting = {
      ...detail,
      episodes: [
        { season: 2, episode: 8, status: "waiting_resource", taskId: "task-8", canResearch: true },
      ],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates/refresh")) return response({ candidateCount: 0 });
      return response(waiting);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E08")).toBeInTheDocument();
    // 等待资源就是「一条候选都没匹配到」，那里的人工选源只能打开一个空列表。
    expect(screen.queryByRole("button", { name: "人工选源" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新匹配" }));

    // 仍然没匹配到时要照直说，不能报一句「已刷新」了事。
    await screen.findByText("资源库里仍没有覆盖这一集的资源");
    const refresh = fetchMock.mock.calls.find(([input]) => String(input).includes("/candidates/refresh"));
    expect(refresh?.[0]).toContain("/api/v1/tasks/task-8/candidates/refresh");
  });

  it("页头收起归档，确认后才发出删除请求", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => response(detail));
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "归档" }));

    // 菜单项只是把问题摆到页面上，请求要等确认按钮。
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
    fireEvent.click(await screen.findByRole("button", { name: "归档" }));

    await screen.findByText("已归档");
    const archive = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE");
    expect(archive?.[0]).toContain("/api/v1/subscriptions/sub-1");
  });
});
