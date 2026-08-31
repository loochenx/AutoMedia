import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobDetailPage } from "../pages/JobDetailPage";
import { PipelineSteps } from "../pages/jobParts";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mountDetail(job: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(job), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs/job-1"]}>
        <Routes><Route path="/jobs/:jobId" element={<JobDetailPage />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("任务详情", () => {
  it("进度条是五个阶段，当前那段单独标出来", () => {
    const { container } = render(<PipelineSteps current="transferring" />);
    const steps = [...container.querySelectorAll(".stepper li")];
    expect(steps.map((step) => step.textContent)).toEqual([
      "检索", "转存", "整理", "生成 STRM", "Emby 入库",
    ]);
    expect(steps[0].className).toBe("done");
    expect(steps[1].className).toBe("current");
    expect(steps[2].className).toBe("");
  });

  it("走完最后一段整条都点亮", () => {
    const { container } = render(<PipelineSteps current="completed" />);
    const steps = [...container.querySelectorAll(".stepper li")];
    expect(steps.every((step) => step.className === "done")).toBe(true);
  });

  it("媒体任务的阶段名只由进度条来说，标题下面不再重复一遍", async () => {
    const { container } = mountDetail({
      id: "job-1", kind: "media_pipeline", module: "media", title: "测试剧集 S01E03",
      state: "running", stage: "transfer", pipelineState: "transferring",
      functionLabel: "媒体入库", events: [],
    });
    await waitFor(() => expect(screen.getByText("媒体入库")).toBeInTheDocument());
    expect(container.querySelector(".detail-hero strong")).toBeNull();
    expect(container.querySelectorAll(".stepper li")).toHaveLength(5);
  });

  it("事件流旁边给出跳去那段时间日志的路径", async () => {
    mountDetail({
      id: "job-1", kind: "resource_fetch", module: "resources", title: "资源检索",
      state: "failed", stage: "search", functionLabel: "检索", events: [],
      createdAt: "2026-08-31T12:58:00+00:00",
      startedAt: "2026-08-31T13:00:00+00:00",
      completedAt: "2026-08-31T13:07:00+00:00",
    });

    const link = await screen.findByRole("link", { name: "查看这段时间的日志" });
    expect(link).toHaveAttribute(
      "href",
      "/jobs?view=logs&since=2026-08-31T13%3A00%3A00%2B00%3A00&until=2026-08-31T13%3A07%3A00%2B00%3A00",
    );
  });

  it("还在跑的作业没有终点，时间窗只给起点", async () => {
    mountDetail({
      id: "job-1", kind: "resource_fetch", module: "resources", title: "资源检索",
      state: "running", stage: "search", functionLabel: "检索", events: [],
      createdAt: "2026-08-31T12:58:00+00:00",
      startedAt: "2026-08-31T13:00:00+00:00",
    });

    const link = await screen.findByRole("link", { name: "查看这段时间的日志" });
    expect(link.getAttribute("href")).not.toContain("until=");
  });

  it("系统作业没有进度条，阶段名留在标题下面", async () => {
    const { container } = mountDetail({
      id: "job-2", kind: "resource_fetch", module: "resources", title: "资源检索",
      state: "running", stage: "fetch", functionLabel: "系统作业", events: [],
    });
    await waitFor(() => expect(screen.getByText("检索中")).toBeInTheDocument());
    expect(container.querySelector(".detail-hero strong")?.textContent).toBe("检索中");
  });

  it("转存面板里没有值的行不占位置", async () => {
    mountDetail({
      id: "job-3", kind: "media_pipeline", module: "media", title: "测试剧集 S01E04",
      state: "running", stage: "transfer", pipelineState: "transferring",
      functionLabel: "媒体入库", transferState: "submitted", transferType: "share",
      providerState: "pending", events: [],
    });
    await waitFor(() => expect(screen.getByText("提交成功")).toBeInTheDocument());
    ["临时目录", "已等待", "下次检查", "共享季包", "未选择", "单集转存"].forEach((text) => {
      expect(screen.queryByText(text)).toBeNull();
    });
  });
});
