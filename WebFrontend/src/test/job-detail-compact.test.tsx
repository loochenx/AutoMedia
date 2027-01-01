import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobDetailPage } from "../features/jobs/pages/JobDetailPage";
import { PipelineSteps } from "../features/jobs/presentation";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function SubscriptionLocation() {
  return <p>{useLocation().search}</p>;
}

function mountDetail(job: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(job), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs/job-1"]}>
        <Routes><Route path="/jobs/:jobId" element={<JobDetailPage />} /><Route path="/subscriptions/:id" element={<SubscriptionLocation />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("任务详情", () => {
  const partialSearch = {
    jobId: "search-job", kind: "search", state: "succeeded",
    updatedAt: "2026-12-15T10:00:00Z", result: "部分渠道未完成检索",
  };

  it("未识别的阶段不伪装成处理中；历史可使用明确的状态但不透出内部编码", async () => {
    mountDetail({ id: "job-1", kind: "system", title: "目录维护", state: "waiting_retry", stage: "internal_phase",
      events: [{ id: "a", stage: "failed", toState: "failed" }, { id: "b", stage: "internal_phase", toState: "internal_state" }] });
    expect(await screen.findByText("待重试")).toBeVisible();
    expect(document.querySelector(".detail-hero strong")).toBeNull();
    fireEvent.click(screen.getByText("执行记录与任务信息"));
    expect(document.querySelectorAll(".timeline strong")[0]).toHaveTextContent("失败");
    expect(document.querySelectorAll(".timeline strong")[1]).toHaveTextContent("执行记录");
    expect(document.querySelector(".timeline")).not.toHaveTextContent(/处理中|internal/);
  });

  it("已接收的转存显示 115 处理状态和下次检查，补搜结果仅作历史", async () => {
    mountDetail({
      id: "media:transfer", kind: "media_pipeline", title: "示例剧集 S01E06",
      state: "running", pipelineState: "transferring", transferState: "submitted",
      providerState: "pending", nextCheckAt: "2026-12-15T10:02:00Z",
      episodeWork: partialSearch, events: [],
    });
    expect(await screen.findByText("执行中")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/115 处理中 · 下次检查 .+/);
    expect(screen.queryByText("待重试")).not.toBeInTheDocument();
    expect(screen.queryByText("部分渠道未完成检索")).not.toBeInTheDocument();
    expect(screen.getByText("上次补搜：部分渠道未完成检索")).not.toBeVisible();
    fireEvent.click(screen.getByText("执行记录与任务信息"));
    expect(screen.getByText("上次补搜：部分渠道未完成检索")).toBeVisible();
  });

  it("失败任务的历史转存不再显示实时等待时钟", async () => {
    mountDetail({id: "media:old", kind: "media_pipeline", title: "示例 S01E36",
      state: "failed", pipelineState: "failed", transferState: "completed", historicalTransfer: true,
      providerState: "pending", transferType: "share", accessCode: "historical-private", transferUrl: "https://example.invalid/private", elapsedSeconds: 1699200, nextCheckAt: "2026-12-05T09:00:00Z", events: []});
    const historical = await screen.findByText("历史转存记录");
    expect(historical.closest("summary")).not.toHaveTextContent("转存完成");
    fireEvent.click(historical);
    expect(screen.getByText("上次记录的 115 状态")).toBeVisible();
    expect(screen.getByText("本地流程记录")).toBeVisible();
    expect(screen.queryByText("已等待")).not.toBeInTheDocument();
    expect(screen.queryByText(/historical-private|example.invalid/)).not.toBeInTheDocument();
    expect(screen.queryByText("下次检查")).not.toBeInTheDocument();
  });

  it.each([true, false])("待选源记录仅在存在入口时显示操作，保留原待核原因：%s", async linked => {
    mountDetail({ id: "job-1", kind: "media_pipeline", title: "示例 S01E02", state: "waiting_user",
      ...(linked ? { subscriptionId: "sub-a" } : {}), canSelectCandidate: true,
      error: { message: "原转存清单不完整" }, events: [] });
    expect(await screen.findByText("原转存清单不完整")).toBeVisible();
    if (linked) {
      expect(screen.getByRole("button", { name: "选择资源" })).toBeVisible();
      expect(screen.queryByText("此记录无法直接选源。")).toBeNull();
    } else {
      expect(screen.queryByRole("button", { name: "选择资源" })).toBeNull();
      expect(screen.getByText("此记录无法直接选源。")).toBeVisible();
    }
  });

  it("等待资源显示持久化补搜时间而不是链接重试时间", async () => {
    mountDetail({id: "media:wait", kind: "media_pipeline", title: "待补剧集",
      state: "waiting_resource", pipelineState: "waiting_resource",
      resourceWait: {reason: "no_verified_resource", nextSearchAt: "2026-12-25T00:42:27Z"}, events: []});
    expect(await screen.findByText(/下次补搜计划/)).toBeVisible();
    expect(screen.queryByText(/重试时间/)).not.toBeInTheDocument();
  });

  it("仍在等待资源时，最近补搜结果会给出即时反馈", async () => {
    mountDetail({
      id: "media:search", kind: "media_pipeline", title: "示例剧集 S01E06",
      state: "waiting_resource", pipelineState: "waiting_resource", episodeWork: partialSearch, events: [],
    });
    expect(await screen.findByText("部分渠道未完成检索")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("部分渠道未完成检索");
    expect(screen.queryByText(/上次补搜/)).not.toBeInTheDocument();
  });

  it("真正的转存退避仍显示待重试与当前原因，不被上次补搜盖住", async () => {
    mountDetail({
      id: "media:retry", kind: "media_pipeline", title: "示例剧集 S01E06",
      state: "waiting_retry", pipelineState: "pending_transfer", episodeWork: partialSearch, events: [],
      error: { message: "链接检测暂不可用，稍后重试" },
    });
    expect(await screen.findByText("待重试")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("链接检测暂不可用，稍后重试");
    expect(screen.queryByText("部分渠道未完成检索")).not.toBeInTheDocument();
  });

  it("失败任务不被仍在排队的旧补搜盖住，可继续处理真实原因", async () => {
    mountDetail({
      id: "media:failed", kind: "media_pipeline", title: "示例剧集 S01E06",
      state: "failed", pipelineState: "failed", subscriptionId: "sub-1", season: 1, episode: 6,
      domainTaskId: "failed", episodeWork: { ...partialSearch, state: "queued", result: null }, events: [],
      error: { code: "file_target_conflict", message: "原转存文件与本集不匹配" },
    });
    expect(await screen.findByRole("button", { name: "查看文件处理方式" })).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("原转存文件与本集不匹配");
    expect(screen.queryByText("补搜已排队")).not.toBeInTheDocument();
  });

  it("展示任务记录的整理编号并按订阅编号返回", async () => {
    mountDetail({
      id: "media:task-1", kind: "media_pipeline", module: "media", title: "沧元图 S02E01",
      state: "succeeded", pipelineState: "completed", completionPolicy: "asset_delivery_v1",
      subscriptionId: "sub-1", season: 2, episode: 1, events: [],
      episodeOutput: { tmdbId: 229192, season: 1, episode: 54 },
    });
    expect(await screen.findByText("整理编号：S01E54 · TMDB 229192")).not.toBeVisible();
    fireEvent.click(screen.getByText("执行记录与任务信息"));
    expect(screen.getByText("整理编号：S01E54 · TMDB 229192")).toBeVisible();
    fireEvent.click(screen.getByRole("link", { name: "查看订阅", hidden: true }));
    expect(await screen.findByText(/episode=2x1/)).toBeInTheDocument();
  });

  it("进度条是五个阶段，当前那段单独标出来", () => {
    const { container } = render(<PipelineSteps current="transferring" completionPolicy="asset_delivery_v1" />);
    const steps = [...container.querySelectorAll(".stepper li")];
    expect(steps.map((step) => step.textContent)).toEqual([
      "检索", "转存", "整理", "生成 STRM", "交付",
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

  it("用可核实的 115 结果代替原始返回和内部错误码", async () => {
    mountDetail({
      id: "job-provider-failure", kind: "media_pipeline", title: "本次转存",
      state: "failed", pipelineState: "failed", transferState: "reconciling",
      providerState: "not_found", providerMessage: "raw-provider-payload",
      error: { code: "provider_internal_7254" }, events: [],
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("115 尚未返回本次处理记录。");
    expect(screen.queryByText("raw-provider-payload")).not.toBeInTheDocument();
    expect(screen.queryByText(/provider_internal_7254/)).not.toBeInTheDocument();
  });

  it("没有已核实的失败原因时不把内部错误码当文案", async () => {
    mountDetail({
      id: "job-unexplained", kind: "list_refresh", title: "同步中断",
      state: "failed", error: { code: "opaque_exception_code" }, events: [],
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("任务未完成，暂无可核实的失败原因。");
    expect(screen.queryByText(/opaque_exception_code/)).not.toBeInTheDocument();
  });

  it("显示本地交付时间，历史任务保留原有入库语义", async () => {
    const { container } = mountDetail({
      id: "job-delivery", kind: "media_pipeline", module: "media", title: "交付测试",
      state: "succeeded", completionPolicy: "asset_delivery_v1", pipelineState: "completed",
      assetDeliveryStatus: "delivered", assetDeliveredAt: "2026-10-17T08:00:00Z",
      events: [],
    });
    expect((await screen.findAllByText("已交付")).length).toBeGreaterThan(0);
    expect(screen.getByText("交付时间")).toBeInTheDocument();
    expect(screen.queryByText("播放端")).toBeNull();
    expect([...container.querySelectorAll(".stepper li")].at(-1)?.textContent).toBe("交付");
    expect(screen.queryByText("已入库")).toBeNull();

    cleanup();
    const legacy = render(<PipelineSteps current="completed" completionPolicy="legacy_emby" />);
    expect([...legacy.container.querySelectorAll(".stepper li")].at(-1)?.textContent).toBe("历史入库");
  });

  it("未知完成策略明确待核对，不能回退成已入库", async () => {
    const { container } = mountDetail({
      id: "job-unknown", kind: "media_pipeline", module: "media", title: "未知策略",
      state: "completed", completionPolicy: "future_policy", pipelineState: "completed", events: [],
    });
    expect(await screen.findAllByText("策略待核对")).toHaveLength(1);
    expect(screen.queryByText("已入库")).toBeNull();
    expect([...container.querySelectorAll(".stepper li")].at(-1)?.textContent).toBe("交付");
  });

  it("等待资源的剧集不显示交付待核对", async () => {
    mountDetail({
      id: "job-wait", kind: "media_pipeline", module: "media", title: "示例剧集 S01E06",
      state: "waiting_resource", pipelineState: "waiting_resource",
      completionPolicy: "asset_delivery_v1", assetDeliveryStatus: "pending", events: [],
    });
    expect(await screen.findByText("等待资源")).toBeInTheDocument();
    expect(screen.queryByText("交付待核对")).toBeNull();
    expect(screen.queryByText("交付状态")).toBeNull();
  });

  it("正常验证中的剧集不要求人工核对", async () => {
    mountDetail({
      id: "job-verify", kind: "media_pipeline", module: "media", title: "交付验证",
      state: "running", pipelineState: "awaiting_delivery",
      completionPolicy: "asset_delivery_v1", assetDeliveryStatus: "pending", events: [],
    });
    expect((await screen.findAllByText("验证中")).length).toBeGreaterThan(0);
    expect(screen.queryByText("交付待核对")).toBeNull();
  });

  it("历史剧集已由其他来源入库时不显示待核对", async () => {
    mountDetail({
      id: "job-adopted", kind: "media_pipeline", module: "media", title: "已有剧集",
      state: "succeeded", pipelineState: "adopted", completionPolicy: "legacy_dual", events: [],
    });
    expect(await screen.findByText("已入库")).toBeInTheDocument();
    expect(screen.queryByText("交付待核对")).toBeNull();
  });

  it("已有转存但文件未对应时，下一步定位本集，不触发重试或取消", async () => {
    mountDetail({
      id: "job-file", kind: "media_pipeline", module: "media", title: "示例剧集 S01E08",
      state: "failed", pipelineState: "failed", season: 1, episode: 8,
      subscriptionId: "sub-1", domainTaskId: "task-8", canRetry: true, canCancel: true, events: [],
      completionPolicy: "asset_delivery_v1", error: {
        code: "file_target_conflict", message: "原转存文件与本集不匹配",
      },
    });
    expect(await screen.findByText("原转存文件与本集不匹配")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).toBeNull();
    expect(screen.queryByRole("button", { name: "安全取消" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "查看文件处理方式" }));
    expect(await screen.findByText("?episode=1x8&task=task-8&action=files")).toBeInTheDocument();
  });

  it("编号待核对直接打开本集的映射", async () => {
    mountDetail({
      id: "media:task-54", kind: "media_pipeline", module: "media", title: "示例剧集",
      state: "waiting_user", season: 1, episode: 54, subscriptionId: "sub-1", domainTaskId: "task-54",
      deliveryHeld: true, deliveryHoldCode: "identity_coordinates_review", canRetry: true, events: [],
    });
    expect(await screen.findByRole("button", { name: "恢复交付", hidden: true })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对编号" }));
    expect(await screen.findByText("?episode=1x54&action=mapping")).toBeInTheDocument();
  });

  it.each([
    ["gap_empty", "本轮未找到资源"],
    ["gap_partial", "部分检索未完成"],
    ["gap_hits", "检索渠道有返回"],
    ["succeeded", "本轮检索已结束"],
  ])("补搜任务按实际检索结果显示 %s", async (stage, label) => {
    mountDetail({ id: "search", kind: "episode_gap_search", title: "缺集补搜", module: "resources",
      state: "succeeded", stage, events: [] });
    expect((await screen.findAllByText(label)).some(element => element.closest("details") === null)).toBe(true);
  });

  it("115 结果未确认时直接读取记录，不提供重新提交", async () => {
    mountDetail({ id: "media:unknown", kind: "media_pipeline", module: "media", title: "回执未到",
      state: "failed", season: 1, episode: 8, subscriptionId: "sub", domainTaskId: "unknown",
      error: { code: "provider_unconfirmed" }, events: [] });
    const read = await screen.findByRole("button", { name: "刷新本地记录" });
    expect(read).toBeVisible();
    expect(screen.queryByRole("button", { name: /重试|检查下载目录|查询 115 目录/ })).toBeNull();
    fireEvent.click(read);
    expect(await screen.findByText("已刷新本地记录，未查询 115")).toBeVisible();
    expect(vi.mocked(fetch).mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  });

  it("通过只读刷新显示原转存晚到的回执", async () => {
    const job = { id: "media:task-late", kind: "media_pipeline", module: "media", title: "转存超时",
      state: "failed", season: 2, episode: 1, subscriptionId: "sub-1", domainTaskId: "task-late",
      error: { code: "transfer_timeout" }, events: [] };
    mountDetail(job);
    let receiptArrived = false;
    const fetcher = vi.mocked(fetch);
    fetcher.mockImplementation(async (input) => new Response(JSON.stringify(String(input).endsWith("/diagnostics") ? {
      id: job.id, entries: [{ id: "original-115", source: "transfer",
        stage: receiptArrived ? "reservation_outcome" : "submit_authorized" }],
    } : job), { headers: { "Content-Type": "application/json" } }));
    fireEvent.click(await screen.findByText("原转存核对记录"));
    expect(await screen.findByText("已取得提交许可")).toBeInTheDocument();
    receiptArrived = true;
    fireEvent.click(screen.getByRole("button", { name: "刷新本地记录", hidden: true }));
    expect(await screen.findByText("本地回执")).toBeInTheDocument();
    expect(screen.getByText("original-115")).toBeInTheDocument();
    expect(fetcher.mock.calls.every(([url, init]) => !init?.method || init.method === "GET"
      ? !String(url).includes("verify=true") : false)).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "检查下载目录" }));
    expect(await screen.findByText("?episode=2x1&task=task-late&action=check-transfer")).toBeInTheDocument();
  });

  it("重复获取拦截只提供历史核对入口，不重新提交", async () => {
    mountDetail({
      id: "media:task-old-download", kind: "media_pipeline", module: "media", title: "已有历史下载",
      state: "failed", season: 1, episode: 42, subscriptionId: "sub-1",
      domainTaskId: "task-old-download", canRetry: true,
      error: { code: "identity_prior_acquisition_requires_reconciliation" }, events: [],
    });
    await screen.findByRole("button", { name: "查看旧文件记录" });
    expect(screen.queryByRole("button", { name: "重试" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看旧文件记录" }));
    expect(await screen.findByText(/暂时无法读取旧文件记录/)).toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.map(([url]) => String(url))).not.toContainEqual(expect.stringContaining("verify=true"));
    expect(vi.mocked(fetch).mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  });

  it("资产策略缺少交付回执时保持待核对，不把完成状态当成交付成功", async () => {
    const { container } = mountDetail({
      id: "job-delivery-pending", kind: "media_pipeline", module: "media", title: "待核对交付",
      state: "completed", completionPolicy: "asset_delivery_v1", pipelineState: "completed",
      assetDeliveryStatus: "pending", events: [],
    });
    expect(await screen.findAllByText("交付待核对")).toHaveLength(1);
    expect(screen.queryByText("已交付")).toBeNull();
    expect([...container.querySelectorAll(".stepper li")].at(-1)?.textContent).toBe("交付");
    expect([...container.querySelectorAll(".stepper li")].at(-1)?.className).toBe("current");
  });

  it("交付维护暂停显示原因，并把重试说明为恢复", async () => {
    mountDetail({
      id: "job-held", kind: "media_pipeline", module: "media", title: "暂停交付",
      state: "waiting_user", completionPolicy: "asset_delivery_v1", pipelineState: "pending_delivery",
      deliveryHeld: true, deliveryHoldReason: "交付流程维护中，可在维护完成后恢复",
      canRetry: true, canCancel: false, events: [],
    });
    expect((await screen.findAllByText("交付暂停")).length).toBeGreaterThan(0);
    expect(screen.getByText("交付流程维护中，可在维护完成后恢复")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "恢复交付" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "安全取消" })).toBeNull();
  });

  it("没有新策略字段的旧媒体完成任务仍显示已入库", async () => {
    mountDetail({
      id: "job-legacy", kind: "media_pipeline", module: "media", title: "旧任务",
      state: "completed", pipelineState: "completed", events: [],
    });
    expect((await screen.findAllByText("已入库")).length).toBeGreaterThan(0);
  });

  it("媒体任务的阶段名只由进度条来说，标题下面不再重复一遍", async () => {
    const { container } = mountDetail({
      id: "job-1", kind: "media_pipeline", module: "media", title: "测试剧集 S01E03",
      state: "running", stage: "transfer", pipelineState: "transferring",
      functionLabel: "媒体入库", events: [],
    });
    await screen.findByRole("heading",{name:"测试剧集 S01E03"});
    expect(screen.queryByText("功能：媒体入库")).not.toBeInTheDocument();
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

    const link = await screen.findByRole("link", { name: "查看同期运行日志" });
    expect(link).toHaveAttribute(
      "href",
      "/manage?view=logs&since=2026-08-31T13%3A00%3A00%2B00%3A00&until=2026-08-31T13%3A07%3A00%2B00%3A00",
    );
  });

  it("还在跑的作业没有终点，时间窗只给起点", async () => {
    mountDetail({
      id: "job-1", kind: "resource_fetch", module: "resources", title: "资源检索",
      state: "running", stage: "search", functionLabel: "检索", events: [],
      createdAt: "2026-08-31T12:58:00+00:00",
      startedAt: "2026-08-31T13:00:00+00:00",
    });

    const link = await screen.findByRole("link", { name: "查看同期运行日志" });
    expect(link.getAttribute("href")).not.toContain("until=");
  });

  const logStart = "2026-11-11T08:00:00Z", failedAt = "2026-11-11T08:04:00Z", editedAt = "2026-12-25T01:24:00Z";
  const mediaFailure = {
    id: "media:history", kind: "media_pipeline", state: "failed", pipelineState: "failed",
    title: "历史记录", createdAt: logStart, updatedAt: editedAt, completedAt: null, events: [],
  };
  const failedEvent = {id: "fail", fromState:"transferring", toState:"failed", createdAt:failedAt};
  const note = {id: "edit", fromState:"failed", toState:"failed", createdAt:editedAt};
  it.each([
    ["最近一次失败", {events:[{...failedEvent,id:"first",createdAt:logStart}, {id:"retry",fromState:"failed",toState:"transferring",createdAt:logStart}, failedEvent, note]}, failedAt],
    ["历史任务仍有可信失败证据", {error:{code:"historical_task",message:"历史任务仅供查阅"},events:[failedEvent]}, failedAt],
    ["暂停的失败任务", {state:"waiting_user",events:[failedEvent,note]}, failedAt],
    ["取消的任务", {state:"cancelled",pipelineState:"cancelled",events:[{...failedEvent,toState:"cancelled"}]}, failedAt],
    ["成功入库记录", {state:"succeeded",pipelineState:"adopted",completedAt:failedAt}, failedAt],
  ] as const)("%s 只用本次进入终态的时间", async (_name, data, expected) => {
    mountDetail({...mediaFailure,...data});
    const link = await screen.findByRole("link",{name:"查看同期运行日志"});
    const query = new URL(link.getAttribute("href")!, "http://localhost").searchParams;
    expect(query.get("since")).toBe(logStart);
    expect(query.get("until")).toBe(expected);
  });

  it.each([
    ["running", null], ["failed", "2026-12-23T10:00:00Z"],
  ] as const)("普通作业原地重试后 %s 使用本轮重新排队时间", async (state, completedAt) => {
    const retryAt = "2026-12-23T09:50:00Z";
    const events = [failedEvent, {id:"retry",fromState:"failed",toState:"queued",createdAt:retryAt}];
    mountDetail({...mediaFailure,kind:"resource_fetch",pipelineState:null,state,startedAt:logStart,completedAt,
      events:completedAt ? [...events,{...failedEvent,id:"again",fromState:"running",createdAt:completedAt}] : events});
    const link = await screen.findByRole("link",{name:"查看同期运行日志"});
    const q = new URL(link.getAttribute("href")!, "http://localhost").searchParams;
    expect(q.get("since")).toBe(retryAt);
    expect(q.get("until")).toBe(completedAt);
  });

  it.each(["cancelled", "adopted"])("失败后直接改为 %s 不伪造一次运行", async (pipelineState) => {
    mountDetail({...mediaFailure, state:pipelineState==="adopted"?"succeeded":"cancelled",pipelineState,completedAt:editedAt,
      events:[failedEvent,{id:"reclassify",fromState:"failed",toState:pipelineState,createdAt:editedAt}]});
    expect(await screen.findByRole("heading",{name:"历史记录"})).toBeVisible();
    expect(screen.queryByRole("link",{name:"查看同期运行日志"})).not.toBeInTheDocument();
    fireEvent.click(screen.getByText(/执行记录与任务信息/));
    expect(screen.getByText("本次只更改了任务状态，没有重新执行。")).toBeVisible();
    expect(screen.queryByText("起止时间不完整，无法定位同期日志。")).toBeNull();
  });

  it.each([
    ["没有结束时间", {}],
    ["只剩同状态备注", {events:[note]}],
    ["重试后旧失败不能作为新失败的终点", {events:[failedEvent,{id:"retry",fromState:"failed",toState:"transferring",createdAt:editedAt}]}],
    ["旧入库时间不是本次失败时间", {completedAt:editedAt}],
    ["错误的时间顺序", {events:[{...failedEvent,createdAt:"2025-01-01T00:00:00Z"}]}],
    ["损坏的日期", {events:[{...failedEvent,createdAt:"not-a-date"}]}],
    ["后端无法解析的数字日期", {events:[{...failedEvent,createdAt:"99"}]}],
    ["年份必须在后端有效", {events:[{...failedEvent,createdAt:"0000-12-01T12:00:00Z"}]}],
    ["中间重试依据缺失", {events:[failedEvent,{...failedEvent,id:"last",createdAt:editedAt}]}],
    ["活动状态与最后的失败记录矛盾", {state:"running",pipelineState:"organizing",events:[failedEvent]}],
    ["重试时刻不可信", {events:[failedEvent,{id:"retry",fromState:"failed",toState:"transferring",createdAt:"bad"}, {...failedEvent,id:"last",createdAt:editedAt}]}],
    ["不存在的日期", {events:[{...failedEvent,createdAt:"2027-02-31T12:00:00Z"}]}],
    ["只读历史任务不是正在执行", {state:"queued",pipelineState:"pending_search",error:{code:"historical_task",message:"历史任务仅供查阅"}}],
    ["无法识别的状态", {kind:"other",state:"unknown",pipelineState:null}],
  ])("%s 不生成打开至今的同期链接", async (_name, data) => {
    mountDetail({...mediaFailure,...(data as Record<string, unknown>)});
    expect(await screen.findByRole("heading",{name:"历史记录"})).toBeVisible();
    expect(screen.queryByRole("link",{name:"查看同期运行日志"})).not.toBeInTheDocument();
  });

  it("展开后按任务标识读取关联诊断，导出使用同一份记录", async () => {
    mountDetail({ id: "media:task-a", kind: "media_pipeline", module: "media", title: "转存核对",
      state: "failed", events: [] });
    const summary = await screen.findByText("关联诊断");
    const fetcher = vi.mocked(fetch);
    expect(fetcher).not.toHaveBeenCalledWith(expect.stringContaining("/diagnostics"), expect.anything());
    fetcher.mockResolvedValueOnce(new Response(JSON.stringify({
      id: "media:task-a", entries: [{ source: "transfer", id: "transfer-a", stage: "provider_receipt", state: "accepted" }],
    }), { status: 200, headers: { "Content-Type": "application/json" } }));
    fireEvent.click(summary);
    expect(await screen.findByText("transfer-a")).toBeVisible();
    expect(screen.getByRole("link", { name: "导出脱敏诊断" })).toHaveAttribute(
      "href", "/api/v1/jobs/media%3Atask-a/diagnostics?download=true",
    );
  });

  it("原转存核对的证据默认收起，展开才读取诊断", async () => {
    mountDetail({ id:"media:original", kind:"media_pipeline", title:"核对原转存",
      state:"failed", error:{code:"transfer_timeout",message:"暂未确认转存结果"}, events:[] });
    const summary = await screen.findByText("原转存核对记录");
    const fetcher = vi.mocked(fetch);
    expect(summary.closest("details")).not.toHaveAttribute("open");
    expect(fetcher.mock.calls.some(([input])=>String(input).includes("/diagnostics"))).toBe(false);
    fetcher.mockResolvedValueOnce(new Response(JSON.stringify({entries:[
      {source:"transfer", id:"trace-test", state:"unconfirmed"},
    ]}), {status:200, headers:{"Content-Type":"application/json"}}));
    fireEvent.click(summary);
    expect(await screen.findByText("trace-test")).toBeVisible();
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
    expect(await screen.findByText("转存详情", { selector: "summary" })).toHaveTextContent("115 已受理");
    ["临时目录", "已等待", "下次检查", "共享季包", "未选择", "单集转存"].forEach((text) => {
      expect(screen.queryByText(text)).toBeNull();
    });
  });
});

it("重新核验创建新作业时跟进新详情，保留旧失败记录", async () => {
  const old = { id: "job:old", title: "旧核验", kind: "strm_video_sizes", module: "system", state: "failed", canRetry: true, events: [], error: { code: "video_size_evidence_incomplete", message: "旧证据不完整" } };
  const next = { id: "job:new", title: "新的核验", kind: "strm_video_sizes", module: "system", state: "queued", canRetry: false, events: [] };
  mountDetail(old);
  await screen.findByText("旧证据不完整");
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = decodeURIComponent(String(input));
    return new Response(JSON.stringify(init?.method === "POST" || url.endsWith("job:new") ? next : old), { status: 200, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetcher);
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  expect(await screen.findByRole("heading", { name: "新的核验" })).toBeInTheDocument();
  expect(screen.queryByText("旧证据不完整")).toBeNull();
  expect(fetcher.mock.calls.some(([url]) => String(url).includes("job%3Anew"))).toBe(true);
});
