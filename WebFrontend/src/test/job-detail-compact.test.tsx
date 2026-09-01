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

  it("整理去重的凭据一行一行摆开，结论之后压一号", async () => {
    // 这几行是一次删除的全部凭据：留了谁、删了谁、凭哪一条判的。塌成一段连着
    // 的话，谁对谁就完全分不出来了。
    const lines = [
      "本次文件画质更好，已替换媒体库中的同集文件（1 个）",
      "留下 九门.2026.S01E01.2160p.HDR.mkv（本次）：2160p · HDR · 5.2 GB",
      "删除 九门.2026.S01E01.1080p.mp4（媒体库）：1080p · 1.4 GB",
      "判定依据 分辨率",
    ];
    const { container } = mountDetail({
      id: "job-1", kind: "media_pipeline", module: "media", title: "九门 S01E01",
      state: "succeeded", functionLabel: "媒体入库",
      events: [{
        id: 1, stage: "organize", detail: lines.join("\n"),
        createdAt: "2026-09-01T10:00:00Z",
      }],
    });
    await waitFor(() => expect(container.querySelector(".timeline p")).not.toBeNull());
    const paragraphs = [...container.querySelectorAll(".timeline p")];
    expect(paragraphs.map((node) => node.textContent)).toEqual(lines);
    // 结论是结论，凭据是凭据——后三行从属于第一行，不该读成四句并列的话。
    expect(paragraphs.map((node) => node.className)).toEqual(["", "sub", "sub", "sub"]);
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
