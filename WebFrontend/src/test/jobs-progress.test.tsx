import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../features/jobs/pages/JobsPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function job(overrides: Record<string, unknown>) {
  return {
    id: "job:x", module: "system", title: "全部订阅缺集核对", state: "queued",
    functionLabel: "系统作业", stage: "reconcile", source: "scheduled",
    canRetry: false, canCancel: false, ...overrides,
  };
}

function mount(items: unknown[], summary: Record<string, unknown> = {}) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/v1/jobs/summary") {
      return response({
        clearableCount: 0, clearableFailedCount: 0,
        modules: { media: {}, resources: {}, sync: {}, system: {} },
        ...summary,
      });
    }
    if (path.startsWith("/api/v1/jobs?")) return response({ items, nextCursor: null });
    if (path === "/api/v1/jobs/clear-failed" && init?.method === "POST") {
      return response({ deletedJobs: 4 });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs"]}>
        <JobsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

beforeEach(() => {
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
});

// 先卸载组件再还原全局：否则上一条用例残留的查询会在还原之后重新渲染，
// 组件读 localStorage 时它已经不是我们塞的那个了。
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("任务中心进度条", () => {

  it.each([
    ["record", "failed", "转存记录"],
    ["incomplete_history", "transferring", "历史清单不完整"],
    ["no_selectable_source", "searching", "等待其他来源"],
  ])("观察记录 %s 不把旧步骤当作新进度", async (watchReason, stage, label) => {
    const requests = mount([job({
      title: "演示剧 E02", module: "media", kind: "media_pipeline", functionLabel: "转存", source: "subscription",
      state: "waiting_user", watchReason, stage, progress: { current: 3, total: 11, unit: "阶段" },
    })]);
    await screen.findByRole("button", { name: new RegExp(label) });
    expect(document.querySelector(".job-metadata")).toHaveTextContent(/^转存 · 订阅$/);
    expect(document.querySelector("progress, .job-progress-note")).toBeNull();
    expect(requests.mock.calls.every(([input]) => !String(input).includes("transfer-facts") && !String(input).includes("transfer-observations"))).toBe(true);
  });

  it.each([["transferring", "转存中 · 订阅"], ["new_stage", "转存 · 订阅"]])(
    "执行中作业保留实际进度；只展示识别出的阶段 %s", async (stage, expected) => {
      mount([job({ title: "演示剧 E03", state: "running", stage, functionLabel: "转存", source: "subscription",
        progress: { current: 2, total: 4, unit: "项", percent: 50 } })]);
      await screen.findByText("演示剧 E03");
      expect(document.querySelector(".job-metadata")).toHaveTextContent(expected);
      expect(screen.queryByText(/转存 · 处理中/)).toBeNull();
      expect(screen.getByRole("progressbar")).toBeInTheDocument();
      expect(screen.getByText("2/4 项")).toBeInTheDocument();
    },
  );

  it.each([
    ["waiting_retry", "fetch", "待重试", ""],
    ["waiting_retry", "sync", "待重试", ""],
    ["queued", "fetch", "排队中", ""],
    ["queued", "pending_transfer", "排队中", "待转存"],
    ["waiting_user", "awaiting_selection", "待处理", "待选源"],
    ["running", "fetch", "执行中", "检索中"],
    ["running", "sync", "执行中", "同步中"],
  ])("从状态判定活动阶段 %s/%s", async (state, stage, label, expectedStage) => {
    mount([job({ title: "样本作业", state, stage, functionLabel: null, source: "scheduled",
      nextRunAt: state === "waiting_retry" ? "2099-01-01T00:00:00Z" : null })]);
    await screen.findByRole("button", { name: new RegExp(label) });
    expect(document.querySelector(".job-metadata")?.textContent).toBe(expectedStage ? expectedStage + " · 定时" : "定时");
    if (state === "waiting_retry") expect(screen.getByText(/重试时间/)).toBeVisible();
  });

  it("只有正在跑的作业画进度条", async () => {
    mount([job({
      id: "job:running", state: "running",
      progress: { current: 1, total: 3, unit: "订阅", percent: 33 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).not.toBeNull();
    expect(screen.getByText("1/3 订阅")).toBeInTheDocument();
  });

  it("失败作业改说停在哪里，不再画一条不会动的进度条", async () => {
    mount([job({
      id: "job:failed", state: "failed",
      error: { code: "readtimeout", message: "readtimeout" },
      progress: { current: 1, total: 3, unit: "订阅", percent: 33 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).toBeNull();
    expect(screen.getByText(/中断于 1\/3 订阅/)).toBeInTheDocument();
  });

  it("一步都没跑的终态作业不留任何进度痕迹", async () => {
    mount([job({
      id: "job:none", state: "failed",
      progress: { current: 0, total: 2, unit: "订阅", percent: 0 },
    })]);
    await screen.findByText("全部订阅缺集核对");
    expect(document.querySelector("progress")).toBeNull();
    expect(screen.queryByText(/0\/2/)).toBeNull();
  });
});
